"""Sign-in, roles, anti-forgery, WebSocket protection, approvals and the audit trail."""

import json
import re
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core.config import Settings
from app.main import create_app
from app.security.crypto import hash_password, sign, unsign, verify_password

H = {"X-Requested-With": "simucore"}
ADMIN = ("root", "correct horse battery staple")


# ------------------------------------------------------------------------ crypto
def test_passwords():
    h = hash_password("s3cret-enough", iterations=1000)
    assert h.startswith("pbkdf2_sha256$1000$") and verify_password("s3cret-enough", h)
    assert not verify_password("s3cret-enoug", h)
    assert not verify_password("x", None) and not verify_password("x", "garbage")
    assert hash_password("same", 1000) != hash_password("same", 1000)  # salted


def test_sessions():
    tok = sign({"u": "a", "r": "viewer", "exp": time.time() + 60, "jti": "1"}, "k")
    assert unsign(tok, "k")["u"] == "a"
    assert unsign(tok, "other") is None
    body, mac = tok.split(".")
    forged = sign({"u": "a", "r": "admin", "exp": time.time() + 60, "jti": "1"}, "k").split(".")[0]
    assert unsign(f"{forged}.{mac}", "k") is None
    assert unsign(sign({"u": "a", "r": "viewer", "exp": time.time() - 1}, "k"), "k") is None
    assert unsign("nonsense", "k") is None


# ------------------------------------------------------------------------ the app
@pytest.fixture
def client():
    s = Settings(auth_enabled=True, auth_secret="test-secret", admin_user=ADMIN[0],
                 admin_password=ADMIN[1], twin_monitoring_ws="ws://127.0.0.1:9/ws",
                 twin_ai_ws=None, whatif_selfcal_interval_s=0)
    with TestClient(create_app(s)) as c:
        yield c


def login(c, user, password, headers=H):
    return c.post("/api/v2/auth/login", json={"username": user, "password": password},
                  headers=headers)


def as_admin(c):
    assert login(c, *ADMIN).status_code == 200


def add_user(c, name, role, password="long-enough-password"):
    r = c.post("/api/v2/users", json={"username": name, "password": password, "role": role},
               headers=H)
    assert r.status_code == 200, r.text


def fill(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "00000000-0000-0000-0000-000000000000", path)


def test_every_api_route_needs_a_session(client):
    open_ = {"/api/v1/health", "/api/v1/ready", "/api/v2/auth/login", "/api/v2/auth/logout"}
    checked = 0
    # every documented route (included routers are nested in this FastAPI version)
    for path, ops in client.app.openapi()["paths"].items():
        if not path.startswith("/api/") or path in open_:
            continue
        for method in ops:
            r = client.request(method.upper(), fill(path), headers=H)
            assert r.status_code == 401, (method, path, r.status_code)
            checked += 1
    assert checked >= 45  # 49 when this was written
    assert client.get("/api/v1/health").status_code == 200
    assert client.get("/metrics/").status_code == 200  # Prometheus scrapes without a session


def test_websockets_need_a_session_and_an_allowed_origin(client):
    for path in ("/ws/v2/twin", "/ws/twin"):
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(path) as ws:
            ws.receive_json()
    as_admin(client)
    with client.websocket_connect("/ws/twin") as ws:
        assert ws.receive_json()["type"] == "snapshot"
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(
            "/ws/twin", headers={"origin": "https://evil.example"}) as ws:
        ws.receive_json()


def test_sign_in(client):
    assert login(client, "root", "wrong").status_code == 401
    assert login(client, "nobody", "x").status_code == 401
    assert login(client, *ADMIN, headers={}).status_code == 403  # anti-forgery header
    r = login(client, *ADMIN)
    assert r.status_code == 200 and r.json()["user"]["role"] == "admin"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    me = client.get("/api/v2/auth/me").json()
    assert me["username"] == "root" and me["can"]["decide"]
    assert client.get("/api/v2/auth/check").status_code == 204
    client.post("/api/v2/auth/logout", headers=H)
    assert client.get("/api/v2/auth/me").status_code == 401


def test_a_signed_out_session_stays_dead(client):
    as_admin(client)
    token = client.cookies.get("simucore_session")
    client.post("/api/v2/auth/logout", headers=H)
    client.cookies.set("simucore_session", token)
    assert client.get("/api/v2/auth/me").status_code == 401


def test_guessing_is_throttled(client):
    for _ in range(5):
        assert login(client, "root", "guess").status_code == 401
    assert login(client, *ADMIN).status_code == 429  # even the right password, for a while


