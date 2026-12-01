"""Running NSGA-II on the bank, and turning the Pareto front into recommendations.

There is no single best configuration: the front holds configurations that are each better than
the others in some objective. The recommendations are points of the front chosen for different
priorities, each with what it gains and what it gives up compared with the current configuration
and with the other recommendations. They are recommendations only: nothing is applied.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime

from app.optimize.nsga2 import NSGA2, Solution, hypervolume, pareto
from app.optimize.problem import LABELS, OBJECTIVES, Config, Evaluator, Problem, Settings
from app.whatif.state import VirtualState

PRIORITIES = {
    "cheapest": "Lowest cost that keeps the availability target",
    "fastest": "Lowest latency at peak load",
    "resilient": "Fewest requests lost when a replica fails",
    "balanced": "Closest to the best of every objective at once (the knee of the front)",
}


def norm(front: list[Solution]) -> tuple[list[float], list[float]]:
    lo = [min(s.f[i] for s in front) for i in range(len(OBJECTIVES))]
    hi = [max(s.f[i] for s in front) for i in range(len(OBJECTIVES))]
    return lo, hi


def scaled(s: Solution, lo: list[float], hi: list[float]) -> list[float]:
    return [(v - a) / (b - a) if b > a else 0.0 for v, a, b in zip(s.f, lo, hi, strict=True)]


def pick(front: list[Solution]) -> dict[str, Solution]:
    lo, hi = norm(front)
    by = lambda i: min(front, key=lambda s: (s.f[i], sum(scaled(s, lo, hi))))  # noqa: E731
    return {
        "cheapest": by(OBJECTIVES.index("cost")),
        "fastest": by(OBJECTIVES.index("latency_ms")),
        "resilient": min(front, key=lambda s: (s.f[3], s.f[4], s.f[1])),
        "balanced": min(front, key=lambda s: sum(v * v for v in scaled(s, lo, hi))),
    }


def reference(pop: list[Solution]) -> list[float]:
    """Reference point for the hypervolume: 10 % beyond the worst value of each objective."""
    return [max(max(s.f[i] for s in pop) * 1.1, 1e-6) for i in range(len(OBJECTIVES))]


def normalised_hv(points: list[tuple], ref: list[float], samples: int = 6000) -> float:
    """Hypervolume of the objectives divided by the reference point: 0 to 1, comparable across
    runs with the same reference. An objective that is 0 everywhere does not shrink it."""
    pts = [tuple(v / r for v, r in zip(p, ref, strict=True)) for p in points]
    return hypervolume(pts, [1.0] * len(ref), samples=samples, seed=1) if pts else 0.0


def objectives(s: Solution) -> dict[str, float]:
    return {k: round(v, 4) for k, v in zip(OBJECTIVES, s.f, strict=True)}


def differences(p: Problem, cfg: Config, cur: Config) -> list[str]:
    """What changes against the current configuration, in words."""
    out = []
    for sid in p.ids:
        a, b = cur.services[sid], cfg.services[sid]
        parts = []
        if a["replicas"] != b["replicas"]:
            parts.append(f"{a['replicas']} → {b['replicas']} replicas")
        if a["slots"] != b["slots"]:
            parts.append(f"{a['slots']} → {b['slots']} worker slots")
        if a["cpu"] != b["cpu"]:
            parts.append(f"{a['cpu']:g} → {b['cpu']:g} vCPU")
        if a["memory"] != b["memory"]:
            parts.append(f"{a['memory']} → {b['memory']} MB")
        if parts:
            out.append(f"{p.state.services[sid].title}: " + ", ".join(parts))
    if cfg.servers != cur.servers:
        out.append(f"servers: {cur.servers} → {cfg.servers}")
    return out


def tradeoff(name: str, s: Solution, base: Solution, picks: dict[str, Solution]) -> list[str]:
    """What it gains and what it gives up: against the current one and the other picks."""
    words = []

    def rel(i: int, a: Solution, b: Solution) -> float | None:
        return (a.f[i] - b.f[i]) / b.f[i] if b.f[i] else None

    lat, cost, util, risk, unav = range(5)
    r = rel(cost, s, base)
    if r is not None:
        words.append(
            f"cost {'+' if r >= 0 else ''}{r * 100:.0f} % against now "
            f"({base.f[cost]:.0f} → {s.f[cost]:.0f} USD/month)"
        )
    r = rel(lat, s, base)
    if r is not None:
        words.append(
            f"p95 at peak {'+' if r >= 0 else ''}{r * 100:.0f} % "
            f"({base.f[lat]:.0f} → {s.f[lat]:.0f} ms)"
        )
    words.append(
        f"requests lost when a replica fails: {base.f[risk] * 100:.1f} % → {s.f[risk] * 100:.1f} %"
    )
    words.append(f"utilisation {base.f[util] * 100:.0f} % → {s.f[util] * 100:.0f} %")
    for other, o in picks.items():
        if other == name or o.x == s.x:
            continue
        better = [OBJECTIVES[i] for i in range(5) if o.f[i] < s.f[i] * 0.98]
        if better:
            words.append(f"the {other} option is better in " + ", ".join(LABELS[k] for k in better))
    return words


def optimise(
    state: VirtualState,
    settings: Settings | None = None,
    pop_size: int = 24,
    generations: int = 10,
    seed: int = 7,
    progress=None,
    workers: int | None = None,
) -> dict:
    t0 = time.perf_counter()
    p = Problem(state, settings or Settings())
    ev = Evaluator(p, workers)
    cur = p.current()
    cur_x = p.encode(cur)
    hv_ref = None
    history: list[dict] = []
    algo = NSGA2(p.vars, ev, pop_size=pop_size, seed=seed)

    def step(g: int, pop: list[Solution]) -> None:
        nonlocal hv_ref
        front = pareto(pop)
        if hv_ref is None:  # fixed after the first generation, so the values compare
            hv_ref = reference(pop)
        hv = normalised_hv([s.f for s in front], hv_ref)
        history.append(
            {
                "generation": g,
                "front": len(front),
                "evaluations": algo.evaluations,
                "hypervolume": hv,
            }
        )
        if progress:
            progress(g, generations, algo.evaluations)

    try:
        pop = algo.run(generations, initial=[cur_x], on_generation=step)
        base = algo.cache[cur_x]
    finally:
        ev.close()
    front = sorted(pareto(pop), key=lambda s: s.f[1])
    picks = pick(front) if front else {}
    dominated = [
        s for s in front if all(a <= b for a, b in zip(s.f, base.f, strict=True)) and s.x != base.x
    ]

    def entry(s: Solution) -> dict:
        cfg = p.decode(s.x)
        return {
            "id": "-".join(map(str, s.x)),
            "objectives": objectives(s),
            "config": cfg.view(),
            "changes": p.changes(cfg),
            "differences": differences(p, cfg, cur),
            "detail": s.data,
            "feasible": s.feasible,
        }

    recs = []
    for name, s in picks.items():
        recs.append(
            {
                "priority": name,
                "title": PRIORITIES[name],
                **entry(s),
                "tradeoffs": tradeoff(name, s, base, picks),
            }
        )
    return {
        "id": str(uuid.uuid4()),
        "created_at": datetime.now(UTC).isoformat(),
        "settings": p.settings.view(),
        "pop_size": pop_size,
        "generations": generations,
        "seed": seed,
        "evaluations": algo.evaluations,
        "wall_s": round(time.perf_counter() - t0, 1),
        "objectives": [{"key": k, "label": LABELS[k]} for k in OBJECTIVES],
        "variables": [{"name": v.name, "choices": list(v.choices)} for v in p.vars],
        "current": {**entry(base), "dominated_by": len(dominated)},
        "front": [entry(s) for s in front],
        "recommendations": recs,
        "history": history,
        "hypervolume_reference": hv_ref,
        "note": "Recommendations only. Nothing has been changed in the bank; each configuration "
        "was evaluated in the simulation, at the load measured when the virtual state "
        "was taken. No configuration is best in every objective.",
    }
