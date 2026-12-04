"""Notifications: browser push (Web Push / VAPID) and webhooks.

Events are emitted by the manager (prints finishing, printers needing attention, …).
Each user configures rules — a scope (their own prints, a printer, or everything), a set
of events, and a channel (push or webhook) — and matching events get delivered.

Web Push is implemented directly on `cryptography` + stdlib (RFC 8291 aes128gcm payload
encryption and RFC 8292 VAPID signing), so no extra HTTP/push dependency is needed.
"""

import base64
import http.client
import ipaddress
import json
import logging
import os
import socket
import struct
import ssl
import threading
import time
import urllib.parse

from . import db

log = logging.getLogger(__name__)

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    _HAVE_CRYPTO = True
except ImportError:  # pragma: no cover - cryptography is a dependency, but degrade gracefully
    _HAVE_CRYPTO = False
    log.warning("cryptography is not installed; browser push notifications are unavailable")

# event key -> human label. The manager emits these; the account page lists them.
EVENTS = [
    ("done", "Print finished"),
    ("failed", "Print failed"),
    ("started", "Print started"),
    ("attention", "Printer needs attention"),
    ("offline", "Printer went offline"),
]
EVENT_KEYS = {k for k, _ in EVENTS}
SCOPES = ("mine", "printer", "all")
# Events that aren't tied to a job owner, so a "mine" rule can't match them.
PRINTER_EVENTS = {"attention", "offline"}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ---- VAPID keys -----------------------------------------------------------

_lock = threading.Lock()
_keys: tuple | None = None  # (private_key, public_bytes_b64url)


def _load_keys():
    global _keys
    if _keys is not None:
        return _keys
    with _lock:
        if _keys is not None:
            return _keys
        pem = db.get_setting("vapid_private_pem", "")
        priv = None
        if pem:
            try:
                priv = serialization.load_pem_private_key(pem.encode(), password=None)
            except Exception:
                log.warning("stored VAPID key was unreadable, generating a new one")
                priv = None
        if priv is None:
            priv = ec.generate_private_key(ec.SECP256R1())
            db.set_setting("vapid_private_pem", priv.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()).decode())
        pub = priv.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        _keys = (priv, _b64(pub))
        return _keys


def push_available() -> bool:
    return _HAVE_CRYPTO


def vapid_public_key() -> str:
    """The application server key the browser needs to subscribe, as base64url."""
    if not _HAVE_CRYPTO:
        return ""
    return _load_keys()[1]


def _vapid_subject() -> str:
    sub = db.get_setting("vapid_subject", "") or os.environ.get("QUILT_VAPID_SUBJECT", "")
    return sub or "mailto:admin@quilt3d.local"


