"""Auth adapter. Each provider is a function that resolves a request/token to a user dict.
Adding a new provider (GitHub, magic link, etc.) means: a new function here, new routes in
app.py, and new rows in the credentials table — nothing else changes."""

import bcrypt

from . import db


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
