import logging
import os
import secrets
from pathlib import Path

log = logging.getLogger(__name__)

DATA_DIR = Path(os.environ.get("QUILT_DATA_DIR", "data")).resolve()
UPLOAD_DIR = DATA_DIR / "uploads"
THUMB_DIR = DATA_DIR / "thumbs"
DB_PATH = DATA_DIR / "quilt3d.db"

MAX_UPLOAD_MB = int(os.environ.get("QUILT_MAX_UPLOAD_MB", "512"))
ORCA_SLICER = os.environ.get("QUILT_ORCA_SLICER", "").strip()
ORCA_PROFILES_DIR = Path(os.environ.get("QUILT_ORCA_PROFILES_DIR", DATA_DIR / "orca-profiles")).resolve()
ORCA_CONFIG_DIR = DATA_DIR / "orca-config"
ORCA_PROFILE_CATALOG_DIR = Path(
    os.environ.get("QUILT_ORCA_PROFILE_CATALOG_DIR", "/opt/orca-profile-catalog")
).resolve()

for d in (DATA_DIR, UPLOAD_DIR, THUMB_DIR):
    d.mkdir(parents=True, exist_ok=True)


def _secret_key() -> str:
    if key := os.environ.get("QUILT_SECRET_KEY"):
        return key
    path = DATA_DIR / "secret_key"
    if path.exists():
        return path.read_text().strip()
    key = secrets.token_urlsafe(32)
    path.write_text(key)
    path.chmod(0o600)
    return key


SECRET_KEY = _secret_key()

# GitHub sign-in is optional: set both to enable it (OAuth app at github.com/settings/developers,
# callback URL "<your-url>/auth/github/callback").
GITHUB_CLIENT_ID = os.environ.get("QUILT_GITHUB_CLIENT_ID", "").strip()
GITHUB_CLIENT_SECRET = os.environ.get("QUILT_GITHUB_CLIENT_SECRET", "").strip()

ADMIN_PASSWORD = os.environ.get("QUILT_ADMIN_PASSWORD") or ""
if not ADMIN_PASSWORD:
    ADMIN_PASSWORD = secrets.token_urlsafe(9)
    log.warning(
        "QUILT_ADMIN_PASSWORD not set, using a temporary admin password for this run: %s",
        ADMIN_PASSWORD,
    )
