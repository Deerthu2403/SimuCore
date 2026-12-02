"""Recursive least squares and the self-calibration of the what-if model."""

import json
import math
import random
from datetime import timedelta
from pathlib import Path

import pytest

from app.calibration.rls import RLS
from app.calibration.selfcal import SelfCalibrator, eligible
from app.whatif.engine import simulate
from app.whatif.scenarios import Scenario
from app.whatif.state import from_map
from tests.test_digital_twin import api  # noqa: F401

BANK = json.loads((Path(__file__).resolve().parents[2] / "banking-sim/dependency_map.json")
                  .read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------------- RLS
def fit(r, n=300, seed=1, a=8.0, b=0.3, noise=1.0, lo=5, hi=40):
    rng = random.Random(seed)
    for _ in range(n):
        x = rng.uniform(lo, hi)
        r.update([1.0, x], a + b * x + rng.gauss(0, noise))
    return r


def test_rls_finds_the_parameters():
    r = fit(RLS([5.0, 0.0], [(0, 100), (-2, 5)], floor=[0.5, 0.05]))
    assert r.theta[0] == pytest.approx(8.0, abs=0.6) and r.theta[1] == pytest.approx(0.3, abs=0.03)


def test_rls_follows_a_change_through_forgetting():
    r = fit(RLS([5.0, 0.0], [(0, 100), (-2, 5)], floor=[0.5, 0.05], lam=0.95))
    fit(r, n=300, seed=2, a=14.0)  # the system changed
    assert r.theta[0] == pytest.approx(14.0, abs=1.0)


def test_rls_ignores_an_outlier_but_not_a_lasting_change():
    r = fit(RLS([5.0, 0.0], [(0, 1000), (-2, 5)], floor=[0.5, 0.05]))
    before = r.theta[:]
    u = r.update([1.0, 20.0], 500.0)
    assert not u.accepted and "outlier" in u.reason and r.theta == before
    for _ in range(3):
        r.update([1.0, 20.0], 500.0)
    assert r.theta != before  # four in a row: the world has changed


def test_rls_steps_are_limited_and_bounded():
    r = RLS([10.0], [(0, 12)], max_step=0.1, floor=[0.1])
    u = r.update([1.0], 1000.0)
    assert u.accepted and r.theta[0] == pytest.approx(11.0) and "limited" in u.reason
    for _ in range(20):
        r.update([1.0], 1000.0)
    assert r.theta[0] == 12  # held at its bound


def test_rls_covariance_does_not_wind_up():
    r = RLS([1.0, 1.0], [(-10, 10), (-10, 10)], lam=0.9, trace_max=50)
    for _ in range(500):
        r.update([1.0, 0.0], 1.0)  # nothing new about the second parameter
    assert r.P[0][0] + r.P[1][1] <= 50 + 1e-9
    assert all(math.isfinite(v) for row in r.P for v in row)


def test_rls_refuses_nonsense_and_survives_a_round_trip():
    r = RLS([1.0], [(0, 5)])
    assert not r.update([float("nan")], 1).accepted
    fit_r = fit(RLS([5.0, 0.0], [(0, 100), (-2, 5)]), n=50)
    back = RLS.from_view(fit_r.view())
    assert back.theta == fit_r.theta and back.P == fit_r.P


# ----------------------------------------------------------------- self-calibration
def measure(st, factor, seed):
    w = st.copy()
    w.ingress = {k: v * factor for k, v in st.ingress.items()}
    r = simulate(w, Scenario(duration_s=120, warmup_s=10, seed=seed, bucket_s=5))["summary"]
    comp = {sid: {"rps": s["rps"], "latency_mean_ms": s["latency_mean_ms"],
                  "cpu_pct": s["cpu_pct"], "error_rate": s["error_rate"],
                  "queue_length": s["queue_mean"]} for sid, s in r["services"].items()}
    return comp, r["links"]


@pytest.fixture(scope="module")
def experiment():
    """A bank whose services slow down with load; the model starts without knowing it."""
    base = from_map(BANK, rps=10)
    truth = base.copy()
    for s in truth.services.values():
        s.own_ms_per_rps, s.idle_cpu_pct = 0.4, 1.5
    model = base.copy()
    for s in model.services.values():
        s.own_ms *= 1.5
    cal = SelfCalibrator(duration_s=120)
    held = measure(truth, 2.2, 999)  # a load never used for learning

    def held_error(st):
        w = st.copy()
        w.ingress = {k: v * 2.2 for k, v in base.ingress.items()}
        sids = [s for s in st.services if held[0][s]["rps"] >= 0.5]
        return cal.errors(cal.predict(w), held[0], held[1], sids)["latency_mape"]

    start = held_error(model)
    events = []
    for i, f in enumerate([1, 2, 3, 1.5, 2.5, 1, 3, 2, 1.5, 2.5, 1, 3]):
        model, ev = cal.cycle(model, *measure(truth, f, 100 + i))
        events.append(ev)
    return {"start": start, "end": held_error(model), "events": events, "model": model,
            "truth": truth}


def test_calibration_lowers_the_error_on_unseen_load(experiment):
    assert experiment["end"] < experiment["start"] * 0.5


def test_each_accepted_cycle_lowered_its_error_and_rejected_ones_changed_nothing(experiment):
    for ev in experiment["events"]:
        b, a = ev["error_before"]["latency_mape"], ev["error_after"]["latency_mape"]
        if ev["accepted"]:
            assert a <= b * 1.02 + 1e-3
        else:
            assert ev["params_after"] == ev["params_before"]
    assert sum(ev["accepted"] for ev in experiment["events"]) >= 6


def test_it_learns_that_services_slow_down_with_load(experiment):
    slopes = [s.own_ms_per_rps for sid, s in experiment["model"].services.items()
              if sid in ("bank-database", "bank-account", "bank-authentication")]
    assert all(s > 0.1 for s in slopes)  # the truth is 0.4; started at 0
    first = experiment["events"][0]["error_before"]["cpu_mae_points"]
    last = experiment["events"][-1]["error_before"]["cpu_mae_points"]
    assert last < first  # the idle CPU is learned too


def test_a_service_in_trouble_teaches_nothing():
    assert not eligible({"rps": 5, "latency_mean_ms": 10, "error_rate": 0.2})
    assert not eligible({"rps": 5, "latency_mean_ms": 10, "queue_length": 3})
    assert not eligible({"rps": 0.1, "latency_mean_ms": 10})
    assert not eligible({"rps": 5, "latency_mean_ms": 10, "status": "warning"})
    assert eligible({"rps": 5, "latency_mean_ms": 10, "error_rate": 0, "status": "healthy"})
    st = from_map(BANK, rps=10)
    comp = {sid: {"rps": 5, "latency_mean_ms": 10, "error_rate": 0.5} for sid in st.services}
    out, ev = SelfCalibrator().cycle(st, comp, {})
    assert out is st and not ev["accepted"] and "no service" in ev["reason"]


# ---------------------------------------------------------------------------- API
def test_api_self_calibration(api):  # noqa: F811
    for n in api.world.services:
        api.world.m(n)["latency_mean_ms"] = 8.0
    api.feed(4)
    # the endpoint first calibrates for a few seconds without new observations: the twin must not
    # count that as lost contact
    api.sync.twin.stale_after = timedelta(minutes=5)
    ev = api.post("/api/v2/whatif/calibration/cycle?seconds=2").json()
    assert "error_before" in ev and ev["eligible"], ev
    info = api.get("/api/v2/whatif/calibration").json()
    assert info["cycles"] == 1 and info["events"][0]["id"] == ev["id"]
    assert "bank-database:own" in info["estimators"]
    assert api.get("/api/v2/whatif/calibration/history").status_code == 503  # no database here
