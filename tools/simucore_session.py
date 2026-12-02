"""Signs the test harnesses in to SimuCore, the way the 3D page does.

    from simucore_session import login, alogin, ws_headers, credentials

The credentials come from SIMUCORE_ADMIN_USER / SIMUCORE_ADMIN_PASSWORD, from the environment or
the repository's .env (local development values, never committed). Harnesses that start their
own Docker stack generate their own and pass them with ``credentials(override)``.
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEADER = {"X-Requested-With": "simucore"}
COOKIE = "simucore_session"


def credentials(override: dict | None = None) -> tuple[str, str]:
    if override and override.get("SIMUCORE_ADMIN_USER"):
        return override["SIMUCORE_ADMIN_USER"], override["SIMUCORE_ADMIN_PASSWORD"]
    env = dict(os.environ)
    dot = ROOT / ".env"
    if "SIMUCORE_ADMIN_PASSWORD" not in env and dot.exists():
        for line in dot.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip())
    user, pw = env.get("SIMUCORE_ADMIN_USER"), env.get("SIMUCORE_ADMIN_PASSWORD")
    if not (user and pw):
        raise RuntimeError("set SIMUCORE_ADMIN_USER and SIMUCORE_ADMIN_PASSWORD (in .env)")
    return user, pw


def _check(r) -> None:
    if r.status_code != 200:
        raise RuntimeError(f"sign-in failed: {r.status_code} {r.text[:200]}")


def login(client, base: str = "http://127.0.0.1:8000", override: dict | None = None):
    """A synchronous httpx client, signed in: the session cookie stays in its jar."""
    user, pw = credentials(override)
    _check(client.post(f"{base}/api/v2/auth/login", json={"username": user, "password": pw},
                       headers=HEADER))
    client.headers.update(HEADER)  # changing requests need it too
    return client


async def alogin(client, base: str = "http://127.0.0.1:8000", override: dict | None = None):
    user, pw = credentials(override)
    _check(await client.post(f"{base}/api/v2/auth/login",
                             json={"username": user, "password": pw}, headers=HEADER))
    client.headers.update(HEADER)
    return client


def ws_headers(client) -> dict:
    """Headers for a WebSocket connection with the client's session."""
    token = client.cookies.get(COOKIE)
    return {"Cookie": f"{COOKIE}={token}"} if token else {}
