"""Repeatable experiments: quality of the NSGA-II optimisation and of the RLS self-calibration.

    backend/.venv/Scripts/python backend/live/optimization_experiment.py     about 10 minutes

No bank needed: everything runs on the simulation, with fixed seeds, so the numbers can be
reproduced exactly. The virtual state is the dependency map's at 10 requests/s, or, with
``--state file.json``, a state saved from the backend (GET /api/v2/whatif/state).

1. NSGA-II on benchmark problems with known fronts (ZDT1, ZDT2, DTLZ2), five seeds: IGD.
2. NSGA-II against random search with the same number of simulated configurations, five seeds:
   hypervolume of the found fronts against one common reference point.
3. Robustness: the recommendations evaluated again with other simulation seeds.
4. Self-calibration: held-out prediction error before and after RLS, five seeds.

Results: backend/results/optimization.json and .md.
"""

from __future__ import annotations

import json
import math
import random
import statistics
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.calibration.selfcal import SelfCalibrator  # noqa: E402
from app.optimize.nsga2 import NSGA2, Solution, Var, igd, pareto  # noqa: E402
from app.optimize.problem import OBJECTIVES, Evaluator, Problem, Settings  # noqa: E402
from app.optimize.recommend import normalised_hv, optimise  # noqa: E402
from app.whatif.engine import simulate  # noqa: E402
from app.whatif.scenarios import Scenario  # noqa: E402
from app.whatif.state import VirtualState, from_map  # noqa: E402

SEEDS = [1, 2, 3, 4, 5]
POP, GENS = 24, 10


def mean_sd(xs: list[float]) -> str:
    return (
        f"{statistics.fmean(xs):.4f} ± {statistics.stdev(xs):.4f}"
        if len(xs) > 1
        else f"{xs[0]:.4f}"
    )


# ------------------------------------------------------------------ 1. benchmarks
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
        out.append(
            (
                (
                    (1 + g) * math.cos(a) * math.cos(b),
                    (1 + g) * math.cos(a) * math.sin(b),
                    (1 + g) * math.sin(a),
                ),
                0.0,
                {},
            )
        )
    return out


def dtlz2_truth(n=30):
    pts = []
    for i in range(n):
        for j in range(n):
            a, b = i / (n - 1) * math.pi / 2, j / (n - 1) * math.pi / 2
            pts.append((math.cos(a) * math.cos(b), math.cos(a) * math.sin(b), math.sin(a)))
    return pts


def benchmarks() -> list[dict]:
    rows = []
    for name, fn, nvar, truth, gens in [
        ("ZDT1", zdt(1), 30, [(t / 499, 1 - math.sqrt(t / 499)) for t in range(500)], 250),
        ("ZDT2", zdt(2), 30, [(t / 499, 1 - (t / 499) ** 2) for t in range(500)], 250),
        ("DTLZ2", dtlz2, 12, dtlz2_truth(), 250),
    ]:
        vals = []
        for seed in SEEDS:
            front = [
                s.f
                for s in pareto(
                    NSGA2([Var(f"x{i}") for i in range(nvar)], fn, pop_size=100, seed=seed).run(
                        gens
                    )
                )
            ]
            vals.append(igd(front, truth))
        rows.append(
            {
                "problem": name,
                "variables": nvar,
                "generations": gens,
                "evaluations": 100 * (gens + 1),
                "igd": vals,
            }
        )
        print(name, mean_sd(vals), flush=True)
    return rows


# -------------------------------------------------- 2. NSGA-II against random search
def random_search(p: Problem, ev: Evaluator, budget: int, seed: int) -> list[Solution]:
    rng = random.Random(seed)
    xs = list(
        dict.fromkeys(
            [p.encode(p.current())]
            + [tuple(rng.choice(v.choices) for v in p.vars) for _ in range(budget * 2)]
        )
    )[:budget]
    return [Solution(x, tuple(f), cv, d) for x, (f, cv, d) in zip(xs, ev(xs), strict=True)]


