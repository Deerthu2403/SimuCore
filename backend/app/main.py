"""SimuCore FastAPI application entrypoint.

Run:  uvicorn app.main:app --reload   (from the backend/ directory)
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import make_asgi_app

from app import __version__
from app.adapters import (
    BankServicesAdapter,
    MonitoringAdapter,
    SimulatedAdapter,
    TelemetryAdapter,
)
from app.api import auth, optimize, v2, whatif
from app.api.v1 import api_router
from app.api.v1.ws import router as ws_router
from app.core.config import Settings, get_settings
from app.core.events import EventBus
from app.core.logging import configure_logging
from app.digital_twin import blueprint
from app.digital_twin.feed import MonitoringFeed
from app.digital_twin.history import TwinHistory
from app.digital_twin.hub import TwinHub
from app.digital_twin.insights import InsightFeed, InsightSync
from app.digital_twin.state import DigitalTwin
from app.digital_twin.sync import TwinSync
from app.security.auth import AuthStore, client_of
from app.simulation.bank_topology import build_reference_topology
from app.simulation.infrastructure import SimulatedBankInfrastructure
from app.twin.state import TwinState
from app.twin.sync import TwinSynchronizer
from app.whatif.service import WhatIfService

access = logging.getLogger("simucore.access")
REQUEST_ID = re.compile(r"[A-Za-z0-9-]{8,64}")


def build_adapter(
    settings: Settings,
) -> tuple[TelemetryAdapter, SimulatedBankInfrastructure | None]:
    if settings.telemetry_adapter == "simulated":
        infra = SimulatedBankInfrastructure(
            build_reference_topology(), seed=settings.random_seed,
            incident_rate=settings.incident_rate, tick_s=settings.telemetry_interval_s)
        return SimulatedAdapter(infra), infra
    if settings.telemetry_adapter == "bank_services":
        return BankServicesAdapter(settings.bank_url_template, settings.bank_map_path), None
    if settings.telemetry_adapter == "monitoring":
        return MonitoringAdapter(settings.monitoring_url, settings.bank_map_path), None
    raise ValueError(f"Adapter {settings.telemetry_adapter!r} is not available")


def build_digital_twin(settings: Settings) -> TwinSync:
    """The twin core gets a file, a one-way message feed and its own database role. Nothing else."""
    twin = DigitalTwin(blueprint.load_map(settings.bank_map_path),
                       stale_after_s=settings.twin_stale_after_s)
    history = TwinHistory(settings.twin_database_url, settings.twin_retention_days) \
        if settings.twin_database_url else None
    return TwinSync(twin, MonitoringFeed(settings.twin_monitoring_ws), TwinHub(), history)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        bus = EventBus()
        state = TwinState()
        adapter, infra = build_adapter(settings)
        sync = TwinSynchronizer(adapter, state, bus, settings.telemetry_interval_s,
                                settings.stale_after_intervals)
        app.state.bus, app.state.twin_state, app.state.sync = bus, state, sync
        app.state.simulated_infra = infra
        twin_sync = build_digital_twin(settings) if settings.twin_enabled else None
        if twin_sync:
            app.state.twin_sync, app.state.twin_hub = twin_sync, twin_sync.hub
            app.state.digital_twin = twin_sync.twin
        insights = InsightSync(twin_sync.twin, InsightFeed(settings.twin_ai_ws), twin_sync.hub) \
            if twin_sync and settings.twin_ai_ws else None
        app.state.insight_sync = insights
        app.state.whatif = WhatIfService()
        app.state.settings = settings
        app.state.auth = AuthStore(settings, twin_sync.history if twin_sync else None)
        await sync.start()
        if twin_sync:
            await twin_sync.start()
        if insights:
            await insights.start()

        async def store_admin() -> None:  # once the database connection is up
            for _ in range(60):
                if app.state.auth.db:
                    await app.state.auth.bootstrap()
                    return
                await asyncio.sleep(1)

        admin = asyncio.create_task(store_admin()) if twin_sync and twin_sync.history else None
        selfcal = None
        if twin_sync and settings.whatif_selfcal_interval_s > 0:
            selfcal = asyncio.create_task(app.state.whatif.self_calibration_loop(
                twin_sync.twin, twin_sync.history, settings.whatif_selfcal_interval_s))
        try:
            yield
        finally:
            if selfcal:
                selfcal.cancel()
            if admin:
                admin.cancel()
            if insights:
                await insights.stop()
            if twin_sync:
                await twin_sync.stop()
            await sync.stop()

    app = FastAPI(title="SimuCore API", version=__version__, lifespan=lifespan,
                  description="Self-calibrating 3D digital twin for banking infrastructure")
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins,
                       allow_methods=["*"], allow_headers=["*"])
    app.include_router(api_router, prefix=settings.api_prefix)
    app.include_router(ws_router)
    app.include_router(v2.router)
    app.include_router(v2.ws_router)
    app.include_router(whatif.router)
    app.include_router(optimize.router)
    app.include_router(auth.router)
    app.state.settings = settings

    @app.middleware("http")
    async def context(request: Request, call_next):
        """Request id, an access line, the audit trail for changes, and no stack traces out."""
        rid = request.headers.get("x-request-id", "")
        if not REQUEST_ID.fullmatch(rid):
            rid = uuid.uuid4().hex[:16]
        request.state.request_id = rid
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            access.exception("unhandled error", extra={"request_id": rid,
                                                       "path": request.url.path})
            response = JSONResponse({"detail": "Internal error", "request_id": rid}, 500)
        response.headers["X-Request-ID"] = rid
        user = getattr(request.state, "user", None)
        path = request.url.path
        if not path.startswith("/metrics") and "/health" not in path:
            access.info("%s %s %s", request.method, path, response.status_code,
                        extra={"request_id": rid, "user": user["u"] if user else None,
                               "method": request.method, "path": path,
                               "status": response.status_code,
                               "ms": round((time.perf_counter() - start) * 1000, 1)})
        auth_store = getattr(request.app.state, "auth", None)
        if (auth_store and request.method not in ("GET", "HEAD", "OPTIONS")
                and path.startswith("/api/") and not path.startswith("/api/v2/auth/")):
            await auth_store.audit(
                user["u"] if user else "anonymous", f"{request.method} {path}", None,
                {"status": response.status_code}, role=user["r"] if user else None,
                outcome="ok" if response.status_code < 400 else str(response.status_code),
                client=client_of(request), request_id=rid)
        return response

    app.mount("/metrics", make_asgi_app())
    return app


app = create_app()
