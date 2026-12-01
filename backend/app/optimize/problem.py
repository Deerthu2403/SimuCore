"""The bank's configuration as an optimisation problem, evaluated with the what-if simulation.

Decision variables, per banking service: replicas, worker slots, vCPU share per replica, memory
per replica; and the number of servers the replicas are spread over.

Objectives (all minimised; each computed by simulating the configuration):

1. ``latency_ms``     customers' p95 latency at peak load
2. ``cost``           monthly cost of the allocation (illustrative price list below)
3. ``utilization``    mean CPU and memory utilisation of the allocated resources at peak
4. ``failure_risk``   share of customer requests that fail when one replica of a critical
                      service crashes, averaged over the critical services (one crash at a time)
5. ``unavailability`` 1 - share of successful customer requests at normal and peak load
                      (maximising availability)

Constraints: the vCPUs and memory placed on each server must fit it (with headroom for the
operating system), the cost must stay within the budget, and the availability at normal and peak
load must reach a minimum. The Database Service keeps one replica: it owns one SQLite file and
cannot be scaled out by copying it.

Nothing here touches the bank. A configuration is a list of what-if changes, applied to a copy.
"""

from __future__ import annotations

import os
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field

from app.optimize.nsga2 import Var
from app.whatif.engine import simulate
from app.whatif.scenarios import Scenario
from app.whatif.state import VirtualState

REPLICAS = (1, 2, 3)
SLOTS = (8, 16, 32, 48, 64, 96, 128)
CPU = (0.25, 0.5, 0.75, 1.0)  # share of a core per replica
MEMORY = (128, 256, 512, 1024)  # MB per replica
SERVERS = (1, 2, 3, 4)
UNSCALABLE = ("database",)  # services that cannot have more than one replica

#: Illustrative prices (USD per month), of the order of on-demand cloud prices. Not a quote.
PRICES = {"vcpu_month": 25.0, "gb_month": 3.4, "server_month": 70.0}
OBJECTIVES = ("latency_ms", "cost", "utilization", "failure_risk", "unavailability")
LABELS = {
    "latency_ms": "p95 latency at peak (ms)",
    "cost": "cost (USD/month)",
    "utilization": "CPU and memory utilisation",
    "failure_risk": "requests lost when a replica fails",
    "unavailability": "requests that fail at normal and peak load",
}


@dataclass
class Settings:
    peak_factor: float = 3.0  # peak load as a multiple of the measured load
    duration_s: float = 40.0  # simulated seconds per scenario
    max_cost: float = 2500.0  # USD per month
    min_availability: float = 0.99
    server_cores: int = 0  # 0: as the bank's host (from the virtual state)
    server_memory_mb: int = 32768
    headroom: float = 0.8  # share of a server's cores and memory that may be allocated
    seed: int = 31

    def view(self) -> dict:
        return dict(self.__dict__)


@dataclass
class Config:
    """A candidate: per service (replicas, slots, cpu, memory) and the number of servers."""

    services: dict[str, dict]
    servers: int

    def view(self) -> dict:
        return {"services": self.services, "servers": self.servers}