def versus(state: VirtualState, peak: float = 3.0) -> dict:
    p = Problem(state, Settings(peak_factor=peak))
    ev = Evaluator(p)
    runs = []
    try:
        for seed in SEEDS:
            t = time.perf_counter()
            r = optimise(state, Settings(peak_factor=peak), POP, GENS, seed)
            nsga = [tuple(x["objectives"][k] for k in OBJECTIVES) for x in r["front"]]
            budget = r["evaluations"]
            rs = pareto(random_search(p, ev, budget, seed))
            runs.append(
                {
                    "seed": seed,
                    "evaluations": budget,
                    "nsga2_front": nsga,
                    "random_front": [s.f for s in rs],
                    "recommendations": r["recommendations"],
                    "current": r["current"]["objectives"],
                    "wall_s": time.perf_counter() - t,
                }
            )
            print("seed", seed, "evaluations", budget, flush=True)
    finally:
        ev.close()
    # one reference point for all: 10 % beyond the worst value found by anyone
    allpts = [f for r in runs for f in r["nsga2_front"] + r["random_front"]]
    ref = [max(max(f[i] for f in allpts) * 1.1, 1e-6) for i in range(len(OBJECTIVES))]
    for r in runs:
        r["hv_nsga2"] = normalised_hv(r["nsga2_front"], ref, samples=20000)
        r["hv_random"] = normalised_hv(r["random_front"], ref, samples=20000)
        print(
            "seed",
            r["seed"],
            "HV nsga2",
            round(r["hv_nsga2"], 4),
            "random",
            round(r["hv_random"], 4),
            flush=True,
        )
    return {"reference": ref, "runs": runs, "peak_factor": peak}


# ------------------------------------------------------------------- 3. robustness
def robustness(state: VirtualState, recs: list[dict]) -> list[dict]:
    """The same configurations, simulated with other random numbers."""
    out = []
    for rec in recs:
        vals = {k: [] for k in OBJECTIVES}
        for seed in (101, 102, 103):
            p = Problem(state, Settings(seed=seed))
            from app.optimize.problem import evaluate_one

            f, _, _ = evaluate_one(
                state.view(),
                p.settings.view(),
                p.ids,
                p.encode(p.decode(tuple(_x(p, rec["config"])))),
            )
            for k, v in zip(OBJECTIVES, f, strict=True):
                vals[k].append(v)
        out.append(
            {
                "priority": rec["priority"],
                "found": rec["objectives"],
                "other_seeds": {k: [round(v, 4) for v in vs] for k, vs in vals.items()},
            }
        )
    return out


def _x(p: Problem, cfg: dict) -> list:
    out = []
    for sid in p.ids:
        s = cfg["services"][sid]
        out += [s["replicas"], s["slots"], s["cpu"], s["memory"]]
    return out + [cfg["servers"]]


# ------------------------------------------------------------- 4. self-calibration
def measure(st: VirtualState, factor: float, seed: int):
    w = st.copy()
    w.ingress = {k: v * factor for k, v in st.ingress.items()}
    r = simulate(w, Scenario(duration_s=120, warmup_s=10, seed=seed, bucket_s=5))["summary"]
    comp = {
        sid: {
            "rps": s["rps"],
            "latency_mean_ms": s["latency_mean_ms"],
            "cpu_pct": s["cpu_pct"],
            "error_rate": s["error_rate"],
            "queue_length": s["queue_mean"],
        }
        for sid, s in r["services"].items()
    }
    return comp, r["links"]


