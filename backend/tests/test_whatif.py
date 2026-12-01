"""What-if simulation: queueing theory, the ten changes, isolation, calibration, API."""

import copy
import json
import math
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.digital_twin.state import DigitalTwin
from app.whatif.calibrate import calibrate, run
from app.whatif.compare import markdown, status
from app.whatif.engine import TooLarge, simulate
from app.whatif.scenarios import Scenario
from app.whatif.state import HostSpec, ServiceSpec, VirtualState, from_map, from_twin
from tests.test_digital_twin import MAP, World, api  # noqa: F401
from tests.test_digital_twin import run as feed_twin

BANK = json.loads((Path(__file__).resolve().parents[2] / "banking-sim/dependency_map.json")
                  .read_text(encoding="utf-8"))


# ------------------------------------------------------------------ queueing theory
def single(slots=1, own_ms=10.0, dist="exponential", rate=50.0, cap=10**6, timeout=1e6, cpu=0.0,
           cores=8):
    """One service, no dependencies: a textbook queue."""
    s = ServiceSpec("q", "q", "Queue", slots, 1, ["h"], own_ms=own_ms, own_dist=dist, cpu_ms=cpu,
                    queue_cap=cap, queue_timeout_s=timeout, mem_mb=10, mem_limit_mb=1000)
    return VirtualState({"q": s}, [], {"h": HostSpec("h", "H", cores)}, {"q": rate})


def mean_ms(state, duration=900, seed=1):
    r = simulate(state, Scenario(duration_s=duration, warmup_s=50, seed=seed))
    return r["summary"]["services"]["q"]


def erlang_c(c: int, a: float) -> float:
    top = a ** c / math.factorial(c) * c / (c - a)
    return top / (sum(a ** k / math.factorial(k) for k in range(c)) + top)


def erlang_b(c: int, a: float) -> float:
    return (a ** c / math.factorial(c)) / sum(a ** k / math.factorial(k) for k in range(c + 1))


def close(got, want, rel):
    assert abs(got - want) <= rel * want, f"{got} is not within {rel:.0%} of {want}"


def test_mm1_mean_response_time():
    # mu = 100/s, lambda = 50/s: W = 1 / (mu - lambda) = 20 ms
    q = mean_ms(single(rate=50))
    close(q["latency_mean_ms"], 20.0, 0.08)
    close(q["rps"], 50.0, 0.03)
    close(q["utilization"], 0.5, 0.05)  # rho


def test_mmc_erlang_c():
    # c = 4, mu = 10/s, lambda = 30/s: W = C(c, a) / (c mu - lambda) + 1 / mu
    q = mean_ms(single(slots=4, own_ms=100, rate=30))
    want = 1000 * (erlang_c(4, 3.0) / (40 - 30) + 0.1)
    close(q["latency_mean_ms"], want, 0.08)
    close(q["utilization"], 0.75, 0.05)


def test_md1_pollaczek_khinchine():
    # deterministic service 10 ms, rho = 0.7: W = 1/mu + rho / (2 mu (1 - rho))
    q = mean_ms(single(own_ms=10, dist="fixed", rate=70))
    want = 1000 * (0.01 + 0.7 / (2 * 100 * 0.3))
    close(q["latency_mean_ms"], want, 0.06)


def test_erlang_b_loss_without_a_queue():
    # no waiting at all: requests that find every slot busy are refused
    q = mean_ms(single(slots=3, own_ms=100, rate=20, timeout=0))
    close(q["error_rate"], erlang_b(3, 2.0), 0.1)


def test_cpu_is_shared_like_processor_sharing():
    # all work on the one interpreter, many slots: M/M/1-PS, the same mean as M/M/1
    q = mean_ms(single(slots=1000, own_ms=10, cpu=10_000, rate=60))
    close(q["latency_mean_ms"], 1000 / (100 - 60), 0.1)
    close(q["cpu_pct"], 60.0, 0.05)


