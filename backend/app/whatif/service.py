"""The what-if service of the backend: keeps the calibrated virtual state and the recent runs.

It reads the digital twin and never writes to it. Simulations run in a worker thread, one at a time,
so they cannot slow down the twin's synchronisation.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from datetime import UTC, datetime

from app.calibration.selfcal import SelfCalibrator, eligible
from app.whatif.calibrate import calibrate, run
from app.whatif.scenarios import Scenario
from app.whatif.state import VirtualState, average, from_map, from_twin, snapshot

log = logging.getLogger(__name__)
KEEP = 50
STATE_MAX_AGE_S = 600


class Busy(RuntimeError):
    pass


class WhatIfService:
    def __init__(self) -> None:
        self.state: VirtualState | None = None
        self.state_at: datetime | None = None
        self.structure: str | None = None  # blueprint checksum the state was taken from
        self.runs: OrderedDict[str, dict] = OrderedDict()
        self._lock = asyncio.Lock()
        self.selfcal = SelfCalibrator()
        self.cal_events: list[dict] = []  # most recent last
        self.optimizations: OrderedDict[str, dict] = OrderedDict()
        self.jobs: dict[str, dict] = {}

    def fresh(self, twin) -> bool:
        return (
            self.state is not None
            and self.structure == twin.blueprint.checksum
            and self.state_at is not None
            and (datetime.now(UTC) - self.state_at).total_seconds() < STATE_MAX_AGE_S
        )

    async def calibrate(self, twin, seconds: float = 20, every: float = 2) -> VirtualState:
        """Averages the twin's measurements over ``seconds``, then calibrates on them."""
        async with self._lock:
            comps, links = [], []
            n = max(1, round(seconds / every))
            for i in range(n):
                c, k = snapshot(twin)
                comps.append(c)
                links.append(k)
                if i < n - 1:
                    await asyncio.sleep(every)
            if twin.synchronised and any(m for m in comps[-1].values()):
                raw = from_twin(twin, metrics=average(comps), link_metrics=average(links))
                raw.notes.append(f"measurements averaged over {seconds:g} s ({n} readings)")
            else:
                raw = from_map(twin.dependency_map)
                raw.notes.append("the twin is not synchronised: no measurements to start from")
            state = await asyncio.to_thread(calibrate, raw)
            self.state, self.state_at = state, datetime.now(UTC)
            self.structure = twin.blueprint.checksum
            self.selfcal = SelfCalibrator()  # RLS starts again from the new calibration
            return state

    async def measure(self, twin, seconds: float = 20, every: float = 2) -> tuple[dict, dict]:
        """The twin's measurements averaged over a window, with each service's status."""
        comps, links = [], []
        n = max(1, round(seconds / every))
        for i in range(n):
            c, k = snapshot(twin)
            comps.append(c)
            links.append(k)
            if i < n - 1:
                await asyncio.sleep(every)
        comp = average(comps)
        for cid, s in twin.components.items():
            if cid in comp:
                comp[cid]["status"] = s.status.value
        return comp, average(links)

    async def self_calibrate(self, twin, history=None, seconds: float = 20) -> dict:
        """One RLS cycle: predicted against measured, eligible parameters updated."""
        if not self.fresh(twin):
            await self.calibrate(twin, seconds=6)
        comp, links = await self.measure(twin, seconds)
        async with self._lock:
            assert self.state is not None
            state, event = await asyncio.to_thread(self.selfcal.cycle, self.state, comp, links)
        if event.get("accepted"):
            self.state, self.state_at = state, datetime.now(UTC)
        self.cal_events = (self.cal_events + [event])[-200:]
        if history is not None and "error_before" in event:
            history.store_calibration(event, twin)
        return event

    async def self_calibration_loop(self, twin, history, interval_s: float) -> None:
        """In the background: a cycle every ``interval_s`` while the bank is live and well."""
        while True:
            await asyncio.sleep(interval_s)
            try:
                services = [c for c, s in twin.components.items() if s.status.value != "unknown"
                            and c in (self.state.services if self.state else {})]
                if not twin.synchronised or not services or self._lock.locked():
                    continue
                if not any(eligible({**twin.components[c].metrics, "status": "healthy"})
                           for c in services):
                    continue
                await self.self_calibrate(twin, history)
            except Busy:
                continue
            except Exception:
                log.exception("self-calibration cycle failed")

    async def simulate(self, twin, scenario: Scenario, history=None) -> dict:
        if not self.fresh(twin):
            await self.calibrate(twin, seconds=4, every=2)
        async with self._lock:
            assert self.state is not None
            result = await asyncio.to_thread(run, self.state, scenario)
        self.runs[result["id"]] = result
        while len(self.runs) > KEEP:
            self.runs.popitem(last=False)
        if history is not None:
            history.store_whatif(result, twin)
        return result

    def listing(self) -> list[dict]:
        out = []
        for r in reversed(self.runs.values()):
            e = r["comparison"]["entry"]
            out.append(
                {
                    "id": r["id"],
                    "created_at": r["created_at"],
                    "name": r["scenario"]["name"],
                    "changes": r["scenario"]["changes"],
                    "verdict": r["comparison"]["verdict"],
                    "success_baseline": e["success_rate"]["baseline"],
                    "success_alternative": e["success_rate"]["alternative"],
                    "p95_baseline_ms": e["latency_ms"]["baseline"],
                    "p95_alternative_ms": e["latency_ms"]["alternative"],
                    "source": r["state"]["source"],
                }
            )
        return out