def selfcal(base: VirtualState) -> list[dict]:
    out = []
    for seed in SEEDS:
        rng = random.Random(seed)
        truth = base.copy()
        for s in truth.services.values():
            s.own_ms_per_rps = rng.uniform(0.1, 0.6)
            s.idle_cpu_pct = rng.uniform(0.5, 3)
            s.own_ms *= rng.uniform(0.8, 1.2)
        model = base.copy()
        for s in model.services.values():
            s.own_ms *= rng.uniform(0.6, 1.6)
        cal = SelfCalibrator(duration_s=120)
        held = [measure(truth, f, 900 + seed) for f in (1.7, 2.8)]

        def held_error(st, held=held, cal=cal):
            errs = []
            for f, (comp, links) in zip((1.7, 2.8), held, strict=True):
                w = st.copy()
                w.ingress = {k: v * f for k, v in base.ingress.items()}
                sids = [s for s in st.services if comp[s]["rps"] >= 0.5]
                errs.append(cal.errors(cal.predict(w), comp, links, sids)["latency_mape"])
            return statistics.fmean(errs)

        before = held_error(model)
        accepted = 0
        for i, f in enumerate([1, 2, 3, 1.5, 2.5, 1, 3, 2, 1.5, 2.5, 1, 3]):
            model, ev = cal.cycle(model, *measure(truth, f, 100 * seed + i))
            accepted += ev["accepted"]
        after = held_error(model)
        out.append(
            {
                "seed": seed,
                "held_out_mape_before": round(before, 4),
                "held_out_mape_after": round(after, 4),
                "cycles": 12,
                "accepted": accepted,
            }
        )
        print("selfcal seed", seed, round(before, 4), "->", round(after, 4), flush=True)
    return out


