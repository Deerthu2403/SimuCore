"""Recursive least squares with forgetting, and the guards that keep it stable.

Estimates theta in  y = phi . theta + noise  one observation at a time:

    e = y - phi . theta                      prediction error (innovation)
    K = P phi / (lambda + phi' P phi)        gain
    theta <- theta + K e
    P <- (P - K phi' P) / lambda             covariance, forgetting old data at rate lambda

Guards against unstable updates:

* **outliers**: an observation whose error is beyond ``gate`` standard deviations of what the
  estimator expects (phi' P phi + noise) is not used. If ``persist`` observations in a row are all
  beyond the gate, the world has probably changed rather than misbehaved: the next one is used,
  with the covariance widened so that the estimate can move.
* **step limit**: no parameter moves by more than ``max_step`` (relative, at least ``floor``)
  in one update.
* **bounds**: parameters stay within physically meaningful limits.
* **covariance**: kept symmetric, its trace capped (forgetting with little excitation would let it
  grow without limit, "covariance wind-up") and its diagonal kept above a floor.
* the noise variance is estimated online from accepted errors.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field


def dot(a, b) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def matvec(m, v) -> list[float]:
    return [dot(row, v) for row in m]


@dataclass
class Update:
    accepted: bool
    reason: str
    error: float  # before the update
    theta_before: list[float]
    theta_after: list[float]


@dataclass
class RLS:
    theta: list[float]
    bounds: list[tuple[float, float]]
    lam: float = 0.98  # forgetting factor: weight of an observation n steps old is lam**n
    p0: float = 100.0  # initial covariance (uncertainty of the start values)
    gate: float = 4.0
    persist: int = 4
    max_step: float = 0.25
    floor: list[float] | None = None  # smallest step allowed per parameter
    trace_max: float = 1e4
    noise: float = 1.0  # variance, estimated online
    P: list[list[float]] = field(default_factory=list)
    rejected_in_a_row: int = 0
    updates: int = 0

    def __post_init__(self) -> None:
        n = len(self.theta)
        if not self.P:
            self.P = [[self.p0 if i == j else 0.0 for j in range(n)] for i in range(n)]
        if self.floor is None:
            self.floor = [1.0] * n

    def predict(self, phi: list[float]) -> float:
        return dot(phi, self.theta)

    def update(self, phi: list[float], y: float) -> Update:
        if not all(math.isfinite(v) for v in (*phi, y)):
            return Update(False, "not a number", math.nan, self.theta[:], self.theta[:])
        before = self.theta[:]
        e = y - dot(phi, self.theta)
        p_phi = matvec(self.P, phi)
        s = dot(phi, p_phi)
        expected = math.sqrt(max(s, 0.0) + self.noise)
        if abs(e) > self.gate * expected and self.updates > 0:
            self.rejected_in_a_row += 1
            if self.rejected_in_a_row < self.persist:
                return Update(
                    False,
                    f"outlier: error {e:.3g} beyond {self.gate:g} sigma ({expected:.3g})",
                    e,
                    before,
                    before,
                )
            # a lasting change: let the estimate move
            self.P = [[v * 10 for v in row] for row in self.P]
            p_phi = matvec(self.P, phi)
            s = dot(phi, p_phi)
            reason = "accepted after repeated large errors: the system changed"
        else:
            reason = "accepted"
        self.rejected_in_a_row = 0
        k = [v / (self.lam + s) for v in p_phi]
        step = [ki * e for ki in k]
        for i, d in enumerate(step):
            lim = max(abs(self.theta[i]) * self.max_step, self.floor[i])
            if abs(d) > lim:
                step[i] = math.copysign(lim, d)
                reason += f"; step of {i} limited"
        theta = [t + d for t, d in zip(self.theta, step, strict=True)]
        for i, (lo, hi) in enumerate(self.bounds):
            if not lo <= theta[i] <= hi:
                theta[i] = min(hi, max(lo, theta[i]))
                reason += f"; {i} held at its bound"
        self.theta = theta
        n = len(theta)
        self.P = [[(self.P[i][j] - k[i] * p_phi[j]) / self.lam for j in range(n)] for i in range(n)]
        self.P = [[(self.P[i][j] + self.P[j][i]) / 2 for j in range(n)] for i in range(n)]
        tr = sum(self.P[i][i] for i in range(n))
        if tr > self.trace_max:
            self.P = [[v * self.trace_max / tr for v in row] for row in self.P]
        for i in range(n):
            self.P[i][i] = max(self.P[i][i], 1e-9)
        self.noise = 0.9 * self.noise + 0.1 * e * e if self.updates else max(e * e, 1e-6)
        self.updates += 1
        return Update(True, reason, e, before, self.theta[:])

    def view(self) -> dict:
        return {
            "theta": self.theta,
            "P": self.P,
            "noise": self.noise,
            "updates": self.updates,
            "rejected_in_a_row": self.rejected_in_a_row,
            "lam": self.lam,
            "bounds": self.bounds,
        }

    @classmethod
    def from_view(cls, v: dict, **kw) -> RLS:
        r = cls(
            theta=list(v["theta"]),
            bounds=[tuple(b) for b in v["bounds"]],
            lam=v["lam"],
            P=[list(row) for row in v["P"]],
            noise=v["noise"],
            **kw,
        )
        r.updates, r.rejected_in_a_row = v["updates"], v["rejected_in_a_row"]
        return r
