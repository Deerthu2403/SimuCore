"""Optimisation jobs: one at a time, in a worker thread, with progress. Recommendations only."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import OrderedDict
from datetime import UTC, datetime

from app.optimize.problem import Settings
from app.optimize.recommend import optimise

log = logging.getLogger(__name__)
KEEP = 20


class Busy(RuntimeError):
    pass


class Optimizer:
    def __init__(self) -> None:
        self.jobs: OrderedDict[str, dict] = OrderedDict()
        self.results: OrderedDict[str, dict] = OrderedDict()
        self.running: str | None = None

    async def start(
        self, whatif, twin, history, settings: Settings, pop_size: int, generations: int, seed: int
    ) -> dict:
        if self.running:
            raise Busy("an optimisation is already running")
        job = {
            "id": str(uuid.uuid4()),
            "status": "calibrating",
            "generation": 0,
            "generations": generations,
            "evaluations": 0,
            "pop_size": pop_size,
            "started_at": datetime.now(UTC).isoformat(),
            "result_id": None,
            "error": None,
        }
        self.jobs[job["id"]] = job
        while len(self.jobs) > KEEP:
            self.jobs.popitem(last=False)
        self.running = job["id"]
        asyncio.create_task(
            self._run(job, whatif, twin, history, settings, pop_size, generations, seed)
        )
        return job

    async def _run(self, job, whatif, twin, history, settings, pop_size, generations, seed):
        try:
            if not whatif.fresh(twin):
                await whatif.calibrate(twin, seconds=6)
            state = whatif.state
            job["status"] = "running"

            def progress(g: int, of: int, evaluations: int) -> None:
                job["generation"], job["evaluations"] = g, evaluations

            result = await asyncio.to_thread(
                optimise, state, settings, pop_size, generations, seed, progress
            )
            result["state_source"] = state.source
            result["calibration"] = state.calibration.get("error")
            self.results[result["id"]] = result
            while len(self.results) > KEEP:
                self.results.popitem(last=False)
            if history is not None:
                history.store_optimization(result, state.view(), twin)
            job.update(status="done", result_id=result["id"])
        except Exception as exc:
            log.exception("optimisation failed")
            job.update(status="failed", error=f"{type(exc).__name__}: {exc}"[:300])
        finally:
            self.running = None
