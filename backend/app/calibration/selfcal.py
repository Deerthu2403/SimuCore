"""Self-calibration of the what-if model: predicted against measured, updated by RLS.

Each cycle takes the bank's measurements of a recent window (averaged through the twin):

1. **predicts** that window with the current virtual state: the same workload (the measured
   external requests), simulated; the prediction errors per service are the errors *before*;
2. **updates** the eligible parameters by recursive least squares, one observation per cycle:

   * ``own_ms``, ``own_ms_per_rps`` - own time = own_ms + own_ms_per_rps x load. Observation:
     the own time that would have made the prediction right, i.e. the one used plus the part of
     the latency error that is the service's own (its error minus its calls' errors);
   * ``idle_cpu_pct``, ``cpu_ms`` - CPU % = idle + load x cpu_ms / 10. Observation: measured CPU;
   * ``calls`` per link - calls/s = calls x requests/s of the caller. Observation: measured
     calls/s.

3. **predicts again** with the updated parameters: the errors *after*. If the update did not
   reduce the latency error (within 2 %), it is undone. The next cycle's errors *before* are then
   the honest test of this update on data it has not seen.

Only services that are healthy, have at least 0.5 requests/s, no errors and no queue take part:
a service in trouble does not describe its normal behaviour. Everything is recorded.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime

from app.calibration.rls import RLS
from app.whatif.engine import simulate
from app.whatif.scenarios import Scenario
from app.whatif.state import VirtualState

FLOOR_MS = 10.0  # relative latency errors are taken against at least 10 ms
TOLERANCE = 1.02
# below this latency error a cycle changes nothing: the rest is measurement noise, not model error
DEAD_BAND = 0.03


def eligible(m: dict) -> bool:
    return (
        (m.get("rps") or 0) >= 0.5
        and (m.get("error_rate") or 0) < 0.01
        and (m.get("queue_length") or 0) < 0.5
        and m.get("latency_mean_ms") is not None
        and m.get("status", "healthy") == "healthy"
    )


def measured_ingress(state: VirtualState, comp: dict, links: dict) -> dict[str, float]:
    out = {}
    for sid in state.services:
        inner = sum(
            (links.get(e.id, {}).get("calls_per_s") or 0.0) for e in state.edges if e.target == sid
        )
        ext = (comp.get(sid, {}).get("rps") or 0.0) - inner
        if ext > 0.05:
            out[sid] = round(ext, 3)
    return out


class SelfCalibrator:
    def __init__(self, duration_s: float = 90, seed: int = 5) -> None:
        self.models: dict[str, RLS] = {}
        self.duration_s, self.seed = duration_s, seed
        self.cycles = 0

    # ------------------------------------------------------------------- models
    def ensure(self, st: VirtualState) -> None:
        for sid, s in st.services.items():
            self.models.setdefault(
                f"{sid}:own",
                RLS(
                    [s.own_ms, s.own_ms_per_rps],
                    bounds=[(0.05, 5000.0), (-5.0, 50.0)],
                    # smallest step allowed per cycle: a slope that starts at 0 must be able to move
                    floor=[max(0.5, s.own_ms * 0.1), 0.1],
                    max_step=0.5,
                    p0=max(10.0, s.own_ms),
                    noise=max(0.25, (s.own_ms * 0.1) ** 2),
                ),
            )
            self.models.setdefault(
                f"{sid}:cpu",
                RLS(
                    [s.idle_cpu_pct, s.cpu_ms / 10],
                    bounds=[(0.0, 80.0), (0.0, 20.0)],
                    floor=[0.3, 0.05],
                    p0=10.0,
                    noise=1.0,
                ),
            )
        for e in st.edges:
            self.models.setdefault(
                f"{e.id}:calls",
                RLS([e.calls], bounds=[(0.0, 50.0)], floor=[0.02], p0=1.0, noise=0.01),
            )

    def apply(self, st: VirtualState) -> VirtualState:
        new = st.copy()
        for sid, s in new.services.items():
            s.own_ms, s.own_ms_per_rps = self.models[f"{sid}:own"].theta
            s.idle_cpu_pct, cpu10 = self.models[f"{sid}:cpu"].theta
            s.cpu_ms = cpu10 * 10
        for e in new.edges:
            e.calls = self.models[f"{e.id}:calls"].theta[0]
        return new

    # --------------------------------------------------------------- prediction
    def predict(self, st: VirtualState) -> dict:
        sc = Scenario(
            name="self-calibration",
            duration_s=self.duration_s,
            warmup_s=10,
            seed=self.seed,
            bucket_s=5,
        )
        return simulate(st, sc)["summary"]

    @staticmethod
    def errors(pred: dict, comp: dict, links: dict, sids: list[str]) -> dict:
        lat, cpu, calls, per = [], [], [], {}
        for sid in sids:
            p, m = pred["services"][sid], comp[sid]
            if p["latency_mean_ms"] is None:
                continue
            e = (p["latency_mean_ms"] - m["latency_mean_ms"]) / max(m["latency_mean_ms"], FLOOR_MS)
            lat.append(abs(e))
            c = None
            if m.get("cpu_pct") is not None:
                c = p["cpu_pct"] - m["cpu_pct"]
                cpu.append(abs(c))
            per[sid] = {
                "latency_rel": round(e, 4),
                "cpu_points": round(c, 3) if c is not None else None,
                "predicted_ms": p["latency_mean_ms"],
                "measured_ms": round(m["latency_mean_ms"], 3),
            }
        for lid, k in pred["links"].items():
            mk = links.get(lid, {})
            if mk.get("calls_per_s") and mk["calls_per_s"] > 0.2:
                calls.append(abs(k["calls_per_s"] - mk["calls_per_s"]) / mk["calls_per_s"])
        mean = lambda xs: round(sum(xs) / len(xs), 4) if xs else None  # noqa: E731
        return {
            "latency_mape": mean(lat),
            "cpu_mae_points": mean(cpu),
            "calls_mape": mean(calls),
            "services": per,
        }

    # -------------------------------------------------------------------- cycle
    def cycle(self, st: VirtualState, comp: dict, links: dict) -> tuple[VirtualState, dict]:
        """One cycle on one window of measurements. Returns the state to use and the record."""
        t0 = time.perf_counter()
        self.ensure(st)
        sids = [sid for sid in st.services if eligible(comp.get(sid, {}))]
        work = st.copy()
        work.ingress = measured_ingress(st, comp, links) or st.ingress
        event = {
            "id": str(uuid.uuid4()),
            "ts": datetime.now(UTC).isoformat(),
            "eligible": sids,
            "ingress": work.ingress,
        }
        if not sids:
            event.update(accepted=False, reason="no service in a normal state to learn from")
            return st, event
        pred = self.predict(work)
        before = self.errors(pred, comp, links, sids)
        if (before["latency_mape"] or 0) < DEAD_BAND:
            event.update(accepted=False, error_before=before, error_after=before,
                         params_before=params(work), params_after=params(work), updates={},
                         reason=f"already within {DEAD_BAND:.0%}: nothing to correct")
            self.cycles += 1
            return work, event
        saved = {
            k: RLS.from_view(
                m.view(),
                gate=m.gate,
                persist=m.persist,
                max_step=m.max_step,
                floor=m.floor,
                trace_max=m.trace_max,
            )
            for k, m in self.models.items()
        }
        params_before = params(work)
        updates = {}
        for sid in sids:
            s, m = work.services[sid], comp[sid]
            rps = m["rps"]
            used = s.own_ms + s.own_ms_per_rps * rps
            u = self.models[f"{sid}:own"].update(
                [1.0, rps], used + own_error(work, sid, comp, pred)
            )
            updates[f"{sid}:own"] = {
                "accepted": u.accepted,
                "reason": u.reason,
                "error": round(u.error, 4),
            }
            if m.get("cpu_pct") is not None:
                u = self.models[f"{sid}:cpu"].update([1.0, rps], m["cpu_pct"])
                updates[f"{sid}:cpu"] = {
                    "accepted": u.accepted,
                    "reason": u.reason,
                    "error": round(u.error, 4),
                }
        for e in work.edges:
            src = comp.get(e.source, {})
            k = links.get(e.id, {})
            if e.source in sids and k.get("calls_per_s") is not None:
                u = self.models[f"{e.id}:calls"].update([src["rps"]], k["calls_per_s"])
                updates[f"{e.id}:calls"] = {
                    "accepted": u.accepted,
                    "reason": u.reason,
                    "error": round(u.error, 4),
                }
        candidate = self.apply(work)
        after = self.errors(self.predict(candidate), comp, links, sids)
        better = (after["latency_mape"] or 0) <= (before["latency_mape"] or 0) * TOLERANCE + 1e-3
        if better:
            result, reason = candidate, "accepted: the error went down"
        else:
            self.models = saved
            result = work
            reason = "undone: the update did not reduce the latency error"
        self.cycles += 1
        event.update(
            accepted=better,
            reason=reason,
            error_before=before,
            error_after=after,
            params_before=params_before,
            params_after=params(result),
            updates=updates,
            wall_s=round(time.perf_counter() - t0, 2),
        )
        result.calibration = {
            **st.calibration,
            "rls_cycles": self.cycles,
            "last_rls": {
                "ts": event["ts"],
                "accepted": better,
                "latency_mape_before": before["latency_mape"],
                "latency_mape_after": after["latency_mape"],
            },
        }
        return result, event

    def view(self) -> dict:
        return {"cycles": self.cycles, "models": {k: m.view() for k, m in self.models.items()}}


def own_error(st: VirtualState, sid: str, comp: dict, pred: dict) -> float:
    """The part of a service's latency error that is its own: its error minus what its calls
    already explain, i.e. the latency error of each service it waits for, times the calls it makes.

    Both errors are taken where they are measured, at the service itself. (The callers' link
    latency would include the HTTP client's own overhead, which the model counts as the caller's
    own time: subtracting it made the real bank's updates worse.)"""
    m, p = comp[sid], pred["services"][sid]
    e = m["latency_mean_ms"] - p["latency_mean_ms"]
    for edge in st.out(sid):
        if edge.asynchronous:
            continue
        mt = (comp.get(edge.target) or {}).get("latency_mean_ms")
        pt = pred["services"].get(edge.target, {}).get("latency_mean_ms")
        if mt is not None and pt is not None:
            e -= edge.calls * (mt - pt)
    return e


def params(st: VirtualState) -> dict:
    return {
        "services": {
            sid: {
                "own_ms": round(s.own_ms, 3),
                "own_ms_per_rps": round(s.own_ms_per_rps, 4),
                "cpu_ms": round(s.cpu_ms, 3),
                "idle_cpu_pct": round(s.idle_cpu_pct, 3),
            }
            for sid, s in st.services.items()
        },
        "calls": {e.id: round(e.calls, 4) for e in st.edges},
    }