@dataclass
class Problem:
    state: VirtualState
    settings: Settings = field(default_factory=Settings)

    def __post_init__(self) -> None:
        if not self.settings.server_cores:
            self.settings.server_cores = max(h.cores for h in self.state.hosts.values())
        self.ids = sorted(self.state.services)
        self.vars: list[Var] = []
        for sid in self.ids:
            fixed = self.state.services[sid].name in UNSCALABLE
            self.vars += [
                Var(f"{sid}.replicas", (1,) if fixed else REPLICAS),
                Var(f"{sid}.slots", SLOTS),
                Var(f"{sid}.cpu", CPU),
                Var(f"{sid}.memory", MEMORY),
            ]
        self.vars.append(Var("servers", SERVERS))

    # ------------------------------------------------------------------ encoding
    def decode(self, x: tuple) -> Config:
        svc = {}
        for i, sid in enumerate(self.ids):
            r, s, c, m = x[4 * i : 4 * i + 4]
            svc[sid] = {"replicas": r, "slots": s, "cpu": c, "memory": m}
        return Config(svc, x[-1])

    def encode(self, cfg: Config) -> tuple:
        out: list = []
        for sid in self.ids:
            s = cfg.services[sid]
            out += [s["replicas"], s["slots"], s["cpu"], s["memory"]]
        return (*out, cfg.servers)

    def current(self) -> Config:
        """The configuration of the bank now: as the virtual state has it, snapped to the grid."""
        snap = lambda v, grid: min(grid, key=lambda g: abs(g - v))  # noqa: E731
        svc = {
            sid: {
                "replicas": s.replicas,
                "slots": snap(s.slots, SLOTS),
                "cpu": snap(s.cpu_share, CPU),
                "memory": snap(s.mem_limit_mb, MEMORY),
            }
            for sid, s in ((sid, self.state.services[sid]) for sid in self.ids)
        }
        return Config(svc, 1)

    # --------------------------------------------------------------- placement
    def placement(self, cfg: Config) -> dict[str, list[int]]:
        """Which server each replica runs on: spread, the first replica of each on server 0."""
        out: dict[str, list[int]] = {}
        n = 0  # extra replicas placed so far, to spread them evenly
        for sid in self.ids:
            hosts = [0]
            for _ in range(cfg.services[sid]["replicas"] - 1):
                hosts.append(0 if cfg.servers == 1 else 1 + n % (cfg.servers - 1))
                n += 1
            out[sid] = hosts
        return out

    def changes(self, cfg: Config) -> list[dict]:
        """The configuration as what-if changes: resources first, then the added servers."""
        place = self.placement(cfg)
        out: list[dict] = []
        for sid in self.ids:
            s = cfg.services[sid]
            out.append(
                {
                    "type": "resource_change",
                    "service": sid,
                    "slots": s["slots"],
                    "cpu_share": s["cpu"],
                    "mem_limit_mb": s["memory"],
                    "replicas": max(1, place[sid].count(0)),
                }
            )
        for k in range(1, cfg.servers):
            on = [sid for sid in self.ids for h in place[sid] if h == k]
            if on:
                out.append(
                    {
                        "type": "add_server",
                        "name": f"Server {k + 1}",
                        "cores": self.settings.server_cores,
                        "services": on,
                    }
                )
        return out

    # -------------------------------------------------------------------- cost
    def cost(self, cfg: Config) -> float:
        p = PRICES
        vcpu = sum(s["replicas"] * s["cpu"] for s in cfg.services.values())
        gb = sum(s["replicas"] * s["memory"] for s in cfg.services.values()) / 1024
        return round(
            vcpu * p["vcpu_month"] + gb * p["gb_month"] + cfg.servers * p["server_month"], 2
        )

    def violation(self, cfg: Config) -> dict[str, float]:
        """How far a configuration is outside each constraint (0 = inside). Normalised."""
        st = self.settings
        place = self.placement(cfg)
        cores = [0.0] * cfg.servers
        mem = [0.0] * cfg.servers
        for sid, hosts in place.items():
            for h in hosts:
                cores[h] += cfg.services[sid]["cpu"]
                mem[h] += cfg.services[sid]["memory"]
        cap_c, cap_m = st.server_cores * st.headroom, st.server_memory_mb * st.headroom
        return {
            "server_cpu": sum(max(0.0, c - cap_c) for c in cores) / cap_c,
            "server_memory": sum(max(0.0, m - cap_m) for m in mem) / cap_m,
            "budget": max(0.0, self.cost(cfg) - st.max_cost) / st.max_cost,
        }

    # ---------------------------------------------------------------- scenarios
    def scenarios(self) -> list[tuple[str, list[dict]]]:
        st = self.settings
        out = [("normal", []), ("peak", [{"type": "load_increase", "factor": st.peak_factor}])]
        for sid in self.critical():
            out.append(
                (
                    f"failure:{sid}",
                    [{"type": "service_failure", "service": sid, "at_s": 5, "replica": 0}],
                )
            )
        return out

    def critical(self) -> list[str]:
        """Services whose single failure is tried: critical (4-5 of 5) and scalable."""
        return [
            sid
            for sid in self.ids
            if self.state.services[sid].name not in UNSCALABLE
            and self.state.services[sid].criticality >= 4
        ]


