"""Sign-in, roles, audit trail and approvals.

Roles, each including the ones before it:

=========  ===================================================================================
viewer     sees everything: the twin, its history, propagation, AI opinions, simulations
operator   also runs what-if simulations, optimisations and self-calibration; requests approval
engineer   also reads the audit trail
admin      also decides on approval requests (never their own) and manages users
=========  ===================================================================================

Sessions are signed cookies (HttpOnly, SameSite=Strict). A request that changes something must
also carry ``X-Requested-With: simucore``: another site cannot send that header without the
browser asking this server first, which it refuses (CORS).

Every sign-in, every change, every decision is written to the audit trail, which is append-only
in the database. Without a database (tests, outages) users, audit entries and requests are kept
in memory, and only the bootstrap administrator can sign in.
"""

from __future__ import annotations

import logging
import secrets
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, Request, WebSocket

from app.core.config import Settings
from app.security.crypto import hash_password, sign, unsign, verify_password

log = logging.getLogger("simucore.security")
COOKIE = "simucore_session"
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "simucore"
ROLES = ("viewer", "operator", "engineer", "admin")
RANK = {r: i for i, r in enumerate(ROLES)}
WINDOW_S = 300


@dataclass
class User:
    username: str
    role: str
    display_name: str | None = None
    password_hash: str | None = None
    active: bool = True

    def view(self) -> dict:
        return {"username": self.username, "role": self.role, "display_name": self.display_name,
                "active": self.active}