def test_the_bank_queue_rejects_like_the_services():
    # slots 2, waiting limited to 2 and 1 s: an overloaded service turns requests away
    q = mean_ms(single(slots=2, own_ms=100, rate=40, cap=None, timeout=1.0), duration=200)
    assert q["error_rate"] > 0.4
    assert set(q["rejected"]) <= {"queue_full", "no_slot"} and q["queue_max"] <= 2


# ------------------------------------------------------------------- the bank model
@pytest.fixture(scope="module")
def bank():
    return from_map(BANK, rps=12)


def sim(state, *changes, duration=80, seed=5):
    return simulate(state, Scenario(changes=list(changes), duration_s=duration, warmup_s=10,
                                    seed=seed))


def svc(r, sid):
    return r["summary"]["services"][sid]


@pytest.fixture(scope="module")
def base(bank):
    return sim(bank)


def test_baseline_is_healthy_and_conserves_requests(bank, base):
    e = base["summary"]["entry"]
    assert e["success_rate"] == 1.0
    close(e["requests_per_s"], 12, 0.1)
    # a service receives its external requests plus every call made to it
    for sid in bank.services:
        if svc(base, sid)["rps"] < 1:
            continue
        calls = sum(base["summary"]["links"][e.id]["calls_per_s"] for e in bank.edges
                    if e.target == sid)
        close(svc(base, sid)["rps"], bank.ingress.get(sid, 0) + calls, 0.12)


def test_same_seed_same_result_other_seed_close(bank):
    a, b, c = sim(bank, seed=3), sim(bank, seed=3), sim(bank, seed=4)
    assert a["summary"] == b["summary"]
    close(c["summary"]["entry"]["latency_mean_ms"], a["summary"]["entry"]["latency_mean_ms"], 0.15)


def test_the_virtual_state_is_never_changed(bank):
    before = copy.deepcopy(bank.view())
    sim(bank, {"type": "add_server", "services": ["bank-database"]},
        {"type": "resource_change", "service": "bank-account", "slots": 3})
    assert bank.view() == before


@pytest.mark.parametrize("kind,reason", [("crash", None), ("downtime", "down")])
def test_1_service_failure(bank, base, kind, reason):
    r = sim(bank, {"type": "service_failure", "service": "bank-payment", "kind": kind})
    tx = svc(r, "bank-transaction")
    assert tx["error_rate"] > 0.3 and r["summary"]["entry"]["success_rate"] < 0.95
    assert r["summary"]["links"]["bank-transaction->bank-payment"]["circuit_open_share"] > 0.3
    if kind == "crash":
        assert svc(r, "bank-payment")["down_share"] == 1.0
    else:
        assert svc(r, "bank-payment")["rejected"].get(reason, 0) > 0
    # what does not need the payment gateway is not touched
    assert svc(r, "bank-customer")["error_rate"] == 0


def test_2_load_increase(bank, base):
    r = sim(bank, {"type": "load_increase", "factor": 3})
    close(r["summary"]["entry"]["requests_per_s"], 3 * base["summary"]["entry"]["requests_per_s"],
          0.08)
    one = sim(bank, {"type": "load_increase", "factor": 3, "service": "bank-account"})
    # only its external requests triple; the calls it receives from other services stay
    close(svc(one, "bank-account")["rps"] - svc(base, "bank-account")["rps"],
          2 * bank.ingress["bank-account"], 0.15)
    assert abs(svc(one, "bank-customer")["rps"] - svc(base, "bank-customer")["rps"]) < 0.5


def test_2_load_beyond_capacity_overloads(bank):
    small = bank.copy()
    small.services["bank-database"].slots = 2
    r = sim(small, {"type": "load_increase", "factor": 6})
    db = svc(r, "bank-database")
    assert status(db, None) == "overloaded" and db["utilization"] > 0.5
    assert sum(db["rejected"].values()) > 0 and r["summary"]["entry"]["success_rate"] < 0.99