# -------------------------------------------------------------------- evaluation
def evaluate_one(state_view: dict, settings_view: dict, ids: list[str], x: tuple) -> tuple:
    """One configuration: simulate it in each scenario. A module function, so that it can run
    in another process."""
    st = VirtualState.from_view(state_view)
    p = Problem(st, Settings(**settings_view))
    p.ids = ids
    cfg = p.decode(x)
    base = p.changes(cfg)
    runs = {}
    for name, extra in p.scenarios():
        sc = Scenario(
            name=name,
            changes=base + extra,
            duration_s=p.settings.duration_s,
            warmup_s=5,
            seed=p.settings.seed,
            bucket_s=5,
        )
        runs[name] = simulate(st, sc)["summary"]
    peak, normal = runs["peak"], runs["normal"]
    fails = [r for k, r in runs.items() if k.startswith("failure:")]
    ok = [r["entry"]["success_rate"] or 0.0 for r in (normal, peak)]
    util = []
    for sid, s in peak["services"].items():
        if s["rps"] < 0.5:
            continue
        alloc = cfg.services[sid]["cpu"] * cfg.services[sid]["replicas"]
        util.append((min(1.0, s["cpu_pct"] / 100 / alloc) + s["mem_pct"] / 100) / 2)
    objectives = (
        peak["entry"]["latency_ms"] or 1e4,
        p.cost(cfg),
        sum(util) / len(util) if util else 0.0,
        sum(1 - (r["entry"]["success_rate"] or 0.0) for r in fails) / max(1, len(fails)),
        1 - sum(ok) / len(ok),
    )
    viol = p.violation(cfg)
    viol["availability"] = max(0.0, p.settings.min_availability - min(ok))
    detail = {
        "scenarios": {
            k: {
                "entry": {
                    kk: v["entry"][kk] for kk in ("success_rate", "latency_ms", "throughput_per_s")
                },
                "services": {
                    sid: {
                        kk: s[kk]
                        for kk in (
                            "latency_ms",
                            "error_rate",
                            "utilization",
                            "cpu_pct",
                            "mem_pct",
                            "status",
                        )
                        if kk in s
                    }
                    for sid, s in v["services"].items()
                },
            }
            for k, v in runs.items()
        },
        "violation": viol,
    }
    return objectives, sum(viol.values()), detail


class Evaluator:
    """Evaluates batches, in parallel processes when there is more than one core."""

    def __init__(self, problem: Problem, workers: int | None = None) -> None:
        self.p = problem
        self.workers = workers if workers is not None else max(1, min(8, (os.cpu_count() or 2) - 1))
        self._pool: ProcessPoolExecutor | None = None

    def __call__(self, xs: list[tuple]) -> list[tuple]:
        args = (self.p.state.view(), self.p.settings.view(), self.p.ids)
        if self.workers <= 1 or len(xs) <= 8:  # a pool is not worth starting for a few
            return [evaluate_one(*args, x) for x in xs]
        if self._pool is None:
            self._pool = ProcessPoolExecutor(self.workers)
        return list(self._pool.map(evaluate_one, *zip(*[(*args, x) for x in xs], strict=True)))

    def close(self) -> None:
        if self._pool:
            self._pool.shutdown(cancel_futures=True)
            self._pool = None
