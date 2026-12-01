"""Calibration of the virtual state against the measurements it was taken from, and a full run.

``from_twin`` estimates each service's own processing time as its mean latency minus the time spent
in its calls. That ignores waiting, retries and the order of calls, so ``calibrate`` simulates the
measured situation and corrects each service until the simulated mean latency and p95 match the
measured ones. Callers include their callees' latency, so a few rounds are needed.
"""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime

from app.whatif.compare import annotate, compare
from app.whatif.engine import simulate
from app.whatif.scenarios import Scenario
from app.whatif.state import VirtualState

ROUNDS = 5


def _err(sim: float | None, meas: float | None) -> float | None:
    if sim is None or not meas:
        return None
    return abs(sim - meas) / meas


def calibrate(
    state: VirtualState, rounds: int = ROUNDS, duration_s: float = 90, seed: int = 11
) -> VirtualState:
    st = state.copy()
    targets = {
        sid: s.measured
        for sid, s in st.services.items()
        if (s.measured.get("rps") or 0) >= 0.2 and s.measured.get("latency_mean_ms")
    }
    if not targets:
        st.calibration = {"rounds": 0, "note": "nothing measured to calibrate against"}
        return st
    sc = Scenario(name="calibration", duration_s=duration_s, warmup_s=10, seed=seed)
    history = []
    for _ in range(rounds):
        r = simulate(st, sc)["summary"]["services"]
        for sid, m in targets.items():
            s, got = st.services[sid], r[sid]
            if got["latency_mean_ms"] is None:
                continue
            # the mean: additive, because the calls' time does not depend on the own time
            s.own_ms = round(
                max(0.2, s.own_ms + (m["latency_mean_ms"] - got["latency_mean_ms"])), 3
            )
            # the spread: a longer tail for a larger p95 / mean ratio
            if m.get("latency_ms") and got["latency_ms"]:
                want = m["latency_ms"] / m["latency_mean_ms"]
                have = got["latency_ms"] / got["latency_mean_ms"]
                s.own_sigma = round(min(1.6, max(0.05, s.own_sigma * math.sqrt(want / have))), 4)
        history.append(_errors(r, targets))
    final = simulate(st, sc)["summary"]["services"]
    err = _errors(final, targets)
    st.calibration = {
        "rounds": rounds,
        "duration_s": duration_s,
        "error": err,
        "history": history,
        "per_service": {
            sid: {
                "measured_mean_ms": targets[sid]["latency_mean_ms"],
                "simulated_mean_ms": final[sid]["latency_mean_ms"],
                "measured_p95_ms": targets[sid].get("latency_ms"),
                "simulated_p95_ms": final[sid]["latency_ms"],
                "measured_rps": targets[sid].get("rps"),
                "simulated_rps": final[sid]["rps"],
                "own_ms": st.services[sid].own_ms,
                "own_sigma": st.services[sid].own_sigma,
            }
            for sid in targets
        },
    }
    return st


def _errors(r: dict, targets: dict) -> dict:
    mean = [
        e
        for sid, m in targets.items()
        if (e := _err(r[sid]["latency_mean_ms"], m["latency_mean_ms"])) is not None
    ]
    p95 = [
        e
        for sid, m in targets.items()
        if (e := _err(r[sid]["latency_ms"], m.get("latency_ms"))) is not None
    ]
    rps = [e for sid, m in targets.items() if (e := _err(r[sid]["rps"], m.get("rps"))) is not None]
    avg = lambda xs: round(100 * sum(xs) / len(xs), 1) if xs else None  # noqa: E731
    return {"mean_pct": avg(mean), "p95_pct": avg(p95), "rps_pct": avg(rps)}


def run(state: VirtualState, scenario: Scenario) -> dict:
    """The baseline and the alternative on the same virtual state, and their comparison."""
    base_sc = scenario.model_copy(update={"changes": scenario.baseline_changes,
                                          "baseline_changes": []})
    baseline = annotate(simulate(state, base_sc), None)
    alternative = annotate(simulate(state, scenario), baseline)
    return {
        "id": str(uuid.uuid4()),
        "created_at": datetime.now(UTC).isoformat(),
        "scenario": scenario.model_dump(),
        "state": state.view(),
        "baseline": baseline,
        "alternative": alternative,
        "comparison": compare(state, baseline, alternative),
    }