def test_3_database_slowdown(bank, base):
    r = sim(bank, {"type": "database_slowdown", "latency_ms": 200})
    assert svc(r, "bank-database")["latency_mean_ms"] > svc(base, "bank-database")[
        "latency_mean_ms"] + 150
    assert svc(r, "bank-account")["latency_mean_ms"] > svc(base, "bank-account")[
        "latency_mean_ms"] + 150
    # beyond the callers' 1 s timeout the database is as good as gone
    slow = sim(bank, {"type": "database_slowdown", "latency_ms": 1500})
    assert slow["summary"]["links"]["bank-account->bank-database"]["failure_rate"] > 0.5


def test_4_service_latency_reaches_the_callers(bank, base):
    r = sim(bank, {"type": "service_latency", "service": "bank-payment", "latency_ms": 500,
                   "jitter": 0})
    close(svc(r, "bank-payment")["latency_mean_ms"] - svc(base, "bank-payment")["latency_mean_ms"],
          500, 0.05)
    assert svc(r, "bank-transaction")["latency_mean_ms"] > svc(base, "bank-transaction")[
        "latency_mean_ms"] + 200
    assert svc(r, "bank-account")["latency_mean_ms"] < svc(base, "bank-account")[
        "latency_mean_ms"] + 20


def test_5_cpu_overload(bank, base):
    r = sim(bank, {"type": "cpu_overload", "service": "bank-transaction", "magnitude": 1.0})
    tx, b = svc(r, "bank-transaction"), svc(base, "bank-transaction")
    assert tx["cpu_pct"] > 90  # the burners take the interpreter
    assert tx["latency_mean_ms"] > b["latency_mean_ms"] * 1.2


def test_6_memory_exhaustion(bank):
    full = sim(bank, {"type": "memory_exhaustion", "service": "bank-account"})
    acc = svc(full, "bank-account")
    assert acc["error_rate"] == 1.0 and set(acc["rejected"]) == {"memory"}
    assert acc["mem_pct"] >= 95
    half = sim(bank, {"type": "memory_exhaustion", "service": "bank-account", "magnitude": 0.5})
    assert svc(half, "bank-account")["error_rate"] == 0
    leak = sim(bank, {"type": "memory_exhaustion", "service": "bank-account", "leak_mb_per_s": 5},
               duration=90)
    errs = leak["timeline"]["services"]["bank-account"]["error_rate"]
    assert errs[5] == 0 and errs[-1] == 1.0  # fine at first, full later


def test_7_network_congestion(bank, base):
    r = sim(bank, {"type": "network_congestion", "latency_ms": 40})
    k = "bank-account->bank-database"
    close(r["summary"]["links"][k]["latency_ms"] - base["summary"]["links"][k]["latency_ms"], 40,
          0.15)
    lossy = sim(bank, {"type": "network_congestion", "latency_ms": 0, "loss": 0.2})
    links, before = lossy["summary"]["links"], base["summary"]["links"]
    assert links[k]["latency_ms"] > before[k]["latency_ms"] + 30
    one = sim(bank, {"type": "network_congestion", "latency_ms": 100,
                     "link": "bank-transaction->bank-payment"})
    assert one["summary"]["links"][k]["latency_ms"] == pytest.approx(
        base["summary"]["links"][k]["latency_ms"], rel=0.05)


def test_8_add_server_shares_the_load(bank):
    small = bank.copy()
    small.services["bank-database"].slots = 3
    load = {"type": "load_increase", "factor": 5}
    before = sim(small, load)
    after = sim(small, load, {"type": "add_server", "services": ["bank-database"], "cores": 4})
    assert after["hosts"]["virtual-server-1"] == {"cores": 4, "virtual": True, "processes": 1}
    assert svc(after, "bank-database")["replicas"] == 2
    assert svc(after, "bank-database")["utilization"] < svc(before, "bank-database")["utilization"]
    assert after["summary"]["entry"]["success_rate"] > before["summary"]["entry"]["success_rate"]


def test_9_resource_change(bank):
    load = {"type": "load_increase", "factor": 5}
    few = sim(bank, load, {"type": "resource_change", "service": "bank-database", "slots": 2})
    many = sim(bank, load, {"type": "resource_change", "service": "bank-database", "slots": 200})
    assert svc(few, "bank-database")["error_rate"] > svc(many, "bank-database")["error_rate"]
    assert svc(many, "bank-database")["slots"] == 200
    two = sim(bank, {"type": "resource_change", "service": "bank-fraud", "replicas": 2})
    assert svc(two, "bank-fraud")["replicas"] == 2
    with pytest.raises(ValidationError):
        Scenario(changes=[{"type": "resource_change", "service": "bank-fraud"}])


