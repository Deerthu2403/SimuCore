"""NSGA-II on benchmark problems, the bank as an optimisation problem, recommendations, API."""

import copy
import json
import math
import time
from pathlib import Path

import pytest

from app.optimize.nsga2 import NSGA2, Solution, Var, dominates, hypervolume, igd, pareto
from app.optimize.problem import PRICES, Config, Problem, Settings, evaluate_one
from app.optimize.recommend import optimise
from app.optimize.report import markdown
from app.whatif.scenarios import Scenario
from app.whatif.state import from_map
from tests.test_digital_twin import api  # noqa: F401

BANK = json.loads((Path(__file__).resolve().parents[2] / "banking-sim/dependency_map.json")
                  .read_text(encoding="utf-8"))


# ------------------------------------------------------------------ benchmark problems
def zdt(kind):
    def f(xs):
        out = []
        for x in xs:
            g = 1 + 9 * sum(x[1:]) / (len(x) - 1)
            h = 1 - math.sqrt(x[0] / g) if kind == 1 else 1 - (x[0] / g) ** 2
            out.append(((x[0], g * h), 0.0, {}))
        return out
    return f


def dtlz2(xs):
    out = []
    for x in xs:
        g = sum((v - 0.5) ** 2 for v in x[2:])
        a, b = x[0] * math.pi / 2, x[1] * math.pi / 2
        out.append((((1 + g) * math.cos(a) * math.cos(b), (1 + g) * math.cos(a) * math.sin(b),
                     (1 + g) * math.sin(a)), 0.0, {}))
    return out


@pytest.mark.parametrize("kind,shape", [(1, lambda t: 1 - math.sqrt(t)), (2, lambda t: 1 - t * t)])
def test_nsga2_finds_the_zdt_fronts(kind, shape):
    algo = NSGA2([Var(f"x{i}") for i in range(10)], zdt(kind), pop_size=60, seed=3)
    front = [s.f for s in pareto(algo.run(120))]
    truth = [(t / 199, shape(t / 199)) for t in range(200)]
    assert igd(front, truth) < 0.02
    assert len(front) >= 40  # spread along the front, not one point


def test_nsga2_three_objectives_dtlz2():
    algo = NSGA2([Var(f"x{i}") for i in range(7)], dtlz2, pop_size=80, seed=2)
    front = [s.f for s in pareto(algo.run(100))]
    # on the true front f1² + f2² + f3² = 1
    radius = [math.sqrt(sum(v * v for v in f)) for f in front]
    assert sum(radius) / len(radius) < 1.02


def test_constraints_are_respected():
    # minimise (x, y) with x + y >= 1: the front is the line x + y = 1
    def f(xs):
        return [((x, y), max(0.0, 1 - x - y), {}) for x, y in xs]
    algo = NSGA2([Var("x"), Var("y")], f, pop_size=40, seed=1)
    front = pareto(algo.run(60))
    assert front and all(s.feasible for s in front)
    gap = [s.f[0] + s.f[1] - 1 for s in front]
    assert sum(gap) / len(gap) < 0.02 and max(gap) < 0.06  # on the boundary, still converging


def test_discrete_variables_stay_on_their_grid():
    grid = (1, 2, 4, 8, 16)

    def f(xs):
        return [((a + b, 64 / (a * b)), 0.0, {}) for a, b in xs]
    algo = NSGA2([Var("a", grid), Var("b", grid)], f, pop_size=16, seed=4)
    pop = algo.run(20)
    assert all(a in grid and b in grid for s in pop for a, b in [s.x])
    assert (16, 16) in {s.x for s in pareto(pop)}  # the cheapest product


def test_same_seed_same_result_and_a_cache():
    calls = []

    def f(xs):
        calls.extend(xs)
        return zdt(1)(xs)
    a = NSGA2([Var(f"x{i}") for i in range(5)], f, pop_size=20, seed=9).run(10)
    n = len(calls)
    b = NSGA2([Var(f"x{i}") for i in range(5)], zdt(1), pop_size=20, seed=9).run(10)
    assert [s.x for s in a] == [s.x for s in b]
    assert n == len(set(calls))  # nothing is evaluated twice


def test_constrained_domination():
    ok, better, bad, worse = (Solution((), (1, 1)), Solution((), (0, 1)),
                              Solution((), (0, 0), cv=0.1), Solution((), (0, 0), cv=0.5))
    assert dominates(better, ok) and not dominates(ok, better)
    assert dominates(ok, bad) and dominates(bad, worse) and not dominates(worse, bad)


def test_hypervolume():
    assert hypervolume([(0.5, 0.5)], (1, 1)) == 0.25
    assert hypervolume([(0, 0.5), (0.5, 0)], (1, 1)) == 0.75
    cube = hypervolume([(0.5, 0.5, 0.5)], (1, 1, 1), samples=20000)
    assert abs(cube - 0.125) < 0.01


