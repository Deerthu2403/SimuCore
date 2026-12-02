"""What-if simulation API. Simulations run on a virtual copy; nothing here reaches the bank."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response

from app.digital_twin.history import HistoryUnavailable
from app.security.auth import require
from app.whatif import compare, scenarios
from app.whatif.engine import TooLarge
from app.whatif.scenarios import Scenario
from app.whatif.service import Busy, WhatIfService
from app.whatif.state import from_twin

router = APIRouter(prefix="/api/v2/whatif", tags=["what-if simulation"],
                   dependencies=[Depends(require("viewer"))])
OPERATOR = [Depends(require("operator"))]
RunId = Path(pattern=r"^[0-9a-f-]{36}$")


def _twin(request: Request):
    twin = getattr(request.app.state, "digital_twin", None)
    if twin is None:
        raise HTTPException(503, "The digital twin is disabled")
    return twin


def _service(request: Request) -> WhatIfService:
    svc = getattr(request.app.state, "whatif", None)
    if svc is None:
        svc = request.app.state.whatif = WhatIfService()
    return svc


def _history(request: Request):
    sync = getattr(request.app.state, "twin_sync", None)
    return sync.history if sync else None


@router.get("/scenarios")
async def catalogue() -> dict:
    """The ten kinds of change and how a simulated status is decided."""
    return {
        "changes": scenarios.CATALOGUE,
        "statuses": compare.RULES,
        "limits": {"duration_s": [10, 900], "load_factor": [0, 20], "changes": 20},
    }


@router.get("/state")
async def virtual_state(request: Request) -> dict:
    """The virtual state simulations run on: calibrated if a calibration is recent, otherwise the
    twin's measurements of this moment, uncalibrated."""
    twin, svc = _twin(request), _service(request)
    if svc.fresh(twin):
        return {"calibrated": True, "calibrated_at": svc.state_at, **svc.state.view()}
    return {"calibrated": False, "calibrated_at": None, **from_twin(twin).view()}


@router.post("/calibrate", dependencies=OPERATOR)
async def calibrate(request: Request, seconds: float = Query(20, ge=2, le=120)) -> dict:
    """Averages the twin's measurements for ``seconds`` and fits the model to them. Reads only."""
    twin, svc = _twin(request), _service(request)
    try:
        st = await svc.calibrate(twin, seconds)
    except Busy as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"calibrated": True, "calibrated_at": svc.state_at, **st.view()}


@router.post("/run", dependencies=OPERATOR)
async def simulate(request: Request, scenario: Scenario) -> dict:
    """Simulates the baseline and the scenario on the virtual state and compares them. The result
    is stored; the bank and the twin are not changed."""
    twin, svc = _twin(request), _service(request)
    try:
        return await svc.simulate(twin, scenario, _history(request))
    except Busy as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(422, str(exc).strip("'")) from exc
    except TooLarge as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/runs")
async def runs(request: Request, limit: int = Query(50, ge=1, le=500)) -> list[dict]:
    """Recent simulations, most recent first: from the database if there is one."""
    svc, history = _service(request), _history(request)
    if history is not None:
        try:
            return await history.whatif_runs(limit)
        except HistoryUnavailable:
            pass
    return svc.listing()[:limit]


async def _find(request: Request, run_id: str) -> dict:
    svc, history = _service(request), _history(request)
    if run_id in svc.runs:
        return svc.runs[run_id]
    if history is not None:
        try:
            found = await history.whatif_run(run_id)
        except HistoryUnavailable as exc:
            raise HTTPException(503, f"History is unavailable: {exc}") from exc
        if found:
            return found
    raise HTTPException(404, f"Unknown simulation {run_id}")


@router.get("/runs/{run_id}")
async def one_run(request: Request, run_id: str = RunId) -> dict:
    return await _find(request, run_id)


@router.get("/runs/{run_id}/report")
async def report(
    request: Request, run_id: str = RunId, format: Literal["markdown", "json"] = "markdown"
) -> Response:
    r = await _find(request, run_id)
    if format == "json":
        return Response(compare.json_report(r), media_type="application/json")
    return Response(compare.markdown(r), media_type="text/markdown; charset=utf-8")