def test_roles(client):
    as_admin(client)
    add_user(client, "vera", "viewer")
    add_user(client, "otto", "operator")
    add_user(client, "erin", "engineer")
    client.post("/api/v2/auth/logout", headers=H)
    assert login(client, "vera", "long-enough-password").status_code == 200
    assert client.get("/api/v2/twin").status_code == 200
    assert client.get("/api/v2/whatif/scenarios").status_code == 200
    assert client.post("/api/v2/whatif/run", json={}, headers=H).status_code == 403
    assert client.post("/api/v2/optimize", json={}, headers=H).status_code == 403
    assert client.get("/api/v2/audit").status_code == 403
    assert client.get("/api/v2/users").status_code == 403
    client.post("/api/v2/auth/logout", headers=H)
    login(client, "otto", "long-enough-password")
    assert client.post("/api/v2/whatif/run", json={"duration_s": 5}).status_code == 403  # no header
    assert client.post("/api/v2/whatif/run", json={"duration_s": 5}, headers=H).status_code == 422
    assert client.get("/api/v2/audit").status_code == 403
    client.post("/api/v2/auth/logout", headers=H)
    login(client, "erin", "long-enough-password")
    assert client.get("/api/v2/audit").status_code == 200
    assert client.post("/api/v2/users", json={"username": "x1", "password": "p" * 12},
                       headers=H).status_code == 403


def test_user_management(client):
    as_admin(client)
    assert client.post("/api/v2/users", json={"username": "short", "password": "short"},
                       headers=H).status_code == 422
    add_user(client, "otto", "operator")
    assert client.post("/api/v2/users", json={"username": "otto", "password": "p" * 12},
                       headers=H).status_code == 409
    assert client.patch("/api/v2/users/otto", json={"active": False}, headers=H).json()[
        "active"] is False
    assert client.patch("/api/v2/users/root", json={"active": False},
                        headers=H).status_code == 409  # no locking yourself out
    client.post("/api/v2/auth/logout", headers=H)
    assert login(client, "otto", "long-enough-password").status_code == 401  # deactivated


def test_approvals_need_four_eyes_and_execute_nothing(client):
    as_admin(client)
    add_user(client, "otto", "operator")
    add_user(client, "olga", "operator")
    client.post("/api/v2/auth/logout", headers=H)
    login(client, "otto", "long-enough-password")
    r = client.post("/api/v2/approvals", json={"title": "Apply the balanced configuration",
                                                "source_ref": "opt-1:balanced",
                                                "details": {"servers": 2}}, headers=H).json()
    assert r["status"] == "pending"
    rid = r["id"]
    assert client.post(f"/api/v2/approvals/{rid}/decision", json={"status": "approved"},
                       headers=H).status_code == 403  # operators do not decide
    client.post("/api/v2/auth/logout", headers=H)
    login(client, "olga", "long-enough-password")
    assert client.post(f"/api/v2/approvals/{rid}/decision", json={"status": "withdrawn"},
                       headers=H).status_code == 403  # only the requester withdraws
    client.post("/api/v2/auth/logout", headers=H)
    as_admin(client)
    d = client.post(f"/api/v2/approvals/{rid}/decision", json={"status": "approved",
                                                                "note": "after review"},
                    headers=H).json()
    assert d["status"] == "approved" and d["decided_by"] == "root"
    assert "does not carry out" in d["note"]
    assert client.post(f"/api/v2/approvals/{rid}/decision", json={"status": "rejected"},
                       headers=H).status_code == 409  # decided already
    own = client.post("/api/v2/approvals", json={"title": "mine"}, headers=H).json()
    assert client.post(f"/api/v2/approvals/{own['id']}/decision", json={"status": "approved"},
                       headers=H).status_code == 403  # nobody approves their own request
    assert [a["status"] for a in client.get("/api/v2/approvals").json()] == ["pending", "approved"]


def test_the_audit_trail(client):
    login(client, "root", "wrong")
    as_admin(client)
    client.post("/api/v2/approvals", json={"title": "t"},
                headers={**H, "X-Request-ID": "req-12345678"})
    entries = client.get("/api/v2/audit").json()
    actions = [e["action"] for e in entries]
    assert "auth.login" in actions and "approval.request" in actions
    assert "POST /api/v2/approvals" in actions
    denied = [e for e in entries if e["action"] == "auth.login" and e["outcome"] == "denied"]
    assert denied and denied[0]["actor"] == "root"
    post = next(e for e in entries if e["action"] == "POST /api/v2/approvals")
    assert post["request_id"] == "req-12345678" and post["role"] == "admin"
    assert all("password" not in json.dumps(e).lower() for e in entries)


def test_errors_do_not_leak(client):
    as_admin(client)

    async def boom():
        raise RuntimeError("secret internals")
    client.app.router.add_api_route("/api/v2/boom", boom)
    r = client.get("/api/v2/boom")
    assert r.status_code == 500 and "secret" not in r.text
    assert r.json()["request_id"] == r.headers["x-request-id"]
