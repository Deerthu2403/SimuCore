"""The virtual state a what-if simulation works on: a copy of the infrastructure, never the real
one.

It is built from the digital twin (structure, dependency map and the measurements of the moment)
and then belongs to the simulation alone. Nothing in this package writes to the twin or to the bank.

What is taken from where:

=========================  ===============================================================
slots, queue               ``max_concurrency`` of the dependency map; the waiting queue holds as
                           many requests as there are slots, for at most 1 s (as the services do)
timeouts, modes            the dependency map
calls per request          measured calls per second on a link / measured requests of the caller
external requests          a service's requests minus the calls it receives from other services
own processing time        measured mean latency minus the time spent in its calls, refined by
                           ``calibrate`` until the simulated latency matches the measured one
CPU per request            measured CPU (one core = 100 %) / measured requests
memory                     measured memory and the 256 MB budget of a service process
=========================  ===============================================================

Where a value is missing (a quiet service, no measurements yet) the dependency map's
``baseline_latency_ms`` and plain defaults are used, and ``notes`` says so.
"""

from __future__ import annotations

import copy
import math
import os
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.digital_twin.state import DigitalTwin

QUEUE_TIMEOUT_S = 1.0  # bankcommon.app.QUEUE_TIMEOUT_S
MEM_LIMIT_MB = 256.0  # the budget of a service process (docs/09)
BREAKER_THRESHOLD, BREAKER_COOLDOWN_S = 5, 3.0  # bankcommon.client.CircuitBreaker
# The bank runs as processes on the machine the stack runs on; a container sees its cores.
DEFAULT_CORES = os.cpu_count() or 8


@dataclass
class ServiceSpec:
    id: str
    name: str  # service name, e.g. "payment"
    title: str
    slots: int  # concurrent requests per replica
    replicas: int = 1
    hosts: list[str] = field(default_factory=list)  # one per replica
    own_ms: float = 10.0  # mean processing time of its own, without its calls
    own_sigma: float = 0.6  # log-normal shape of the own time
    cpu_ms: float = 1.0  # CPU time per request (one core)
    cpu_share: float = 1.0  # share of a core each replica is given (a vCPU allocation, <= 1)
    own_ms_per_rps: float = 0.0  # own time grows with the load: ms more per request/s arriving
    idle_cpu_pct: float = 0.0  # CPU a replica uses without requests (metrics, health checks)
    criticality: int = 3  # 1-5, from the dependency map
    mem_mb: float = 60.0
    mem_limit_mb: float = MEM_LIMIT_MB
    queue_timeout_s: float = QUEUE_TIMEOUT_S
    queue_cap: int | None = None  # None: as many as slots (bankcommon); set for theory checks
    own_dist: str = "lognormal"  # lognormal | exponential | fixed
    # what was measured, kept for calibration and comparison
    measured: dict = field(default_factory=dict)

    @property
    def queue_limit(self) -> int:
        # bankcommon: "waiting >= max_concurrency" is rejected
        return self.slots if self.queue_cap is None else self.queue_cap


@dataclass
class EdgeSpec:
    source: str
    target: str
    mode: str  # required | degradable | best_effort
    timeout_s: float
    calls: float  # calls per request of the source
    measured_ms: float | None = None
    asynchronous: bool = False  # made after the answer, without holding a worker slot

    @property
    def id(self) -> str:
        return f"{self.source}->{self.target}"


@dataclass
class HostSpec:
    id: str
    name: str
    cores: int
    virtual: bool = False  # added by a scenario, does not exist


