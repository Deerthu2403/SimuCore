"""Passwords and session tokens. Standard library only.

* Passwords: PBKDF2-HMAC-SHA256, 600 000 iterations, 16-byte random salt, stored as
  ``pbkdf2_sha256$iterations$salt$hash`` (hex). Compared in constant time.
* Sessions: a small JSON payload (user, role, expiry, id) and its HMAC-SHA256 signature with the
  server's secret, both base64url. A token is valid only while its signature, expiry and id hold;
  signing out revokes the id.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time

ITERATIONS = 600_000


def hash_password(password: str, iterations: int = ITERATIONS) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations).hex()
    return f"pbkdf2_sha256${iterations}${salt}${digest}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        # spend the same time as a real check, so that unknown users cannot be told apart
        hashlib.pbkdf2_hmac("sha256", password.encode(), b"0" * 32, ITERATIONS)
        return False
    try:
        scheme, iterations, salt, digest = stored.split("$")
        if scheme != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iterations))
        return hmac.compare_digest(got.hex(), digest)
    except (ValueError, TypeError):
        return False


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(payload: dict, secret: str) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    mac = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
    return f"{body}.{_b64(mac)}"


def unsign(token: str, secret: str, now: float | None = None) -> dict | None:
    """The payload, or None if the token is forged, malformed or expired."""
    try:
        body, mac = token.split(".")
        want = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(_unb64(mac), want):
            return None
        payload = json.loads(_unb64(body))
    except (ValueError, TypeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("exp", 0) < (now or time.time()):
        return None
    return payload
