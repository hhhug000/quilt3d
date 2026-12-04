"""Bambu Lab printer LAN-mode client.

LAN mode exposes two services, both authenticated with user ``bblp`` and the
printer's access code:

* MQTT over TLS on port 8883 - status reports on ``device/<serial>/report``,
  commands on ``device/<serial>/request``.
* Implicit FTPS on port 990 - file storage (the SD card / internal storage).

Both use a self-signed certificate, so verification is disabled.
"""

import ftplib
import json
import logging
import socket
import ssl
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

import paho.mqtt.client as mqtt

log = logging.getLogger(__name__)

MQTT_PORT = 8883
FTP_PORT = 990
USERNAME = "bblp"


def _insecure_ctx() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _merge(dst: dict, src: dict):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        else:
            dst[k] = v


class BambuPrinter:
    def __init__(self, ip: str, serial: str, access_code: str,
                 on_update: Callable[["BambuPrinter"], None] | None = None):
        self.ip = ip
        self.serial = serial
        self.access_code = access_code
        self.on_update = on_update
        self.state: dict = {}
        self.online = False
        self.last_error = ""
        self.last_update = 0.0
        self._lock = threading.Lock()
        self._seq = 0

        self._client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"quilt3d-{serial}-{int(time.time())}",
            clean_session=True,
        )
        self._client.username_pw_set(USERNAME, access_code)
        self._client.tls_set_context(_insecure_ctx())
        self._client.tls_insecure_set(True)
        self._client.reconnect_delay_set(min_delay=2, max_delay=30)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message

    # ---- lifecycle --------------------------------------------------------

    def start(self):
        self._client.connect_async(self.ip, MQTT_PORT, keepalive=30)
        self._client.loop_start()

    def stop(self):
        try:
            self._client.disconnect()
        finally:
            self._client.loop_stop()

    # ---- mqtt callbacks ---------------------------------------------------

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            self.online = False
            self.last_error = f"MQTT connect failed: {reason_code}"
            log.warning("[%s] %s", self.serial, self.last_error)
            self._notify()
            return
        log.info("[%s] connected to %s", self.serial, self.ip)
        self.online = True
        self.last_error = ""
        client.subscribe(f"device/{self.serial}/report")
        self.request_full_status()
        self._notify()

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        if self.online:
            log.info("[%s] disconnected: %s", self.serial, reason_code)
        self.online = False
        self._notify()

    def _on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload)
        except ValueError:
            return
        report = data.get("print")
        if not isinstance(report, dict):
            return
        # P1/A1 series send partial deltas, X1 sends full reports - merging handles both.
        with self._lock:
            _merge(self.state, report)
            self.last_update = time.time()
        self._notify()

    def _notify(self):
        if self.on_update:
            try:
                self.on_update(self)
            except Exception:
                log.exception("on_update callback failed")

    # ---- commands ---------------------------------------------------------

    def _publish(self, payload: dict):
        self._seq += 1
        for section in payload.values():
            if isinstance(section, dict):
                section["sequence_id"] = str(self._seq)
        info = self._client.publish(f"device/{self.serial}/request", json.dumps(payload))
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise ConnectionError(f"MQTT publish failed (rc={info.rc})")

    def request_full_status(self):
        self._publish({"pushing": {"command": "pushall", "version": 1, "push_target": 1}})

    def pause(self):
        self._publish({"print": {"command": "pause"}})

    def resume(self):
        self._publish({"print": {"command": "resume"}})

    def stop_print(self):
        self._publish({"print": {"command": "stop"}})

    def clean_print_error(self, code: int):
        """Acknowledge the current print error, like tapping OK on the printer's screen."""
        self._publish({"print": {"command": "clean_print_error", "subtask_id": "", "print_error": code}})

    def start_print(self, remote_name: str, plate: int, task_name: str,
                    use_ams: bool = False, ams_mapping: list[int] | None = None,
                    model: str = ""):
        # A1/P1 take a path on the SD card. Newer printers (P2S, H2, X1E) refuse that with
        # 05004002 "Unsupported file path or name" and want the FTP path instead.
        url = (f"file:///sdcard/{remote_name}" if model in SDCARD_MODELS and "/" not in remote_name
               else f"ftp:///{remote_name}")
        self._publish({"print": {
            "command": "project_file",
            "param": f"Metadata/plate_{plate}.gcode",
            "url": url,
            "subtask_name": task_name,
            "file": remote_name,
            "project_id": "0",
            "profile_id": "0",
            "task_id": "0",
            "subtask_id": "0",
            "md5": "",
            "bed_type": "auto",
            "timelapse": False,
            "bed_leveling": True,
            "bed_levelling": True,
            "flow_cali": True,
            "vibration_cali": True,
            "layer_inspect": True,
            "use_ams": use_ams,
            "ams_mapping": ams_mapping or [],
        }})

    # ---- file transfer ----------------------------------------------------

    def upload(self, local: Path, remote_name: str,
               progress: Callable[[float], None] | None = None) -> str:
        return upload_file(self.ip, self.access_code, local, remote_name, progress)

    def snapshot(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self.state))


