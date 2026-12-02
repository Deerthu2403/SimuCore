"""Configuration optimisation (NSGA-II) and self-calibration (RLS) API.

Recommendations only: nothing here changes the bank or the twin. The POST endpoints start
calculations and store their results in SimuCore's own database.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, Field

from app.digital_twin.history import HistoryUnavailable
from app.optimize import report
from app.optimize.problem import PRICES, Settings
from app.optimize.service import Busy, Optimizer
from app.security.auth import require
from app.whatif.service import Busy as WhatIfBusy
from app.whatif.service import WhatIfService

router = APIRouter(prefix="/api/v2", tags=["optimisation and self-calibration"],
                   dependencies=[Depends(require("viewer"))])
OPERATOR = [Depends(require("operator"))]
def RunId():  # noqa: N802 - a new Path per parameter: FastAPI binds one to its first name
    return Path(pattern=r"^[0-9a-f-]{36}$")


class OptimizeRequest(BaseModel):
    model_config = {"extra": "forbid"}

    peak_factor: float = Field(default=3.0, ge=1, le=10)
    max_cost: float = Field(default=2500, ge=50, le=1_000_000)
    min_availability: float = Field(default=0.99, ge=0.5, le=1)
    pop_size: int = Field(default=24, ge=8, le=100)
    generations: int = Field(default=10, ge=1, le=60)
    seed: int = Field(default=7, ge=0, le=2**31)
    duration_s: float = Field(default=40, ge=20, le=120)


def _twin(request: Request):
    twin = getattr(request.app.state, "digital_twin", None)
    if twin is None:
        raise HTTPException(503, "The digital twin is disabled")
    return twin


def _whatif(request: Request) -> WhatIfService:
    svc = getattr(request.app.state, "whatif", None)
    if svc is None:
        svc = request.app.state.whatif = WhatIfService()
    return svc


def _optimizer(request: Request) -> Optimizer:
    o = getattr(request.app.state, "optimizer", None)
    if o is None:
        o = request.app.state.optimizer = Optimizer()
    return o


def _history(request: Request):
    sync = getattr(request.app.state, "twin_sync", None)
    return sync.history if sync else None


# ------------------------------------------------------------------- optimisation
@router.get("/optimize/model")
async def model() -> dict:
    """Decision variables, objectives, constraints and the price list used."""
    from app.optimize.problem import CPU, LABELS, MEMORY, OBJECTIVES, REPLICAS, SERVERS, SLOTS

    return {
        "variables": {
            "replicas": REPLICAS,
            "slots": SLOTS,
            "cpu_share": CPU,
            "memory_mb": MEMORY,
            "servers": SERVERS,
        },
        "objectives": [{"key": k, "label": LABELS[k]} for k in OBJECTIVES],
        "prices_usd_month": PRICES,
        "constraints": [
            "vCPUs and memory placed on a server stay within 80 % of it",
            "cost within the budget",
            "availability at normal and peak load at least the target",
            "the Database Service keeps one replica (one SQLite file)",
        ],
        "defaults": Settings().view(),
    }


@router.post("/optimize", dependencies=OPERATOR)
async def start(request: Request, body: OptimizeRequest) -> dict:
    """Starts an optimisation. Recommendations only: nothing is applied to the bank."""
    s = Settings(
        peak_factor=body.peak_factor,
        max_cost=body.max_cost,
        min_availability=body.min_availability,
        seed=body.seed,
        duration_s=body.duration_s,
    )
    try:
        return await _optimizer(request).start(
            _whatif(request),
            _twin(request),
            _history(request),
            s,
            body.pop_size,
            body.generations,
            body.seed,
        )
    except Busy as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/optimize/jobs/{job_id}")
async def job(request: Request, job_id: str = RunId()) -> dict:
    j = _optimizer(request).jobs.get(job_id)
    if j is None:
        raise HTTPException(404, f"Unknown job {job_id}")
    return j


@router.get("/optimize/runs")
async def runs(request: Request, limit: int = Query(20, ge=1, le=200)) -> list[dict]:
    history = _history(request)
    if history is not None:
        try:
            return await history.optimization_runs(limit)
        except HistoryUnavailable:
            pass
    return [
        {
            "id": r["id"],
            "created_at": r["created_at"],
            "settings": r["settings"],
            "evaluations": r["evaluations"],
            "recommendations": [
                {k: x[k] for k in ("priority", "objectives")} for x in r["recommendations"]
            ],
        }
        for r in reversed(_optimizer(request).results.values())
    ][:limit]


async def _find(request: Request, run_id: str) -> dict:
    o = _optimizer(request)
    if run_id in o.results:
        return o.results[run_id]
    history = _history(request)
    if history is not None:
        try:
            found = await history.optimization_run(run_id)
        except HistoryUnavailable as exc:
            raise HTTPException(503, f"History is unavailable: {exc}") from exc
        if found:
            return found
    raise HTTPException(404, f"Unknown optimisation {run_id}")


@router.get("/optimize/runs/{run_id}")
async def one(request: Request, run_id: str = RunId()) -> dict:
    return await _find(request, run_id)


@router.get("/optimize/runs/{run_id}/report")
async def run_report(
    request: Request, run_id: str = RunId(), format: Literal["markdown", "json"] = "markdown"
) -> Response:
    r = await _find(request, run_id)
    if format == "json":
        return Response(report.json_report(r), media_type="application/json")
    return Response(report.markdown(r), media_type="text/markdown; charset=utf-8")


# --------------------------------------------------------------- self-calibration
@router.get("/whatif/calibration")
async def calibration(request: Request) -> dict:
    """The model's current parameters, the RLS estimators and the recent cycles."""
    w = _whatif(request)
    from app.calibration.selfcal import params

    return {
        "cycles": w.selfcal.cycles,
        "state_calibration": w.state.calibration if w.state else None,
        "params": params(w.state) if w.state else None,
        "estimators": w.selfcal.view()["models"],
        "events": [
            {
                k: e.get(k)
                for k in (
                    "id",
                    "ts",
                    "accepted",
                    "reason",
                    "eligible",
                    "error_before",
                    "error_after",
                    "updates",
                )
            }
            for e in reversed(w.cal_events[-50:])
        ],
    }


@router.post("/whatif/calibration/cycle", dependencies=OPERATOR)
async def cycle(request: Request, seconds: float = Query(20, ge=2, le=120)) -> dict:
    """Runs one self-calibration cycle now: predicted against measured, RLS update. It changes
    only the simulation model, never the bank."""
    try:
        return await _whatif(request).self_calibrate(_twin(request), _history(request), seconds)
    except WhatIfBusy as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/whatif/calibration/history")
async def calibration_history(
    request: Request,
    minutes: int = Query(60 * 24, ge=1, le=60 * 24 * 31),
    limit: int = Query(200, ge=1, le=2000),
) -> list[dict]:
    history = _history(request)
    if history is None:
        raise HTTPException(503, "History is disabled: no database is configured")
    now = datetime.now(UTC)
    try:
        return await history.calibration_history(now - timedelta(minutes=minutes), now, limit)
    except HistoryUnavailable as exc:
        raise HTTPException(503, f"History is unavailable: {exc}") from exc