def test_9_a_longer_queue_waits_instead_of_refusing(bank):
    slow = {"type": "database_slowdown", "latency_ms": 100}
    short = sim(bank, slow, {"type": "resource_change", "service": "bank-database", "slots": 2})
    long = sim(bank, slow, {"type": "resource_change", "service": "bank-database", "slots": 2,
                            "queue_limit": 96})
    a, b = svc(short, "bank-database"), svc(long, "bank-database")
    assert a["rejected"].get("queue_full", 0) > b["rejected"].get("queue_full", 0)
    assert b["latency_mean_ms"] > a["latency_mean_ms"] and b["queue_max"] > 2


def test_10_recovery(bank):
    r = sim(bank, {"type": "service_recovery", "service": "bank-account", "down_at_s": 20,
                   "up_at_s": 40, "startup_s": 2}, duration=80)
    tl = r["timeline"]
    t = tl["t"]
    ok = r["timeline"]["services"]["bank-transaction"]["error_rate"]
    during = [e for x, e in zip(t, ok, strict=True) if 24 <= x <= 40]
    after = [e for x, e in zip(t, ok, strict=True) if x >= 52]
    assert min(during) > 0.5 and max(after) == 0.0
    down = tl["services"]["bank-account"]["down"]
    assert down[len(down) // 2 - 6] == 1.0 and down[-1] == 0.0
    with pytest.raises(ValidationError):
        Scenario(changes=[{"type": "service_recovery", "service": "x-y", "down_at_s": 9,
                           "up_at_s": 3}])


def test_unknown_names_are_refused(bank):
    with pytest.raises(KeyError):
        sim(bank, {"type": "service_failure", "service": "bank-nothing"})
    with pytest.raises(KeyError):
        sim(bank, {"type": "network_congestion", "latency_ms": 5, "link": "a-b->c-d"})


def test_a_run_has_a_bound(bank, monkeypatch):
    monkeypatch.setattr("app.whatif.engine.MAX_EVENTS", 5000)
    with pytest.raises(TooLarge):
        sim(bank, {"type": "load_increase", "factor": 20})


def test_comparison_and_report(bank):
    r = run(bank, Scenario(name="Payment down", changes=[
        {"type": "service_failure", "service": "bank-payment"}], duration_s=60))
    c = r["comparison"]
    assert c["services"]["bank-payment"]["alternative_status"] == "failed"
    assert c["services"]["bank-payment"]["baseline_status"] == "healthy"
    assert "bank-transaction" in c["worse"] and c["entry"]["success_rate"]["change"] < 0
    assert set(r["alternative"]["timeline"]["services"]["bank-payment"]["status"]) >= {"failed"}
    md = markdown(r)
    assert md.startswith("# What-if: Payment down") and "Nothing in the real bank was changed" in md


# ------------------------------------------------------------------------ calibration
def test_calibration_recovers_known_processing_times(bank):
    truth = bank.copy()
    measured = sim(truth, duration=200, seed=2)["summary"]["services"]
    guess = truth.copy()
    for sid, s in guess.services.items():
        s.measured = {k: measured[sid][k] for k in ("rps", "latency_mean_ms", "latency_ms")}
        s.own_ms *= 2.5  # a bad first guess
    fitted = calibrate(guess, rounds=6, duration_s=120)
    for sid, s in fitted.services.items():
        if measured[sid]["rps"] >= 1:
            # within a tenth of the latency it has to explain (calls dominate some services)
            assert abs(s.own_ms - truth.services[sid].own_ms) <= max(
                0.15 * truth.services[sid].own_ms, 0.1 * measured[sid]["latency_mean_ms"]), sid
    assert fitted.calibration["error"]["mean_pct"] < 8


# --------------------------------------------------------------------------- the twin
def test_virtual_state_from_the_twin_leaves_the_twin_alone():
    twin, world = DigitalTwin(MAP), World()
    feed_twin(twin, world, 3)
    before = (twin.version, twin.statuses(), twin.blueprint.checksum)
    st = from_twin(twin)
    st.services["bank-database"].slots = 1
    assert (twin.version, twin.statuses(), twin.blueprint.checksum) == before
    assert twin.dependency_map["services"]["database"]["max_concurrency"] == 96
    # 10 requests/s everywhere, 5 calls/s per link: half a call per request
    assert st.edges[0].calls == 0.5
    assert all(r > 0 for r in st.ingress.values())
    assert any("dependency map" in n for n in st.notes)  # no mean latency in this world


# -------------------------------------------------------------------------------- API
def test_api_scenarios_state_run_report(api):  # noqa: F811
    api.feed(3)
    cat = api.get("/api/v2/whatif/scenarios").json()
    assert len(cat["changes"]) == 10 and "failed" in cat["statuses"]
    st = api.get("/api/v2/whatif/state").json()
    assert st["calibrated"] is False and st["source"] == "twin"
    twin = api.sync.twin

    def fingerprint():  # what a simulation could change if it wrote to the twin
        return (twin.structure_version, twin.blueprint.checksum, twin.dependency_map,
                {c: dict(s.metrics) for c, s in twin.components.items()},
                {k: dict(s.metrics) for k, s in twin.links.items()})

    before = fingerprint()
    body = {"name": "Fraud slow", "duration_s": 30, "warmup_s": 5,
            "changes": [{"type": "service_latency", "service": "bank-fraud", "latency_ms": 300}]}
    r = api.post("/api/v2/whatif/run", json=body)
    assert r.status_code == 200, r.text
    run_ = r.json()
    assert run_["comparison"]["services"]["bank-fraud"]["latency_ms"]["change"] > 200
    assert fingerprint() == before  # the twin was not touched
    listed = api.get("/api/v2/whatif/runs").json()
    assert listed[0]["id"] == run_["id"] and listed[0]["name"] == "Fraud slow"
    assert api.get(f"/api/v2/whatif/runs/{run_['id']}").json()["id"] == run_["id"]
    md = api.get(f"/api/v2/whatif/runs/{run_['id']}/report")
    assert md.headers["content-type"].startswith("text/markdown") and "Fraud slow" in md.text
    js = api.get(f"/api/v2/whatif/runs/{run_['id']}/report?format=json").json()
    assert "timeline" not in js["baseline"]
    assert api.get("/api/v2/whatif/state").json()["calibrated"] is True


@pytest.mark.parametrize("body", [
    {"changes": [{"type": "explode", "service": "bank-fraud"}]},
    {"changes": [{"type": "load_increase", "factor": 99}]},
    {"changes": [{"type": "service_failure", "service": "bank-unknown"}]},
    {"duration_s": 5},
    {"changes": [{"type": "service_failure", "service": "Bank; DROP"}]},
    {"extra": 1},
])
def test_api_refuses_bad_scenarios(api, body):  # noqa: F811
    api.feed(2)
    assert api.post("/api/v2/whatif/run", json={"duration_s": 20, **body}).status_code == 422
    assert api.get("/api/v2/whatif/runs/not-a-run").status_code == 422
    assert api.get("/api/v2/whatif/runs/00000000-0000-0000-0000-000000000000").status_code == 404


def test_a_baseline_can_share_the_load_of_the_alternative(bank):
    load = {"type": "load_increase", "factor": 3}
    r = run(bank, Scenario(changes=[load, {"type": "resource_change", "service": "bank-fraud",
                                           "replicas": 2}],
                           baseline_changes=[load], duration_s=40))
    b, a = r["baseline"]["summary"]["entry"], r["alternative"]["summary"]["entry"]
    assert b["requests_per_s"] == pytest.approx(a["requests_per_s"], rel=0.02)
    assert r["alternative"]["summary"]["services"]["bank-fraud"]["replicas"] == 2
    assert r["baseline"]["summary"]["services"]["bank-fraud"]["replicas"] == 1
