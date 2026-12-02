"""Sign-in, users, audit trail and approval of operational actions."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, Field

from app.security.auth import (
    COOKIE,
    CSRF_HEADER,
    CSRF_VALUE,
    ROLES,
    AuthStore,
    client_of,
    require,
)

router = APIRouter(prefix="/api/v2", tags=["security"])
Name = Field(pattern=r"^[A-Za-z0-9_.@-]{2,64}$")


class Login(BaseModel):
    model_config = {"extra": "forbid"}
    username: str = Name
    password: str = Field(min_length=1, max_length=200)


class NewUser(BaseModel):
    model_config = {"extra": "forbid"}
    username: str = Name
    password: str = Field(min_length=12, max_length=200)
    role: Literal["viewer", "operator", "engineer", "admin"] = "viewer"
    display_name: str | None = Field(default=None, max_length=100)


class UserChange(BaseModel):
    model_config = {"extra": "forbid"}
    role: Literal["viewer", "operator", "engineer", "admin"] | None = None
    active: bool | None = None


class ActionRequest(BaseModel):
    model_config = {"extra": "forbid"}
    kind: Literal["apply_configuration"] = "apply_configuration"
    title: str = Field(min_length=1, max_length=200)
    source_ref: str | None = Field(default=None, max_length=200)
    details: dict = Field(default_factory=dict)


class Decision(BaseModel):
    model_config = {"extra": "forbid"}
    status: Literal["approved", "rejected", "withdrawn"]
    note: str | None = Field(default=None, max_length=1000)


def _store(request: Request) -> AuthStore:
    return request.app.state.auth


# ------------------------------------------------------------------------- sessions
@router.post("/auth/login")
async def login(request: Request, response: Response, body: Login) -> dict:
    st = _store(request)
    if request.headers.get(CSRF_HEADER) != CSRF_VALUE:
        raise HTTPException(403, f"Missing {CSRF_HEADER} header")
    got = await st.login(body.username, body.password, client_of(request))
    if got is None:
        raise HTTPException(401, "Wrong user name or password")
    user, token = got
    response.set_cookie(COOKIE, token, httponly=True, samesite="strict",
                        secure=st.settings.secure_cookies,
                        max_age=int(st.settings.session_hours * 3600), path="/")
    return {"user": user.view()}


@router.post("/auth/logout")
async def logout(request: Request, response: Response) -> dict:
    st = _store(request)
    p = st.revoke(request.cookies.get(COOKIE))
    if p:
        await st.audit(p["u"], "auth.logout", None, {}, role=p["r"], client=client_of(request))
    response.delete_cookie(COOKIE, path="/")
    return {"signed_out": True}


@router.get("/auth/me")
async def me(user: dict = Depends(require("viewer"))) -> dict:
    return {"username": user["u"], "role": user["r"], "roles": ROLES,
            "can": {"simulate": user["r"] != "viewer",
                    "audit": user["r"] in ("engineer", "admin"),
                    "decide": user["r"] == "admin"}}


@router.get("/auth/check", status_code=204)
async def check(_: dict = Depends(require("viewer"))) -> Response:
    """For the web server (nginx auth_request): 204 if the session is valid, 401 otherwise."""
    return Response(status_code=204)


# ----------------------------------------------------------------------------- users
@router.get("/users")
async def users(request: Request, _: dict = Depends(require("admin"))) -> list[dict]:
    return await _store(request).users()


@router.post("/users")
async def create_user(request: Request, body: NewUser,
                      actor: dict = Depends(require("admin"))) -> dict:
    st = _store(request)
    u = await st.create_user(body.username, body.password, body.role, body.display_name)
    await st.audit(actor["u"], "user.create", body.username, {"role": body.role},
                   role=actor["r"], client=client_of(request))
    return u


@router.patch("/users/{username}")
async def change_user(request: Request, body: UserChange,
                      username: str = Path(pattern=r"^[A-Za-z0-9_.@-]{2,64}$"),
                      actor: dict = Depends(require("admin"))) -> dict:
    st = _store(request)
    if username == actor["u"] and (body.active is False or (body.role and body.role != "admin")):
        raise HTTPException(409, "You cannot lock yourself out")
    u = await st.update_user(username, body.role, body.active)
    await st.audit(actor["u"], "user.change", username, body.model_dump(exclude_none=True),
                   role=actor["r"], client=client_of(request))
    return u


# ----------------------------------------------------------------------------- audit
@router.get("/audit")
async def audit(request: Request, limit: int = Query(200, ge=1, le=2000),
                actor: str | None = Query(None, pattern=r"^[A-Za-z0-9_.@-]{2,64}$"),
                _: dict = Depends(require("engineer"))) -> list[dict]:
    return await _store(request).audit_entries(limit, actor)


# ------------------------------------------------------------------------- approvals
@router.get("/approvals")
async def approvals(request: Request,
                    status: Literal["pending", "approved", "rejected", "withdrawn"] | None = None,
                    _: dict = Depends(require("viewer"))) -> list[dict]:
    return await _store(request).requests(status)


@router.post("/approvals")
async def request_approval(request: Request, body: ActionRequest,
                           actor: dict = Depends(require("operator"))) -> dict:
    """Asks for a human decision on an operational action, e.g. applying a recommended
    configuration. SimuCore never carries the action out, approved or not."""
    st = _store(request)
    r = await st.create_request(actor["u"], body.kind, body.title, body.source_ref, body.details)
    await st.audit(actor["u"], "approval.request", r["id"], {"title": body.title,
                                                              "source_ref": body.source_ref},
                   role=actor["r"], client=client_of(request))
    return r


@router.post("/approvals/{request_id}/decision")
async def decide(request: Request, body: Decision,
                 request_id: str = Path(pattern=r"^[0-9a-f-]{36}$"),
                 actor: dict = Depends(require("operator"))) -> dict:
    st = _store(request)
    if body.status in ("approved", "rejected") and actor["r"] != "admin":
        raise HTTPException(403, "Only an administrator decides on requests")
    r = await st.decide(request_id, actor["u"], body.status, body.note)
    await st.audit(actor["u"], f"approval.{body.status}", request_id, {"note": body.note},
                   role=actor["r"], client=client_of(request))
    r["note"] = ("Recorded. SimuCore does not carry out operational actions: an approved change is "
                 "made by people, through the bank's own change process.")
    return r