@dataclass
class VirtualState:
    services: dict[str, ServiceSpec]
    edges: list[EdgeSpec]
    hosts: dict[str, HostSpec]
    ingress: dict[str, float]  # external requests per second per service id
    refused_s: float = 0.5  # how long a call to a crashed service takes to fail
    source: str = "defaults"  # twin | defaults
    taken_at: str | None = None
    notes: list[str] = field(default_factory=list)
    calibration: dict = field(default_factory=dict)

    def copy(self) -> VirtualState:
        return copy.deepcopy(self)

    def out(self, sid: str) -> list[EdgeSpec]:
        return [e for e in self.edges if e.source == sid]

    def view(self) -> dict:
        return {
            "services": {k: asdict(v) for k, v in self.services.items()},
            "edges": [asdict(e) for e in self.edges],
            "hosts": {k: asdict(v) for k, v in self.hosts.items()},
            "ingress": self.ingress,
            "refused_s": self.refused_s,
            "source": self.source,
            "taken_at": self.taken_at,
            "notes": self.notes,
            "calibration": self.calibration,
        }

    @classmethod
    def from_view(cls, v: dict) -> VirtualState:
        return cls(
            services={k: ServiceSpec(**s) for k, s in v["services"].items()},
            edges=[EdgeSpec(**e) for e in v["edges"]],
            hosts={k: HostSpec(**h) for k, h in v["hosts"].items()},
            ingress=dict(v["ingress"]),
            refused_s=v["refused_s"],
            source=v["source"],
            taken_at=v.get("taken_at"),
            notes=list(v.get("notes", [])),
            calibration=dict(v.get("calibration", {})),
        )


def _num(x) -> float | None:
    return float(x) if isinstance(x, int | float) and math.isfinite(x) else None


def from_map(dependency_map: dict, rps: float = 10.0) -> VirtualState:
    """Without measurements: the declared structure and plain assumptions."""
    services = dependency_map["services"]
    ids = {n: s["node_id"] for n, s in services.items()}
    host = HostSpec("server-bank-host", "Bank host", DEFAULT_CORES)
    out = {
        ids[n]: ServiceSpec(
            ids[n],
            n,
            s["title"],
            s["max_concurrency"],
            1,
            [host.id],
            own_ms=max(2.0, s["baseline_latency_ms"] * 0.4),
            cpu_ms=2.0,
            criticality=s["criticality"],
        )
        for n, s in services.items()
    }
    edges = [
        EdgeSpec(
            ids[d["source"]],
            ids[d["target"]],
            d["mode"],
            d["timeout_ms"] / 1000,
            calls=min(1.0, d["weight"]),
        )
        for d in dependency_map["dependencies"]
    ]
    entry = [ids[n] for n in ("authentication", "customer", "account", "transaction") if n in ids]
    ingress = {sid: rps / len(entry) for sid in entry}
    return VirtualState(
        out,
        edges,
        {host.id: host},
        ingress,
        notes=[
            "no measurements: processing times are guesses from the "
            "dependency map's baseline latency"
        ],
    )