def main() -> int:
    t0 = time.perf_counter()
    args = sys.argv[1:]
    if "--state" in args:
        state = VirtualState.from_view(
            json.loads(Path(args[args.index("--state") + 1]).read_text(encoding="utf-8"))
        )
        source = "saved state"
    else:
        state = from_map(
            json.loads((ROOT / "banking-sim/dependency_map.json").read_text(encoding="utf-8")),
            rps=10,
        )
        source = "dependency map at 10 requests/s"
    if "--selfcal" in args:  # only section 4 again; the rest is kept from the last full run
        res = json.loads((ROOT / "backend/results/optimization.json").read_text(encoding="utf-8"))
        res["selfcal"] = selfcal(state)
        res["selfcal_run_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        write(res)
        return 0
    res = {
        "run_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "state": source,
        "benchmarks": benchmarks(),
    }
    res["versus_random"] = versus(state)
    res["versus_random_peak8"] = versus(state, 8.0)
    recs = res["versus_random"]["runs"][0]["recommendations"]
    res["robustness"] = robustness(state, recs)
    res["selfcal"] = selfcal(state)
    res["wall_s"] = round(time.perf_counter() - t0)
    write(res)
    return 0


def write(res: dict) -> None:
    out = ROOT / "backend" / "results" / "optimization"
    out.with_suffix(".json").write_text(
        json.dumps(res, indent=1, default=str) + "\n", encoding="utf-8", newline="\n"
    )
    vr = res["versus_random"]["runs"]
    v8 = res["versus_random_peak8"]["runs"]
    hv_n = [r["hv_nsga2"] for r in vr]
    hv_r = [r["hv_random"] for r in vr]
    wins = sum(a > b for a, b in zip(hv_n, hv_r, strict=True))
    sc = res["selfcal"]
    lines = [
        "# Optimisation and self-calibration: repeatable experiments",
        "",
        f"Run at {res['run_at']} on the simulation only ({res['state']}), fixed seeds "
        f"{SEEDS}; {res['wall_s']} s. Generated by `backend/live/optimization_experiment.py`.",
        "",
        "## 1. NSGA-II on benchmark problems",
        "",
        "Inverted generational distance to the known Pareto front (lower is better), population "
        "100, mean ± standard deviation over five seeds.",
        "",
        "| Problem | Variables | Evaluations | IGD |",
        "|---|---|---|---|",
        *[
            f"| {b['problem']} | {b['variables']} | {b['evaluations']} | {mean_sd(b['igd'])} |"
            for b in res["benchmarks"]
        ],
        "",
        "## 2. NSGA-II against random search, on the bank",
        "",
        f"The same number of simulated configurations for both ({vr[0]['evaluations']} per seed, "
        f"population {POP}, {GENS} generations). Hypervolume of the found Pareto front, five "
        "objectives normalised by one common reference point (higher is better).",
        "",
        "| Seed | NSGA-II | Random search |",
        "|---|---|---|",
        *[f"| {r['seed']} | {r['hv_nsga2']:.4f} | {r['hv_random']:.4f} |" for r in vr],
        f"| **mean** | **{mean_sd(hv_n)}** | **{mean_sd(hv_r)}** |",
        "",
        f"NSGA-II found the larger hypervolume in {wins} of {len(vr)} seeds (peak ×3).",
        "",
        "The same at peak ×8, where resources matter more:",
        "",
        "| Seed | NSGA-II | Random search |",
        "|---|---|---|",
        *[f"| {r['seed']} | {r['hv_nsga2']:.4f} | {r['hv_random']:.4f} |" for r in v8],
        f"| **mean** | **{mean_sd([r['hv_nsga2'] for r in v8])}** | "
        f"**{mean_sd([r['hv_random'] for r in v8])}** |",
        "",
        f"NSGA-II found the larger hypervolume in "
        f"{sum(r['hv_nsga2'] > r['hv_random'] for r in v8)} of {len(v8)} seeds (peak ×8).",
        "",
        "Reading: at the bank's light load almost every configuration has the same latency (the "
        "transaction service's calls one after another set its floor), so the front is shaped by "
        "cost and resilience, which random sampling covers nearly as well with this budget; "
        "NSGA-II "
        "keeps a population of 24 while random search keeps every non-dominated point it meets. "
        "NSGA-II's advantage shows where resources start to matter (peak ×8) and stays modest at "
        "this budget. Its correctness is shown by the benchmarks above.",
        "",
        "## 3. Robustness of the recommendations",
        "",
        "The recommendations of seed 1, simulated again with three other random seeds: the "
        "objectives they were chosen for, and what other random numbers give.",
        "",
        "| Recommendation | p95 at peak (found / others) | Cost "
        "| Requests lost when a replica fails |",
        "|---|---|---|---|",
    ]
    for r in res["robustness"]:
        o, f = r["other_seeds"], r["found"]
        lines.append(
            f"| {r['priority']} | {f['latency_ms']:.0f} / "
            f"{', '.join(f'{v:.0f}' for v in o['latency_ms'])} ms | {f['cost']:.0f} USD "
            f"| {f['failure_risk']:.1%} / {', '.join(f'{v:.1%}' for v in o['failure_risk'])} |"
        )
    lines += [
        "",
        "## 4. Self-calibration (RLS)",
        "",
        "A 'true' bank whose services slow down with load (a random slope per service) and use "
        "idle CPU; the model starts with wrong processing times and no slope. Twelve cycles at "
        "loads ×1 to ×3, then the prediction error (mean absolute relative error of the mean "
        "latency) at two loads never used for learning (×1.7 and ×2.8). "
        f"Run at {res.get('selfcal_run_at', res['run_at'])}.",
        "",
        "| Seed | Error before | Error after | Cycles accepted |",
        "|---|---|---|---|",
        *[
            f"| {r['seed']} | {r['held_out_mape_before']:.1%} | {r['held_out_mape_after']:.1%} | "
            f"{r['accepted']}/{r['cycles']} |"
            for r in sc
        ],
        f"| **mean** | **{statistics.fmean(r['held_out_mape_before'] for r in sc):.1%}** | "
        f"**{statistics.fmean(r['held_out_mape_after'] for r in sc):.1%}** | |",
        "",
        "These experiments test the algorithms against known answers. Whether the simulation "
        "itself matches the bank is the subject of docs/14 (validation) and of the live "
        "self-calibration check (backend/results/selfcal_live.md).",
        "",
    ]
    out.with_suffix(".md").write_text("\n".join(lines), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    sys.exit(main())