class AuthStore:
    def __init__(self, settings: Settings, history=None) -> None:
        self.settings = settings
        self.history = history  # TwinHistory: its database connection, or None
        self.secret = settings.auth_secret or secrets.token_urlsafe(32)
        if not settings.auth_secret and settings.auth_enabled:
            log.warning("SIMUCORE_AUTH_SECRET is not set: sessions end when the backend restarts")
        self.memory_users: dict[str, User] = {}
        if settings.admin_user and settings.admin_password:
            self.memory_users[settings.admin_user] = User(
                settings.admin_user, "admin", "Administrator",
                hash_password(settings.admin_password))
        self.revoked: set[str] = set()
        self.failures: dict[tuple[str, str], deque] = defaultdict(deque)
        self.audit_memory: deque[dict] = deque(maxlen=2000)
        self.requests_memory: dict[str, dict] = {}

    # ---------------------------------------------------------------------- database
    @property
    def db(self) -> bool:
        return self.history is not None and self.history.pool is not None

    async def _fetch(self, sql: str, *args) -> list:
        return await self.history._fetch(sql, *args)

    async def _execute(self, sql: str, *args) -> str:
        async with self.history._conn() as conn:
            return await conn.execute(sql, *args)

    async def bootstrap(self) -> None:
        """Puts the bootstrap administrator into the database, if there is one."""
        s = self.settings
        if not (s.admin_user and s.admin_password and self.db):
            return
        try:
            rows = await self._fetch("SELECT username FROM app_user WHERE username = $1",
                                     s.admin_user)
            if not rows:
                await self._execute(
                    "INSERT INTO app_user (username, display_name, role, password_hash) "
                    "VALUES ($1, 'Administrator', 'admin', $2)",
                    s.admin_user, self.memory_users[s.admin_user].password_hash)
                await self.audit("system", "user.bootstrap", s.admin_user, {"role": "admin"})
        except Exception as exc:  # noqa: BLE001 - the in-memory administrator still works
            log.warning("could not store the bootstrap administrator: %s", exc)

    async def find(self, username: str) -> User | None:
        if self.db:
            try:
                rows = await self._fetch(
                    "SELECT username, role::text AS role, display_name, password_hash, active "
                    "FROM app_user WHERE username = $1", username)
                if rows:
                    r = rows[0]
                    return User(r["username"], r["role"], r["display_name"], r["password_hash"],
                                r["active"])
            except Exception as exc:  # noqa: BLE001
                log.warning("user lookup failed, using the bootstrap account only: %s", exc)
        return self.memory_users.get(username)

    # ------------------------------------------------------------------- sessions
    def throttled(self, username: str, client: str) -> bool:
        q = self.failures[(username, client)]
        now = time.monotonic()
        while q and now - q[0] > WINDOW_S:
            q.popleft()
        return len(q) >= self.settings.login_attempts

    def failed(self, username: str, client: str) -> None:
        self.failures[(username, client)].append(time.monotonic())

    async def login(self, username: str, password: str, client: str) -> tuple[User, str] | None:
        if self.throttled(username, client):
            raise HTTPException(429, "Too many failed sign-ins: wait five minutes")
        user = await self.find(username)
        ok = verify_password(password, user.password_hash if user else None)
        if not ok or user is None or not user.active:
            self.failed(username, client)
            await self.audit(username, "auth.login", None, {}, outcome="denied", client=client)
            return None
        self.failures.pop((username, client), None)
        exp = time.time() + self.settings.session_hours * 3600
        token = sign({"u": user.username, "r": user.role, "exp": exp,
                      "jti": secrets.token_urlsafe(12)}, self.secret)
        if self.db:
            try:
                await self._execute("UPDATE app_user SET last_login = now() WHERE username = $1",
                                    user.username)
            except Exception:  # noqa: BLE001
                pass
        await self.audit(user.username, "auth.login", None, {}, role=user.role, client=client)
        return user, token

    def session(self, token: str | None) -> dict | None:
        if not token:
            return None
        p = unsign(token, self.secret)
        if p is None or p.get("jti") in self.revoked or p.get("r") not in RANK:
            return None
        return p

    def revoke(self, token: str | None) -> dict | None:
        p = self.session(token)
        if p:
            self.revoked.add(p["jti"])
        return p

    # ---------------------------------------------------------------------- audit
    async def audit(self, actor: str, action: str, target: str | None, details: dict,
                    role: str | None = None, outcome: str = "ok", client: str | None = None,
                    request_id: str | None = None) -> None:
        entry = {"ts": datetime.now(UTC), "actor": actor, "role": role, "action": action,
                 "target": target, "details": details, "outcome": outcome, "client": client,
                 "request_id": request_id}
        self.audit_memory.append(entry)
        log.info("audit %s %s %s %s", actor, action, target or "", outcome)
        if self.history is not None:
            from app.digital_twin.history import _dump

            self.history._push(
                "INSERT INTO audit_log (ts, actor, action, target, details, role, outcome, "
                "request_id, client) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)",
                (entry["ts"], actor, action, target, _dump(details), role, outcome, request_id,
                 client))

    async def audit_entries(self, limit: int, actor: str | None = None) -> list[dict]:
        if self.db:
            try:
                rows = await self._fetch(
                    "SELECT ts, actor, role, action, target, details, outcome, client, request_id "
                    "FROM audit_log WHERE ($1::text IS NULL OR actor = $1) "
                    "ORDER BY ts DESC, id DESC LIMIT $2", actor, limit)
                import json

                return [{**dict(r), "ts": r["ts"].isoformat(),
                         "details": json.loads(r["details"]) if r["details"] else {}}
                        for r in rows]
            except Exception as exc:  # noqa: BLE001
                log.warning("audit trail unavailable, showing this process's entries: %s", exc)
        out = [e for e in reversed(self.audit_memory) if actor is None or e["actor"] == actor]
        return [{**e, "ts": e["ts"].isoformat()} for e in out[:limit]]

    # ------------------------------------------------------------------- users
    async def users(self) -> list[dict]:
        if self.db:
            rows = await self._fetch("SELECT username, role::text AS role, display_name, active, "
                                     "last_login FROM app_user ORDER BY username")
            return [{**dict(r), "last_login": r["last_login"].isoformat() if r["last_login"]
                     else None} for r in rows]
        return [u.view() for u in self.memory_users.values()]

    async def create_user(self, username: str, password: str, role: str,
                          display_name: str | None) -> dict:
        if await self.find(username):
            raise HTTPException(409, f"User {username!r} exists")
        u = User(username, role, display_name, hash_password(password))
        if self.db:
            await self._execute("INSERT INTO app_user (username, display_name, role, password_hash)"
                                " VALUES ($1, $2, $3::user_role, $4)", username, display_name,
                                role, u.password_hash)
        else:
            self.memory_users[username] = u
        return u.view()

    async def update_user(self, username: str, role: str | None, active: bool | None) -> dict:
        u = await self.find(username)
        if u is None:
            raise HTTPException(404, f"Unknown user {username!r}")
        if role is not None:
            u.role = role
        if active is not None:
            u.active = active
        if self.db:
            await self._execute("UPDATE app_user SET role = $2::user_role, active = $3 "
                                "WHERE username = $1", username, u.role, u.active)
        else:
            self.memory_users[username] = u
        return u.view()

    # --------------------------------------------------------------- approvals
    async def create_request(self, by: str, kind: str, title: str, source_ref: str | None,
                             details: dict) -> dict:
        r = {"id": str(uuid.uuid4()), "created_at": datetime.now(UTC).isoformat(),
             "requested_by": by, "kind": kind, "title": title, "source_ref": source_ref,
             "details": details, "status": "pending", "decided_by": None, "decided_at": None,
             "decision_note": None}
        if self.db:
            from app.digital_twin.history import _dump

            await self._execute(
                "INSERT INTO action_request (id, created_at, requested_by, kind, title, "
                "source_ref, details) VALUES ($1,$2,$3,$4,$5,$6,$7)",
                uuid.UUID(r["id"]), datetime.fromisoformat(r["created_at"]), by, kind, title,
                source_ref, _dump(details))
        else:
            self.requests_memory[r["id"]] = r
        return r

    async def requests(self, status: str | None = None) -> list[dict]:
        if self.db:
            import json

            rows = await self._fetch("SELECT * FROM action_request WHERE ($1::text IS NULL OR "
                                     "status = $1) ORDER BY created_at DESC LIMIT 200", status)
            return [{**dict(r), "id": str(r["id"]), "created_at": r["created_at"].isoformat(),
                     "decided_at": r["decided_at"].isoformat() if r["decided_at"] else None,
                     "details": json.loads(r["details"])} for r in rows]
        return [r for r in sorted(self.requests_memory.values(), key=lambda x: x["created_at"],
                                  reverse=True) if status is None or r["status"] == status]

    async def decide(self, rid: str, by: str, status: str, note: str | None) -> dict:
        found = [r for r in await self.requests() if r["id"] == rid]
        if not found:
            raise HTTPException(404, f"Unknown request {rid}")
        r = found[0]
        if r["status"] != "pending":
            raise HTTPException(409, f"The request is already {r['status']}")
        if status in ("approved", "rejected") and r["requested_by"] == by:
            raise HTTPException(403, "Four eyes: nobody decides on their own request")
        if status == "withdrawn" and r["requested_by"] != by:
            raise HTTPException(403, "Only the requester can withdraw a request")
        now = datetime.now(UTC)
        if self.db:
            await self._execute("UPDATE action_request SET status = $2, decided_by = $3, "
                                "decided_at = $4, decision_note = $5 WHERE id = $1",
                                uuid.UUID(rid), status, by, now, note)
        r.update(status=status, decided_by=by, decided_at=now.isoformat(), decision_note=note)
        if not self.db:
            self.requests_memory[rid] = r
        return r