class _ImplicitFTPS(ftplib.FTP_TLS):
    """ftplib only speaks explicit FTPS; Bambu printers use implicit FTPS on 990.
    The data channel must also reuse the control channel's TLS session."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value, server_hostname=self.host)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host,
                                            session=self.sock.session)
        return conn, size

    def storbinary(self, cmd, fp, blocksize=65536, callback=None, rest=None):
        self.voidcmd("TYPE I")
        conn = self.transfercmd(cmd, rest)
        try:
            while buf := fp.read(blocksize):
                conn.sendall(buf)
                if callback:
                    callback(buf)
        finally:
            _finish(conn)
        return self.voidresp()

    def retrbinary(self, cmd, callback, blocksize=65536, rest=None):
        self.voidcmd("TYPE I")
        conn = self.transfercmd(cmd, rest)
        try:
            while data := conn.recv(blocksize):
                callback(data)
        finally:
            _finish(conn)
        return self.voidresp()


def _finish(conn):
    """Close a data connection with a clean TLS shutdown. Newer printers (P2S, H2)
    reject transfers with "426 Failure reading network stream" without it; some
    older firmware stalls on it instead, hence the timeout."""
    try:
        conn.settimeout(10)
        conn.unwrap()
    except (OSError, ValueError):
        pass
    finally:
        conn.close()


@contextmanager
def _ftp(ip: str, access_code: str, timeout: float = 30):
    ftp = _ImplicitFTPS(context=_insecure_ctx(), timeout=timeout)
    ftp.connect(ip, FTP_PORT)
    try:
        ftp.login(USERNAME, access_code)
        ftp.prot_p()
        yield ftp
    finally:
        try:
            ftp.quit()
        except (OSError, ftplib.Error, EOFError):
            ftp.close()


# Folders to try, in order, when the printer won't save a file where we asked.
_UPLOAD_DIRS = ("", "cache/", "sdcard/", "usb/", "model/")


def upload_file(ip: str, access_code: str, local: Path, remote_name: str,
                progress: Callable[[float], None] | None = None) -> str:
    """Upload a job file and return the path it was saved under on the printer.

    "553 Could not create file" means the printer won't save there: its storage is
    full, or it wants files in another folder. Then we clear out our old uploads
    and try the other folders before giving up."""
    total = local.stat().st_size or 1
    sent = 0

    def cb(buf):
        nonlocal sent
        sent += len(buf)
        if progress:
            progress(sent / total)

    def store(ftp, path):
        nonlocal sent
        sent = 0
        with open(local, "rb") as fp:
            ftp.storbinary(f"STOR {path}", fp, callback=cb)

    with _ftp(ip, access_code) as ftp:
        try:
            store(ftp, remote_name)
            return remote_name
        except ftplib.error_perm as e:
            if not str(e).startswith("553"):
                raise
            log.warning("%s refused %s (%s); clearing old uploads and trying other folders",
                        ip, remote_name, e)
        removed = _remove_old_uploads(ftp, keep=remote_name)
        for d in _UPLOAD_DIRS:
            try:
                store(ftp, d + remote_name)
                log.info("%s accepted the upload as /%s (removed %d old files)",
                         ip, d + remote_name, removed)
                return d + remote_name
            except ftplib.error_perm:  # 553 again, or 550 for a folder this model lacks
                continue
    raise RuntimeError("The printer won't save the file (553). Check its storage is "
                       "inserted and not full, or delete old files from it.")


def _remove_old_uploads(ftp, keep: str) -> int:
    """Delete files quilt3d uploaded earlier, to free space on the printer."""
    removed = 0
    for d in _UPLOAD_DIRS:
        try:
            names = ftp.nlst("/" + d)
        except (OSError, ftplib.Error, EOFError):
            continue
        for n in names:
            base = n.rsplit("/", 1)[-1]
            if base.startswith("quilt3d_") and base.endswith(".3mf") and base != keep:
                try:
                    ftp.delete(f"{d}{base}")
                    removed += 1
                except (OSError, ftplib.Error, EOFError):
                    pass
    return removed


# A1 mini, A1, P1P, P1S: these start prints from file:///sdcard/.
SDCARD_MODELS = {"N1", "N2S", "C11", "C12"}

# Where Bambu Studio and friends leave job files, depending on model and firmware.
_JOB_DIRS = ("/", "/cache", "/sdcard", "/model")
MAX_PREVIEW_DOWNLOAD = 300 * 1024 * 1024


def download_job_file(ip: str, access_code: str, task_name: str, gcode_file: str,
                      dest: Path) -> str | None:
    """Find the .3mf a printer is printing and download it. Used to get previews for
    prints that weren't started by quilt3d. Returns the remote path, or None."""
    wanted = {Path(gcode_file).name.lower()} if gcode_file.lower().endswith(".3mf") else set()
    stem = task_name.lower()
    with _ftp(ip, access_code) as ftp:
        candidates = []
        for d in _JOB_DIRS:
            try:
                names = ftp.nlst(d)
            except ftplib.all_errors:
                continue
            for n in names:
                base = n.rsplit("/", 1)[-1]
                low = base.lower()
                if not low.endswith(".3mf"):
                    continue
                path = n if n.startswith("/") else f"{d.rstrip('/')}/{base}"
                if low in wanted:
                    candidates.insert(0, path)
                elif stem and low.startswith(stem):
                    candidates.append(path)
        if not candidates:
            return None
        path = candidates[0]
        try:
            ftp.voidcmd("TYPE I")
            if (ftp.size(path) or 0) > MAX_PREVIEW_DOWNLOAD:
                return None
        except ftplib.all_errors:
            pass
        with open(dest, "wb") as fp:
            ftp.retrbinary(f"RETR {path}", fp.write)
        return path


def probe(ip: str, timeout: float = 3.0) -> bool:
    """Quick reachability check for the admin form."""
    try:
        with socket.create_connection((ip, MQTT_PORT), timeout=timeout):
            return True
    except OSError:
        return False
