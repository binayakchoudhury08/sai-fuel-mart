"""Small helper: keys and passwords kept in the FleetPump database are encrypted with the site's SECRET_KEY."""
import base64
import hashlib
import json

from flask import current_app


def _f():
    from cryptography.fernet import Fernet
    k = hashlib.sha256(("fleetpump:" + str(current_app.secret_key)).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(k))


def seal(value):
    if value in (None, "", {}):
        return ""
    raw = json.dumps(value) if not isinstance(value, str) else "s:" + value
    return _f().encrypt(raw.encode()).decode()


def open_(token, default=None):
    if not token:
        return default
    try:
        raw = _f().decrypt(token.encode()).decode()
    except Exception:
        return default
    return raw[2:] if raw.startswith("s:") else json.loads(raw)