# ----------------------------------------------------------------------- dependencies
def store(request: Request | WebSocket) -> AuthStore:
    return request.app.state.auth


def client_of(request: Request | WebSocket) -> str:
    fwd = request.headers.get("x-forwarded-for")
    return (fwd.split(",")[0].strip() if fwd else (request.client.host if request.client
                                                   else "unknown"))[:64]


def require(role: str):
    """A dependency: the request must come from a signed-in user with at least ``role``.
    Changing requests must also carry the anti-forgery header."""

    async def check(request: Request) -> dict[str, Any]:
        st: AuthStore = request.app.state.auth
        if not st.settings.auth_enabled:
            user = {"u": "anonymous", "r": "admin"}
        else:
            user = st.session(request.cookies.get(COOKIE))
            if user is None:
                raise HTTPException(401, "Sign in first", headers={"WWW-Authenticate": "Cookie"})
            if RANK[user["r"]] < RANK[role]:
                await st.audit(user["u"], f"denied {request.method} {request.url.path}", None,
                               {}, role=user["r"], outcome="denied", client=client_of(request))
                raise HTTPException(403, f"This needs the role {role} or higher")
            if request.method not in ("GET", "HEAD", "OPTIONS") and \
                    request.headers.get(CSRF_HEADER) != CSRF_VALUE:
                raise HTTPException(403, f"Missing {CSRF_HEADER} header")
        request.state.user = user
        return user

    return check


async def websocket_user(ws: WebSocket) -> dict | None:
    """The user of a WebSocket, or None (the caller closes it). The origin must be allowed."""
    st: AuthStore = ws.app.state.auth
    if not st.settings.auth_enabled:
        return {"u": "anonymous", "r": "admin"}
    origin = ws.headers.get("origin")
    host = ws.headers.get("host", "")
    allowed = set(st.settings.cors_origins) | {f"http://{host}", f"https://{host}"}
    if origin and origin not in allowed:
        await st.audit("unknown", "ws.denied", ws.url.path, {"origin": origin}, outcome="denied",
                       client=client_of(ws))
        return None
    return st.session(ws.cookies.get(COOKIE))