def from_twin(
    twin: DigitalTwin,
    cores: int = DEFAULT_CORES,
    metrics: dict | None = None,
    link_metrics: dict | None = None,
) -> VirtualState:
    """The twin's structure and measurements, as a virtual state of its own.

    ``metrics`` / ``link_metrics``: measurements averaged over a while (``average``); without them
    the twin's values of this moment (each a 10 s window) are used.
    """
    comp_m = metrics if metrics is not None else {c: s.metrics for c, s in twin.components.items()}
    link_m = (
        link_metrics if link_metrics is not None else {k: s.metrics for k, s in twin.links.items()}
    )
    m = twin.dependency_map
    bp = twin.blueprint
    services = m["services"]
    ids = {n: s["node_id"] for n, s in services.items()}
    notes: list[str] = []
    hosts: dict[str, HostSpec] = {}
    for c in bp.components.values():
        if c.type.value == "server":
            hosts[c.id] = HostSpec(c.id, c.name, int(c.attributes.get("cores") or cores))
    out: dict[str, ServiceSpec] = {}
    for n, s in services.items():
        sid = ids[n]
        met = comp_m.get(sid, {})
        host = next(
            (k.target for k in bp.outgoing.get(sid, []) if k.kind.value == "hosted_on"), None
        )
        if host is None:
            host = next(iter(hosts), "server-bank-host")
            hosts.setdefault(host, HostSpec(host, "Bank host", cores))
        rps = _num(met.get("rps")) or 0.0
        cpu = _num(met.get("cpu_pct"))
        mem = _num(met.get("mem_bytes"))
        mem_pct = _num(met.get("mem_pct"))
        limit = mem / 1048576 / (mem_pct / 100) if mem and mem_pct else MEM_LIMIT_MB
        out[sid] = ServiceSpec(
            sid,
            n,
            s["title"],
            s["max_concurrency"],
            1,
            [host],
            criticality=s["criticality"],
            cpu_ms=min(50.0, (cpu / 100 / rps * 1000) if cpu is not None and rps > 0.2 else 2.0),
            mem_mb=mem / 1048576 if mem else 60.0,
            mem_limit_mb=round(limit),
            measured={
                k: _num(met.get(k))
                for k in (
                    "rps",
                    "latency_ms",
                    "latency_mean_ms",
                    "error_rate",
                    "cpu_pct",
                    "mem_pct",
                    "queue_length",
                    "in_flight",
                )
            },
        )
    edges: list[EdgeSpec] = []
    for d in m["dependencies"]:
        src, dst = ids[d["source"]], ids[d["target"]]
        met = link_m.get(f"{src}->{dst}", {})
        rps = out[src].measured.get("rps") or 0.0
        cps = _num(met.get("calls_per_s"))
        if cps is not None and rps > 0.2:
            calls = cps / rps
        else:
            calls = min(1.0, d["weight"])
            notes.append(
                f"{src} -> {dst}: no traffic measured, {calls:g} calls per request assumed"
            )
        edges.append(
            EdgeSpec(
                src,
                dst,
                d["mode"],
                d["timeout_ms"] / 1000,
                round(calls, 4),
                _num(met.get("latency_ms")),
            )
        )
    # requests that come from outside = requests - calls received from other services
    ingress: dict[str, float] = {}
    for sid, s in out.items():
        inner = sum(
            e.calls * (out[e.source].measured.get("rps") or 0.0) for e in edges if e.target == sid
        )
        ext = (s.measured.get("rps") or 0.0) - inner
        if ext > 0.05:
            ingress[sid] = round(ext, 3)
    # own time: what the latency leaves after the calls (refined later by calibrate)
    for sid, s in out.items():
        mean = s.measured.get("latency_mean_ms")
        if mean is None or (s.measured.get("rps") or 0) < 0.2:
            s.own_ms = max(2.0, services[s.name]["baseline_latency_ms"] * 0.4)
            notes.append(f"{s.title}: too little traffic, processing time from the dependency map")
            continue
        mine = out_edges(edges, sid)
        spent = sum(e.calls * (e.measured_ms or 0.0) for e in mine)
        best = [e for e in mine if e.mode == "best_effort"]
        if best and spent > mean:
            # the answer comes before these calls could have been made: they run afterwards
            for e in best:
                e.asynchronous = True
            spent -= sum(e.calls * (e.measured_ms or 0.0) for e in best)
            notes.append(f"{s.title}: its best-effort calls take longer than its whole answer, "
                         "so they are made after it (asynchronously)")
        s.own_ms = round(max(0.2, mean - spent), 2)
    deployments = {
        c.attributes.get("deployment")
        for c in bp.components.values()
        if c.type.value == "microservice"
    }
    refused = 0.5 if "process" in deployments else 0.002
    if not ingress:
        notes.append("no external requests measured: start a workload before simulating")
    return VirtualState(
        out,
        edges,
        hosts,
        ingress,
        refused_s=refused,
        source="twin",
        taken_at=twin.last_observed_at.isoformat() if twin.last_observed_at else None,
        notes=notes,
    )


def out_edges(edges: list[EdgeSpec], sid: str) -> list[EdgeSpec]:
    return [e for e in edges if e.source == sid]


def snapshot(twin: DigitalTwin) -> tuple[dict, dict]:
    """The measurements of this moment, to be averaged."""
    return (
        {c: dict(s.metrics) for c, s in twin.components.items()},
        {k: dict(s.metrics) for k, s in twin.links.items()},
    )


def average(samples: list[dict]) -> dict:
    """Per object and metric, the mean over the samples that have it."""
    out: dict[str, dict] = {}
    for sample in samples:
        for oid, met in sample.items():
            for k, v in met.items():
                if isinstance(v, int | float) and math.isfinite(v):
                    out.setdefault(oid, {}).setdefault(k, []).append(float(v))
    return {oid: {k: sum(v) / len(v) for k, v in met.items()} for oid, met in out.items()}
