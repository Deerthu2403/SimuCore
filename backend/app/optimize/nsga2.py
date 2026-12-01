"""NSGA-II (Deb et al., 2002) for mixed discrete/real decision variables, with constraints.

* Every objective is minimised.
* Constraints by *constrained domination*: a feasible solution beats an infeasible one, two
  infeasible ones are compared by their total violation, two feasible ones by Pareto dominance.
* Selection: binary tournament on (rank, crowding distance). Survival: parents and offspring
  together, front by front, the last front cut by crowding distance (elitist).
* Variation: real variables by simulated binary crossover and polynomial mutation; discrete
  variables (a list of allowed values) by uniform crossover and a mutation that moves to a
  neighbouring value, or rarely to any value.

Deterministic for a given seed. Evaluations are cached by decision vector.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Var:
    name: str
    choices: tuple | None = None  # discrete: the allowed values, in order
    low: float = 0.0  # real
    high: float = 1.0

    @property
    def discrete(self) -> bool:
        return self.choices is not None


@dataclass
class Solution:
    x: tuple
    f: tuple[float, ...] = ()
    cv: float = 0.0  # total constraint violation, 0 = feasible
    data: dict = field(default_factory=dict)
    rank: int = 0
    crowd: float = 0.0

    @property
    def feasible(self) -> bool:
        return self.cv <= 0


Evaluate = Callable[[list[tuple]], list[tuple[tuple[float, ...], float, dict]]]


def dominates(a: Solution, b: Solution) -> bool:
    if a.feasible and not b.feasible:
        return True
    if not a.feasible:
        return not b.feasible and a.cv < b.cv
    return all(x <= y for x, y in zip(a.f, b.f, strict=True)) and any(
        x < y for x, y in zip(a.f, b.f, strict=True)
    )


def sort_fronts(pop: Sequence[Solution]) -> list[list[Solution]]:
    """Fast non-dominated sort; sets ``rank``."""
    n = len(pop)
    beats: list[list[int]] = [[] for _ in range(n)]
    beaten = [0] * n
    fronts: list[list[int]] = [[]]
    for i in range(n):
        for j in range(i + 1, n):
            if dominates(pop[i], pop[j]):
                beats[i].append(j)
                beaten[j] += 1
            elif dominates(pop[j], pop[i]):
                beats[j].append(i)
                beaten[i] += 1
    for i in range(n):
        if beaten[i] == 0:
            fronts[0].append(i)
    k = 0
    while fronts[k]:
        nxt = []
        for i in fronts[k]:
            pop[i].rank = k
            for j in beats[i]:
                beaten[j] -= 1
                if beaten[j] == 0:
                    nxt.append(j)
        k += 1
        fronts.append(nxt)
    return [[pop[i] for i in fr] for fr in fronts if fr]


def crowding(front: list[Solution]) -> None:
    for s in front:
        s.crowd = 0.0
    if len(front) <= 2:
        for s in front:
            s.crowd = math.inf
        return
    for m in range(len(front[0].f)):
        front.sort(key=lambda s, m=m: s.f[m])
        lo, hi = front[0].f[m], front[-1].f[m]
        front[0].crowd = front[-1].crowd = math.inf
        if hi - lo <= 0:
            continue
        for i in range(1, len(front) - 1):
            front[i].crowd += (front[i + 1].f[m] - front[i - 1].f[m]) / (hi - lo)


class NSGA2:
    def __init__(
        self,
        variables: Sequence[Var],
        evaluate: Evaluate,
        pop_size: int = 40,
        seed: int = 1,
        crossover: float = 0.9,
        eta_c: float = 15,
        eta_m: float = 20,
        mutation: float | None = None,
    ) -> None:
        self.vars = list(variables)
        self.evaluate = evaluate
        self.pop_size = pop_size + pop_size % 2
        self.rng = random.Random(seed)
        self.pc, self.eta_c, self.eta_m = crossover, eta_c, eta_m
        self.pm = mutation if mutation is not None else 1.0 / len(self.vars)
        self.cache: dict[tuple, Solution] = {}
        self.evaluations = 0
        self.history: list[dict] = []

    # ------------------------------------------------------------------ evaluation
    def _evaluate(self, xs: list[tuple]) -> list[Solution]:
        new = list(dict.fromkeys(x for x in xs if x not in self.cache))
        if new:
            for x, (f, cv, data) in zip(new, self.evaluate(new), strict=True):
                self.cache[x] = Solution(x, tuple(f), max(0.0, cv), data)
            self.evaluations += len(new)
        return [Solution(x, self.cache[x].f, self.cache[x].cv, self.cache[x].data) for x in xs]

    # -------------------------------------------------------------------- variation
    def random_x(self) -> tuple:
        return tuple(
            self.rng.choice(v.choices) if v.discrete else self.rng.uniform(v.low, v.high)
            for v in self.vars
        )

    def _sbx(self, a: float, b: float, v: Var) -> tuple[float, float]:
        """Simulated binary crossover, bounded (Deb and Agrawal, as in Deb's reference code)."""
        if self.rng.random() > 0.5 or abs(a - b) < 1e-14:
            return a, b
        y1, y2 = min(a, b), max(a, b)
        lo, hi, eta = v.low, v.high, self.eta_c
        u = self.rng.random()

        def child(beta: float) -> float:
            alpha = 2.0 - beta ** -(eta + 1)
            q = (
                (u * alpha) ** (1 / (eta + 1))
                if u <= 1 / alpha
                else (1 / (2 - u * alpha)) ** (1 / (eta + 1))
            )
            return q

        q1 = child(1 + 2 * (y1 - lo) / (y2 - y1))
        c1 = 0.5 * ((y1 + y2) - q1 * (y2 - y1))
        q2 = child(1 + 2 * (hi - y2) / (y2 - y1))
        c2 = 0.5 * ((y1 + y2) + q2 * (y2 - y1))
        c1, c2 = min(hi, max(lo, c1)), min(hi, max(lo, c2))
        return (c2, c1) if self.rng.random() < 0.5 else (c1, c2)

    def _mutate(self, x: list) -> None:
        for i, v in enumerate(self.vars):
            if self.rng.random() >= self.pm:
                continue
            if v.discrete:
                k = v.choices.index(x[i])
                if self.rng.random() < 0.8 and len(v.choices) > 1:  # a neighbouring value
                    k = min(len(v.choices) - 1, max(0, k + self.rng.choice((-1, 1))))
                else:
                    k = self.rng.randrange(len(v.choices))
                x[i] = v.choices[k]
            else:
                u, span = self.rng.random(), v.high - v.low
                d = (
                    (2 * u) ** (1 / (self.eta_m + 1)) - 1
                    if u < 0.5
                    else 1 - (2 * (1 - u)) ** (1 / (self.eta_m + 1))
                )
                x[i] = min(v.high, max(v.low, x[i] + d * span))

    def _children(self, a: tuple, b: tuple) -> tuple[tuple, tuple]:
        c1, c2 = list(a), list(b)
        if self.rng.random() < self.pc:
            for i, v in enumerate(self.vars):
                if v.discrete:
                    if self.rng.random() < 0.5:
                        c1[i], c2[i] = c2[i], c1[i]
                else:
                    c1[i], c2[i] = self._sbx(c1[i], c2[i], v)
        self._mutate(c1)
        self._mutate(c2)
        return tuple(c1), tuple(c2)

    def _tournament(self, pop: list[Solution]) -> Solution:
        a, b = self.rng.sample(pop, 2)
        if a.rank != b.rank:
            return a if a.rank < b.rank else b
        return a if a.crowd >= b.crowd else b

    # -------------------------------------------------------------------------- run
    def survive(self, pool: list[Solution]) -> list[Solution]:
        out: list[Solution] = []
        for front in sort_fronts(pool):
            crowding(front)
            if len(out) + len(front) <= self.pop_size:
                out.extend(front)
            else:
                front.sort(key=lambda s: -s.crowd)
                out.extend(front[: self.pop_size - len(out)])
                break
        return out

    def run(
        self,
        generations: int,
        initial: Sequence[tuple] = (),
        on_generation: Callable[[int, list[Solution]], None] | None = None,
    ) -> list[Solution]:
        xs = list(dict.fromkeys(tuple(x) for x in initial))[: self.pop_size]
        while len(xs) < self.pop_size:
            xs.append(self.random_x())
        pop = self.survive(self._evaluate(xs))
        if on_generation:
            on_generation(0, pop)
        for g in range(1, generations + 1):
            kids: list[tuple] = []
            while len(kids) < self.pop_size:
                kids.extend(self._children(self._tournament(pop).x, self._tournament(pop).x))
            pop = self.survive(pop + self._evaluate(kids[: self.pop_size]))
            if on_generation:
                on_generation(g, pop)
        return pop


def pareto(pop: Sequence[Solution]) -> list[Solution]:
    """The feasible, non-dominated solutions, without duplicates."""
    seen, out = set(), []
    for s in pop:
        if s.feasible and s.x not in seen and not any(dominates(o, s) for o in pop):
            seen.add(s.x)
            out.append(s)
    return out


# ------------------------------------------------------------------------- quality
def hypervolume(
    points: Sequence[Sequence[float]], ref: Sequence[float], samples: int = 20000, seed: int = 0
) -> float:
    """Volume dominated by ``points`` up to ``ref`` (all minimised). Exact in two dimensions,
    Monte Carlo (seeded, so repeatable) in more."""
    pts = [p for p in points if all(a < r for a, r in zip(p, ref, strict=True))]
    if not pts:
        return 0.0
    if len(ref) == 2:
        pts.sort()
        vol, best = 0.0, ref[1]
        for x, y in pts:
            if y < best:
                vol += (ref[0] - x) * (best - y)
                best = y
        return vol
    lo = [min(p[i] for p in pts) for i in range(len(ref))]
    box = math.prod(r - low for r, low in zip(ref, lo, strict=True))
    rng = random.Random(seed)
    hit = 0
    for _ in range(samples):
        z = [rng.uniform(low, r) for low, r in zip(lo, ref, strict=True)]
        if any(all(p[i] <= z[i] for i in range(len(z))) for p in pts):
            hit += 1
    return box * hit / samples


def igd(points: Sequence[Sequence[float]], truth: Sequence[Sequence[float]]) -> float:
    """Inverted generational distance: mean distance from the true front to the found one."""
    return sum(min(math.dist(t, p) for p in points) for t in truth) / len(truth)