def _vapid_header(endpoint: str) -> str:
    priv, pub_b64 = _load_keys()
    parts = urllib.parse.urlsplit(endpoint)
    aud = f"{parts.scheme}://{parts.netloc}"
    header = _b64(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    claims = _b64(json.dumps({"aud": aud, "exp": int(time.time()) + 12 * 3600,
                              "sub": _vapid_subject()}, separators=(",", ":")).encode())
    signing_input = f"{header}.{claims}".encode()
    der = priv.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    sig = _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={header}.{claims}.{sig}, k={pub_b64}"


# ---- payload encryption (RFC 8291, aes128gcm) -----------------------------

def _encrypt(payload: bytes, p256dh_b64: str, auth_b64: str) -> bytes:
    ua_public = _unb64(p256dh_b64)
    auth_secret = _unb64(auth_b64)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)

    as_priv = ec.generate_private_key(ec.SECP256R1())
    as_public = as_priv.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    shared = as_priv.exchange(ec.ECDH(), ua_key)

    ikm = HKDF(hashes.SHA256(), 32, auth_secret,
               b"WebPush: info\x00" + ua_public + as_public).derive(shared)
    salt = os.urandom(16)
    cek = HKDF(hashes.SHA256(), 16, salt, b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(hashes.SHA256(), 12, salt, b"Content-Encoding: nonce\x00").derive(ikm)

    # One record: plaintext + 0x02 delimiter, then AES-GCM (tag appended).
    ciphertext = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    record_size = max(len(ciphertext), 4096)
    header = salt + struct.pack(">I", record_size) + struct.pack("B", len(as_public)) + as_public
    return header + ciphertext


# ---- delivery -------------------------------------------------------------

class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, address: str, timeout: float):
        super().__init__(host, 443, timeout=timeout, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        sock = socket.create_connection((self.address, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _resolve_public_https(url: str) -> tuple[urllib.parse.SplitResult, str]:
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.fragment or parts.port not in (None, 443)):
        raise ValueError("destination must be an HTTPS URL on port 443")
    try:
        addresses = {
            entry[4][0] for entry in socket.getaddrinfo(parts.hostname, 443, type=socket.SOCK_STREAM)
        }
    except socket.gaierror as e:
        raise ValueError("destination hostname could not be resolved") from e
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise ValueError("destination must resolve only to public IP addresses")
    return parts, next(iter(addresses))


def valid_push_endpoint(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        return bool(parts.scheme == "https" and parts.hostname and not parts.username and
                    not parts.password and not parts.fragment and parts.port in (None, 443))
    except ValueError:
        return False


def validate_webhook_url(url: str) -> bool:
    """Check that the webhook is HTTPS and resolves only to public addresses."""
    try:
        _resolve_public_https(url)
    except (ValueError, OSError):
        return False
    return True


def _post(url: str, data: bytes, headers: dict, timeout: float = 10.0) -> int:
    parts, address = _resolve_public_https(url)
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    conn = _PinnedHTTPSConnection(parts.hostname, address, timeout)
    try:
        conn.request("POST", target, body=data, headers={"Host": parts.netloc, **headers})
        response = conn.getresponse()
        response.read(1024)
        return response.status
    finally:
        conn.close()


def send_push(sub: dict, payload: dict) -> bool:
    """Deliver one push message. Drops the subscription if the service says it's gone."""
    if not _HAVE_CRYPTO:
        return False
    try:
        body = _encrypt(json.dumps(payload).encode(), sub["p256dh"], sub["auth"])
        headers = {
            "Authorization": _vapid_header(sub["endpoint"]),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": "86400",
        }
        status = _post(sub["endpoint"], body, headers)
        if status in (404, 410):  # subscription expired or was removed by the browser
            db.delete_push_subscription(sub["endpoint"])
            log.info("dropped a dead push subscription")
        elif status < 300:
            return True
        else:
            log.warning("push failed with HTTP status %s", status)
    except Exception as e:
        log.warning("push delivery failed: %s", e)
    return False


def send_webhook(url: str, payload: dict) -> bool:
    try:
        status = _post(url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
        if 200 <= status < 300:
            return True
        log.warning("webhook delivery failed with HTTP status %s", status)
    except Exception as e:
        log.warning("webhook delivery failed: %s", e)
    return False


# ---- event dispatch -------------------------------------------------------

def _rule_matches(rule: dict, event: str, user_id: int | None, printer_id: int | None) -> bool:
    try:
        events = json.loads(rule["events"] or "[]")
    except ValueError:
        return False
    if event not in events:
        return False
    scope = rule["scope"]
    if scope == "all":
        return True
    if scope == "printer":
        return printer_id is not None and rule["printer_id"] == printer_id
    if scope == "mine":  # owner-based; printer-only events have no owner to match
        return event not in PRINTER_EVENTS and user_id is not None and rule["user_id"] == user_id
    return False


def _deliver(event: str, payload: dict, user_id: int | None, printer_id: int | None):
    subs_by_user: dict[int, list[dict]] = {}
    pushed_users: set[int] = set()
    for rule in db.list_notification_rules(enabled_only=True):
        if not _rule_matches(rule, event, user_id, printer_id):
            continue
        if rule["channel"] == "webhook":
            if rule["webhook_url"]:
                send_webhook(rule["webhook_url"], payload)
        elif rule["channel"] == "push" and rule["user_id"] not in pushed_users:
            rule_user_id = rule["user_id"]
            pushed_users.add(rule_user_id)
            if rule_user_id not in subs_by_user:
                subs_by_user[rule_user_id] = db.list_push_subscriptions(rule_user_id)
            for sub in subs_by_user[rule_user_id]:
                send_push(sub, payload)


def emit(event: str, *, job: dict | None = None, printer: dict | None = None, body: str = ""):
    """Fire a notification event. Safe to call from the dispatcher; delivery runs off-thread."""
    if event not in EVENT_KEYS:
        return
    label = dict(EVENTS)[event]
    printer_id = (printer or {}).get("id") or (job or {}).get("printer_id")
    printer_name = (printer or {}).get("name", "")
    user_id = (job or {}).get("user_id")
    job_name = (job or {}).get("original_name", "") if job else ""
    if not body:
        if job:
            where = f" on {printer_name}" if printer_name else ""
            body = f"{job_name or 'A print'} {label.split(' ', 1)[-1].lower()}{where}."
        elif printer_name:
            body = f"{printer_name}: {label.lower()}."
    payload = {
        "event": event,
        "title": label,
        "body": body,
        "job_id": (job or {}).get("id"),
        "job": job_name,
        "printer_id": printer_id,
        "printer": printer_name,
        "url": "/",
        "ts": time.time(),
    }
    threading.Thread(target=_deliver, args=(event, payload, user_id, printer_id),
                     name=f"notify-{event}", daemon=True).start()


def send_test(user_id: int) -> int:
    """Push a test message to all of a user's browsers. Returns how many were reached."""
    payload = {"event": "test", "title": "quilt3d notifications",
               "body": "Browser notifications are working.", "url": "/", "ts": time.time()}
    return sum(send_push(sub, payload) for sub in db.list_push_subscriptions(user_id))