# ------------------------------------------------------------------ the bank problem
@pytest.fixture(scope="module")
def problem():
    return Problem(from_map(BANK, rps=10), Settings(duration_s=25, server_cores=16))


def test_cost_model(problem):
    cfg = problem.current()
    vcpu = sum(s["replicas"] * s["cpu"] for s in cfg.services.values())
    gb = sum(s["replicas"] * s["memory"] for s in cfg.services.values()) / 1024
    want = vcpu * PRICES["vcpu_month"] + gb * PRICES["gb_month"] + PRICES["server_month"]
    assert problem.cost(cfg) == pytest.approx(want, abs=0.01)


def test_encoding_round_trip_and_the_database_stays_single(problem):
    cfg = problem.current()
    assert problem.decode(problem.encode(cfg)).view() == cfg.view()
    db = next(v for v in problem.vars if v.name == "bank-database.replicas")
    assert db.choices == (1,)


def test_placement_spreads_extra_replicas(problem):
    cfg = problem.current()
    for s in cfg.services.values():
        s["replicas"] = 3
    cfg.services["bank-database"]["replicas"] = 1
    cfg.servers = 3
    place = problem.placement(cfg)
    assert all(h[0] == 0 for h in place.values())
    extra = [h for hosts in place.values() for h in hosts[1:]]
    assert set(extra) == {1, 2} and abs(extra.count(1) - extra.count(2)) <= 1
    changes = problem.changes(cfg)
    Scenario(changes=changes)  # valid what-if changes
    assert [c["type"] for c in changes].count("add_server") == 2


def test_constraints_of_the_bank(problem):
    cfg = problem.current()
    assert problem.violation(cfg) == {"server_cpu": 0, "server_memory": 0, "budget": 0}
    big = Config({k: dict(v, replicas=3, cpu=1.0, memory=1024) for k, v in cfg.services.items()}, 1)
    v = problem.violation(big)
    assert v["server_cpu"] > 0 and v["server_memory"] == 0
    poor = Problem(problem.state, Settings(max_cost=100, server_cores=16))
    assert poor.violation(cfg)["budget"] > 0


def test_more_replicas_lower_the_failure_risk_and_cost_more(problem):
    args = (problem.state.view(), problem.settings.view(), problem.ids)
    cur = problem.current()
    f1, _, _ = evaluate_one(*args, problem.encode(cur))
    two = copy.deepcopy(cur)
    for sid, s in two.services.items():
        s["replicas"] = 1 if sid == "bank-database" else 2
    two.servers = 2
    f2, cv, _ = evaluate_one(*args, problem.encode(two))
    assert f2[3] < f1[3] and f2[1] > f1[1] and cv == 0


def test_optimisation_recommends_and_changes_nothing(problem):
    before = copy.deepcopy(problem.state.view())
    t = time.perf_counter()
    r = optimise(problem.state, Settings(duration_s=20, server_cores=16), pop_size=8,
                 generations=2, workers=1)
    assert time.perf_counter() - t < 120
    assert problem.state.view() == before
    assert {x["priority"] for x in r["recommendations"]} == {"cheapest", "fastest", "resilient",
                                                             "balanced"}
    assert r["current"]["objectives"]["cost"] > 0 and r["front"]
    for x in r["recommendations"]:
        assert x["tradeoffs"] and x["feasible"]
        assert x["changes"][0]["type"] == "resource_change"
    assert all(not any(dominates_dict(a, b) for b in r["front"]) for a in r["front"])
    md = markdown(r)
    assert "Nothing has been changed in the bank" in md and "No configuration is best" in md
    assert len(r["history"]) == 3


def dominates_dict(a, b):
    ka, kb = a["objectives"], b["objectives"]
    keys = list(ka)
    return all(kb[k] <= ka[k] for k in keys) and any(kb[k] < ka[k] for k in keys)


# ---------------------------------------------------------------------------- API
def test_api_optimise(api):  # noqa: F811
    api.feed(3)
    m = api.get("/api/v2/optimize/model").json()
    assert len(m["objectives"]) == 5 and m["prices_usd_month"]["vcpu_month"] > 0
    assert api.post("/api/v2/optimize", json={"pop_size": 2}).status_code == 422
    r = api.post("/api/v2/optimize", json={"pop_size": 8, "generations": 1, "duration_s": 20})
    assert r.status_code == 200, r.text
    job = r.json()
    for _ in range(600):
        j = api.get(f"/api/v2/optimize/jobs/{job['id']}").json()
        if j["status"] in ("done", "failed"):
            break
        time.sleep(0.2)
    assert j["status"] == "done", j
    res = api.get(f"/api/v2/optimize/runs/{j['result_id']}").json()
    assert "recommendations" in res, res
    assert res["recommendations"] and res["current"]
    assert api.get("/api/v2/optimize/runs").json()[0]["id"] == res["id"]
    md = api.get(f"/api/v2/optimize/runs/{res['id']}/report")
    assert "Recommendations only" in md.text
