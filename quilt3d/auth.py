"""Auth adapter. Each provider is a function that resolves a request/token to a user dict.
Adding a new provider (GitHub, magic link, etc.) means: a new function here, new routes in
app.py, and new rows in the credentials table — nothing else changes."""

import json
import urllib.error
import urllib.parse
import urllib.request

import bcrypt

from . import db
from .config import GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode(), hashed.encode())


def authenticate_password(username: str, password: str) -> dict | None:
    """Password provider. Returns the user dict on success, None on failure."""
    cred = db.get_credential("password", username.strip().lower())
    if not cred or not cred["secret"]:
        return None
    if not verify_password(password, cred["secret"]):
        return None
    return db.get_user(cred["user_id"])


# ---- GitHub OAuth ---------------------------------------------------------
# Accounts are keyed on the numeric GitHub account id (never the login name, which a user can
# change), stored as credentials(provider="github", provider_uid=<id>). The login name is kept
# in `secret` only for display.
#
# The client id/secret are set from the admin panel (settings table). The QUILT_GITHUB_*
# environment variables, if set, act as a fallback so existing deployments keep working.

_GITHUB_AUTHORIZE = "https://github.com/login/oauth/authorize"
_GITHUB_TOKEN = "https://github.com/login/oauth/access_token"
_GITHUB_USER = "https://api.github.com/user"


def github_credentials() -> tuple[str, str]:
    """(client_id, client_secret) from admin settings, falling back to env vars."""
    return (db.get_setting("github_client_id") or GITHUB_CLIENT_ID,
            db.get_setting("github_client_secret") or GITHUB_CLIENT_SECRET)


def github_enabled() -> bool:
    client_id, client_secret = github_credentials()
    return bool(client_id and client_secret)


def github_required_org() -> str:
    """The org a GitHub user must belong to, or "" for no restriction."""
    return db.get_setting("github_required_org", "").strip()


def github_authorize_url(state: str, redirect_uri: str) -> str:
    client_id, _ = github_credentials()
    # read:org is only needed (and only worth asking the user for) when we gate on org membership.
    scope = "read:user read:org" if github_required_org() else "read:user"
    return _GITHUB_AUTHORIZE + "?" + urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scope,
        "state": state,
    })


def _post_json(url: str, data: dict) -> dict:
    req = urllib.request.Request(
        url, data=urllib.parse.urlencode(data).encode(),
        headers={"Accept": "application/json", "User-Agent": "quilt3d"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)


def _get_json(url: str, token: str, accept: str = "application/json") -> dict:
    req = urllib.request.Request(url, headers={
        "Accept": accept,
        "Authorization": f"Bearer {token}",
        "User-Agent": "quilt3d",
    })
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)


def _github_in_org(token: str, org: str) -> bool:
    """Whether the token's owner is an active member of `org`. Needs the read:org scope to see
    private membership. Raises on network errors other than a 404 (= not a member)."""
    url = f"https://api.github.com/user/memberships/orgs/{urllib.parse.quote(org)}"
    try:
        return _get_json(url, token).get("state") == "active"
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):  # 404 = not a member; 403 = org blocks it / SSO not granted
            return False
        raise


def github_fetch_account(code: str, redirect_uri: str, required_org: str = "") -> dict | None:
    """Exchange an OAuth code for the GitHub account. Returns {id, login, name} (plus in_org
    when required_org is given) or None. Raises on network errors so the caller can tell
    "GitHub said no" from "GitHub unreachable"."""
    client_id, client_secret = github_credentials()
    token = _post_json(_GITHUB_TOKEN, {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "redirect_uri": redirect_uri,
    }).get("access_token")
    if not token:
        return None
    me = _get_json(_GITHUB_USER, token)
    if not me.get("id"):
        return None
    account = {"id": str(me["id"]), "login": me.get("login") or "",
               "name": me.get("name") or me.get("login") or "GitHub user"}
    if required_org:
        account["in_org"] = _github_in_org(token, required_org)
    return account


# ---- Generic OAuth2 / OpenID providers ------------------------------------
# Admin-configured providers (db.oauth_providers). A provider is "enabled" for sign-in once it
# has a client id/secret and the three URLs. Accounts are keyed on provider="oauth:<slug>" and
# the id read from userinfo[id_field], so a renamed login name never loses the link.

def oauth_provider_ready(provider: dict) -> bool:
    return all(provider.get(k) for k in
               ("client_id", "client_secret", "authorize_url", "token_url", "userinfo_url"))


def oauth_authorize_url(provider: dict, state: str, redirect_uri: str) -> str:
    params = {
        "client_id": provider["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "state": state,
    }
    if provider.get("scopes", "").strip():
        params["scope"] = provider["scopes"].strip()
    sep = "&" if "?" in provider["authorize_url"] else "?"
    return provider["authorize_url"] + sep + urllib.parse.urlencode(params)


def _oauth_access_token(provider: dict, code: str, redirect_uri: str) -> str | None:
    req = urllib.request.Request(
        provider["token_url"],
        data=urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": provider["client_id"],
            "client_secret": provider["client_secret"],
        }).encode(),
        headers={"Accept": "application/json", "User-Agent": "quilt3d"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        raw = resp.read().decode()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        # Some providers return the token form-encoded (e.g. ?access_token=...&token_type=...).
        payload = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
    return payload.get("access_token")


def oauth_fetch_account(provider: dict, code: str, redirect_uri: str) -> dict | None:
    """Exchange a code for the account at a configured provider. Returns {id, login, name} or
    None. Raises on network errors so the caller can tell refusal from unreachable."""
    token = _oauth_access_token(provider, code, redirect_uri)
    if not token:
        return None
    info = _get_json(provider["userinfo_url"], token)
    uid = info.get(provider["id_field"] or "sub")
    if uid in (None, ""):
        return None
    login = info.get(provider["login_field"]) if provider.get("login_field") else ""
    name = info.get(provider["name_field"]) if provider.get("name_field") else ""
    return {"id": str(uid), "login": str(login or ""),
            "name": str(name or login or provider["name"] + " user")}
