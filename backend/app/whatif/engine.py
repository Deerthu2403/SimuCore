"""Discrete-event simulation of the bank (SimPy), on a virtual state.

Every request is a SimPy process and goes through what the real services do with it:

* **admission** (bankcommon.app): a crashed replica refuses the connection; one in downtime or
  with its memory exhausted answers 503 at once; when as many requests wait as there are slots the
  request is rejected; otherwise it waits for a slot, for at most ``queue_timeout_s``.
* **work**: injected latency (inside the slot, as the fault engine does), its own processing time
  (log-normal), of which ``cpu_ms`` needs the CPU. A Python process has one interpreter lock, so
  each replica has a CPU of one core, shared in 5 ms slices with everything else that needs it,
  and the replicas on a server share its cores.
* **calls** (bankcommon.client): for each dependency the number of calls per request; each call
  passes the caller's circuit breaker (5 failures open it for 3 s, then one probe), the network
  (congestion adds delay and lost packets cost retransmissions) and the callee's admission. A call
  that takes longer than the dependency's timeout fails for the caller while the callee keeps
  working on it. A failed *required* call fails the request; degradable and best-effort ones do not.

Measured like the monitoring measures the bank: requests per second, 5xx share, latency around
every request that reached a live replica (rejections included), busy slots, waiting requests,
CPU (one core = 100 %), memory; per link calls, failures and the mean duration of calls made.
"""

from __future__ import annotations

import math
import random
import time
from collections import defaultdict
from dataclasses import dataclass, field

import simpy

from app.whatif.scenarios import (
    AddServer,
    CpuOverload,
    DatabaseSlowdown,
    LoadIncrease,
    MemoryExhaustion,
    NetworkCongestion,
    ResourceChange,
    Scenario,
    ServiceFailure,
    ServiceLatency,
    ServiceRecovery,
)
from app.whatif.state import (
    BREAKER_COOLDOWN_S,
    BREAKER_THRESHOLD,
    HostSpec,
    ServiceSpec,
    VirtualState,
)

QUANTUM = 0.005  # the interpreter's switch interval
RESUME_S = 0.0002  # CPU an awaiting request needs to continue
# How often the event loop must win the interpreter back, counted from the code's await points
# (not fitted to measurements): an outgoing HTTP call (httpx: send, wait, receive, wake-ups) and an
# incoming request (receive, dispatch, send). They cost time only when other threads compete for
# the interpreter (a CPU fault); then each hand-over waits behind them.
CALL_HANDOVERS = 8
REQUEST_HANDOVERS = 6
REJECT_S = 0.0002  # measured: a request turned away at admission
RETRANSMIT_S = 0.3  # a lost packet costs about one retransmission timeout
MAX_EVENTS = 6_000_000  # a bound on the work one run may do

STRUCTURAL = (AddServer, ResourceChange)


class TooLarge(RuntimeError):
    pass


# ------------------------------------------------------------------------------- pieces
class Breaker:
    def __init__(self, env: simpy.Environment) -> None:
        self.env = env
        self.failures = 0
        self.opened: float | None = None
        self.probing = False

    def allow(self) -> bool:
        if self.opened is None:
            return True
        if self.env.now - self.opened >= BREAKER_COOLDOWN_S and not self.probing:
            self.probing = True
            return True
        return False

    def success(self) -> None:
        self.failures, self.opened, self.probing = 0, None, False

    def failure(self) -> None:
        self.failures += 1
        if self.probing or self.failures >= BREAKER_THRESHOLD:
            self.opened = self.env.now
        self.probing = False

    @property
    def state(self) -> int:  # 0 closed, 1 half open, 2 open
        if self.opened is None:
            return 0
        return 1 if self.env.now - self.opened >= BREAKER_COOLDOWN_S else 2


class Host:
    def __init__(self, env: simpy.Environment, spec: HostSpec) -> None:
        self.spec = spec
        self.cores = simpy.Resource(env, capacity=spec.cores)
        self.processes = 0

    @property
    def contended(self) -> bool:  # a process never uses more than one core
        return self.processes > self.spec.cores


class Replica:
    def __init__(self, env: simpy.Environment, svc: ServiceSpec, host: Host, index: int) -> None:
        self.index = index
        self.host = host
        self.slots = simpy.Resource(env, capacity=svc.slots)
        self.cpu = simpy.Resource(env, capacity=1)
        self.share = max(0.05, min(1.0, svc.cpu_share))
        self.waiting = 0
        self.state = "up"  # up | crashed | starting | downtime
        self.latency: tuple[float, float] | None = None  # ms, jitter
        self.mem_extra = 0.0
        self.burners = 0
        self.cpu_busy = 0.0  # seconds, current bucket
        self.breakers: dict[str, Breaker] = {}


@dataclass
class Bucket:
    n: int = 0
    errors: int = 0
    lat: list[float] = field(default_factory=list)
    rejected: dict[str, int] = field(default_factory=lambda: defaultdict(int))


@dataclass
class LinkBucket:
    attempts: int = 0
    failures: int = 0
    lat_sum: float = 0.0
    made: int = 0


def pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    return s[min(len(s) - 1, max(0, math.ceil(q * len(s)) - 1))]


# ------------------------------------------------------------------------------ the model
class Simulation:
    def __init__(self, state: VirtualState, scenario: Scenario) -> None:
        self.state = apply_structure(state, scenario)
        self.sc = scenario
        self.env = simpy.Environment()
        self.hosts = {h: Host(self.env, s) for h, s in self.state.hosts.items()}
        self.svc = self.state.services
        self.reps: dict[str, list[Replica]] = {}
        for sid, s in self.svc.items():
            reps = []
            for i in range(s.replicas):
                host = self.hosts[s.hosts[i] if i < len(s.hosts) else s.hosts[0]]
                host.processes += 1
                reps.append(Replica(self.env, s, host, i))
            self.reps[sid] = reps
        self.out = {sid: self.state.out(sid) for sid in self.svc}
        for sid, reps in self.reps.items():
            for r in reps:
                r.breakers = {e.target: Breaker(self.env) for e in self.out[sid]}
        self.rr: dict[str, int] = defaultdict(int)
        self.rng = {
            k: random.Random(f"{scenario.seed}:{k}") for k in ("work", "calls", "net", "jitter")
        }
        self.load: list[LoadIncrease] = [c for c in scenario.changes if isinstance(c, LoadIncrease)]
        self.net: list[NetworkCongestion] = [
            c for c in scenario.changes if isinstance(c, NetworkCongestion)
        ]
        nb = int(math.ceil(scenario.duration_s / scenario.bucket_s))
        self.nb = nb
        self.svc_b = {sid: [Bucket() for _ in range(nb)] for sid in self.svc}
        self.link_b = {e.id: [LinkBucket() for _ in range(nb)] for e in self.state.edges}
        self.entry_b = {sid: [Bucket() for _ in range(nb)] for sid in self.state.ingress}
        self.samples = {sid: defaultdict(lambda: [0.0] * nb) for sid in self.svc}
        self.sample_n = [0] * nb
        self.breaker_b = {e.id: [0] * nb for e in self.state.edges}
        self.arrived = {sid: [0] * nb for sid in self.svc}

    # ---------------------------------------------------------------------- helpers
    def bucket(self) -> int:
        return min(self.nb - 1, int(self.env.now / self.sc.bucket_s))

    def factor(self, sid: str, t: float) -> float:
        f = 1.0
        for c in self.load:
            if c.service not in (None, sid) or t < c.at_s:
                continue
            ramp = 1.0 if c.ramp_s <= 0 else min(1.0, (t - c.at_s) / c.ramp_s)
            f *= 1 + (c.factor - 1) * ramp
        return f

    def congestion(self, link: str) -> tuple[float, float]:
        t = self.env.now
        delay = loss = 0.0
        for c in self.net:
            if (
                c.link not in (None, link)
                or t < c.at_s
                or (c.until_s is not None and t >= c.until_s)
            ):
                continue
            delay += c.latency_ms / 1000
            loss = 1 - (1 - loss) * (1 - c.loss)
        return delay, loss

    def pick(self, sid: str) -> Replica | None:
        reps = [r for r in self.reps[sid] if r.state not in ("crashed", "starting")]
        if not reps:
            return None
        self.rr[sid] += 1
        return reps[self.rr[sid] % len(reps)]

    def cpu(self, rep: Replica, seconds: float):
        left = seconds
        while left > 1e-12:
            q = min(QUANTUM, left)
            with rep.cpu.request() as g:
                yield g
                # a smaller vCPU allocation stretches the same work over more time
                wall = q / rep.share
                if rep.host.contended:
                    with rep.host.cores.request() as h:
                        yield h
                        yield self.env.timeout(wall)
                else:
                    yield self.env.timeout(wall)
            rep.cpu_busy += q
            left -= q

    def own_time(self, s: ServiceSpec) -> float:
        ms = s.own_ms + s.own_ms_per_rps * self.recent_rps(s.id)
        mean = max(ms, 0.05) / 1000
        if s.own_dist == "exponential":
            return self.rng["work"].expovariate(1 / mean)
        if s.own_dist == "fixed":
            return mean
        mu = math.log(mean) - s.own_sigma**2 / 2
        return self.rng["work"].lognormvariate(mu, s.own_sigma)

    def recent_rps(self, sid: str) -> float:
        """Requests per second that reached the service in the last full bucket."""
        b = self.bucket()
        if b == 0:
            return self.arrived[sid][0] / max(self.env.now, 0.5)
        return self.arrived[sid][b - 1] / self.sc.bucket_s

    def count(self, calls: float) -> int:
        whole = int(calls)
        return whole + (1 if self.rng["calls"].random() < calls - whole else 0)

    # ------------------------------------------------------------------------ request
    def serve(self, sid: str):
        """One request at a service. Returns (ok, reason); records what monitoring would see."""
        s, env = self.svc[sid], self.env
        rep = self.pick(sid)
        if rep is None:
            yield env.timeout(self.state.refused_s)
            return False, "unreachable"
        start, b = env.now, self.bucket()
        self.arrived[sid][b] += 1

        def done(ok: bool, reason: str):
            bk = self.svc_b[sid][b]
            bk.n += 1
            bk.lat.append(env.now - start)
            if not ok:
                bk.errors += 1
                bk.rejected[reason] += 1
            return ok, reason

        if rep.state == "downtime":
            yield env.timeout(REJECT_S)
            return done(False, "down")
        if s.mem_mb + rep.mem_extra >= 0.95 * s.mem_limit_mb:
            yield env.timeout(REJECT_S)
            return done(False, "memory")
        if rep.waiting >= s.queue_limit:
            yield env.timeout(REJECT_S)
            return done(False, "queue_full")
        rep.waiting += 1
        req = rep.slots.request()
        yield req | env.timeout(s.queue_timeout_s)
        rep.waiting -= 1
        if not req.triggered:
            req.cancel()
            return done(False, "no_slot")
        try:
            if rep.burners:
                yield from self.handovers(rep, REQUEST_HANDOVERS)
            if rep.latency:
                ms, j = rep.latency
                yield env.timeout(ms * self.rng["jitter"].uniform(1 - j, 1 + j) / 1000)
            own = self.own_time(s)
            cpu = min(s.cpu_ms / 1000, own)
            yield from self.cpu(rep, cpu)
            io = own - cpu
            yield env.timeout(io / 2)
            later = []
            for e in self.out[sid]:
                if e.asynchronous:
                    later.append(e)
                    continue
                for _ in range(self.count(e.calls)):
                    ok = yield from self.call(rep, e)
                    if not ok and e.mode == "required":
                        return done(False, "dependency")
            yield env.timeout(io / 2)
            for e in later:
                env.process(self.afterwards(rep, e))
            return done(True, "ok")
        finally:
            rep.slots.release(req)

    def attempt(self, rep: Replica, e, delay: float):
        """One call as the caller experiences it, all within its timeout: the network, the
        callee, and reading the answer, which needs the caller's interpreter."""
        try:
            if delay:
                yield self.env.timeout(delay / 2)
            ok, _ = yield self.env.process(self.serve(e.target))
            if ok and delay:
                yield self.env.timeout(delay / 2)
            if rep.burners:
                yield from self.handovers(rep, CALL_HANDOVERS)
            return ok
        except simpy.Interrupt:
            return False

    def handovers(self, rep: Replica, n: int):
        for _ in range(n):
            yield from self.cpu(rep, RESUME_S)

    def afterwards(self, rep: Replica, e):
        """Asynchronous calls: made after the answer, outside the worker slot."""
        for _ in range(self.count(e.calls)):
            yield from self.call(rep, e)

    def call(self, rep: Replica, e):
        env = self.env
        lb = self.link_b[e.id][self.bucket()]
        lb.attempts += 1
        br = rep.breakers[e.target]
        if not br.allow():
            lb.failures += 1
            return False
        start = env.now
        delay, loss = self.congestion(e.id)
        while loss and self.rng["net"].random() < loss:
            delay += RETRANSMIT_S
        attempt = env.process(self.attempt(rep, e, delay))
        timer = env.timeout(e.timeout_s)
        yield attempt | timer
        if attempt.triggered:
            ok = attempt.value
        else:
            ok = False  # the caller gives up; the callee keeps working on it
            attempt.interrupt()
        lb.made += 1
        lb.lat_sum += env.now - start
        if ok:
            br.success()
        else:
            br.failure()
            lb.failures += 1
        return ok

    def client(self, sid: str):
        start, b = self.env.now, self.bucket()
        ok, _ = yield from self.serve(sid)
        bk = self.entry_b[sid][b]
        bk.n += 1
        bk.lat.append(self.env.now - start)
        if not ok:
            bk.errors += 1

    # ------------------------------------------------------------------- processes
    def arrivals(self, sid: str, base: float):
        rng = random.Random(f"{self.sc.seed}:arrivals:{sid}")
        top = base * max(
            [1.0] + [max(1.0, c.factor) for c in self.load if c.service in (None, sid)]
        )
        if top <= 0:
            return
        while True:
            yield self.env.timeout(rng.expovariate(top))
            if rng.random() * top <= base * self.factor(sid, self.env.now):
                self.env.process(self.client(sid))

    def burner(self, rep: Replica, duty: float, until: float | None):
        rep.burners += 1
        try:
            while until is None or self.env.now < until:
                yield from self.cpu(rep, 0.1 * duty)
                if duty < 1:
                    yield self.env.timeout(0.1 * (1 - duty))
        finally:
            rep.burners -= 1

    def at(self, t: float, f) -> None:
        def run():
            yield self.env.timeout(t)
            f()

        self.env.process(run())

    def schedule(self) -> None:
        for c in self.sc.changes:
            if isinstance(c, ServiceFailure):
                reps = self.reps[c.service]
                if c.replica is not None:
                    reps = reps[c.replica : c.replica + 1]
                self.at(
                    c.at_s,
                    lambda reps=reps, k=c.kind: [
                        setattr(r, "state", "crashed" if k == "crash" else "downtime") for r in reps
                    ],
                )
                if c.until_s is not None:
                    self.at(c.until_s, lambda reps=reps: [setattr(r, "state", "up") for r in reps])
            elif isinstance(c, ServiceRecovery):
                reps = self.reps[c.service]
                self.at(
                    c.down_at_s, lambda reps=reps: [setattr(r, "state", "crashed") for r in reps]
                )
                self.at(
                    c.up_at_s, lambda reps=reps: [setattr(r, "state", "starting") for r in reps]
                )
                self.at(
                    c.up_at_s + c.startup_s,
                    lambda reps=reps: [setattr(r, "state", "up") for r in reps],
                )
            elif isinstance(c, DatabaseSlowdown | ServiceLatency):
                reps = self.reps[c.service]
                jit = getattr(c, "jitter", 0.2)
                self.at(
                    c.at_s,
                    lambda reps=reps, v=(c.latency_ms, jit): [
                        setattr(r, "latency", v) for r in reps
                    ],
                )
                if c.until_s is not None:
                    self.at(
                        c.until_s, lambda reps=reps: [setattr(r, "latency", None) for r in reps]
                    )
            elif isinstance(c, CpuOverload):
                n = max(1, round(4 * c.magnitude))
                for r in self.reps[c.service]:
                    for _ in range(n):
                        self.at(
                            c.at_s,
                            lambda r=r, c=c: self.env.process(
                                self.burner(r, c.magnitude, c.until_s)
                            ),
                        )
            elif isinstance(c, MemoryExhaustion):
                s = self.svc[c.service]
                for r in self.reps[c.service]:
                    if c.leak_mb_per_s:
                        self.env.process(self.leak(r, s, c))
                    else:
                        extra = max(0.0, 0.98 * c.magnitude * s.mem_limit_mb - s.mem_mb)
                        self.at(c.at_s, lambda r=r, x=extra: setattr(r, "mem_extra", x))
                    if c.until_s is not None:
                        self.at(c.until_s, lambda r=r: setattr(r, "mem_extra", 0.0))

    def leak(self, r: Replica, s: ServiceSpec, c: MemoryExhaustion):
        yield self.env.timeout(c.at_s)
        while c.until_s is None or self.env.now < c.until_s:
            r.mem_extra = min(s.mem_limit_mb, r.mem_extra + c.leak_mb_per_s * 0.5)
            yield self.env.timeout(0.5)

    def sampler(self):
        step = min(0.5, self.sc.bucket_s / 2)
        while True:
            b = self.bucket()
            self.sample_n[b] += 1
            for sid, reps in self.reps.items():
                s = self.svc[sid]
                d = self.samples[sid]
                up = [r for r in reps if r.state not in ("crashed", "starting")]
                cap = s.slots * max(1, len(reps))
                d["busy"][b] += sum(r.slots.count for r in reps) / cap
                d["queue"][b] += sum(r.waiting for r in reps)
                d["queue_max"][b] = max(d["queue_max"][b], sum(r.waiting for r in reps))
                d["mem"][b] = max(
                    d["mem"][b],
                    max(((s.mem_mb + r.mem_extra) / s.mem_limit_mb for r in reps), default=0.0),
                )
                d["down"][b] += 0 if up else 1
            for sid, reps in self.reps.items():
                for r in reps:
                    for t, br in r.breakers.items():
                        self.breaker_b[f"{sid}->{t}"][b] = max(
                            self.breaker_b[f"{sid}->{t}"][b], br.state
                        )
            yield self.env.timeout(step)

    def cpu_meter(self):
        while True:
            b = self.bucket()
            yield self.env.timeout(self.sc.bucket_s)
            for sid, reps in self.reps.items():
                idle = self.svc[sid].idle_cpu_pct / 100 * sum(
                    1 for r in reps if r.state not in ("crashed", "starting"))
                busy = sum(r.cpu_busy for r in reps) / self.sc.bucket_s
                self.samples[sid]["cpu"][b] = busy + idle
                for r in reps:
                    r.cpu_busy = 0.0

    # --------------------------------------------------------------------------- run
    def run(self) -> dict:
        t0 = time.perf_counter()
        for sid, rate in self.state.ingress.items():
            self.env.process(self.arrivals(sid, rate))
        self.schedule()
        self.env.process(self.sampler())
        self.env.process(self.cpu_meter())
        events = 0
        end = self.sc.duration_s
        while self.env.peek() < end:
            self.env.step()
            events += 1
            if events > MAX_EVENTS:
                raise TooLarge(f"more than {MAX_EVENTS} events: shorten the run or lower the load")
        return self.result(events, time.perf_counter() - t0)

    # ------------------------------------------------------------------------ result
    def result(self, events: int, wall: float) -> dict:
        sc, bs = self.sc, self.sc.bucket_s
        first = int(sc.warmup_s / bs)
        window = range(first, self.nb)
        span = (self.nb - first) * bs
        t = [round((i + 1) * bs, 3) for i in range(self.nb)]
        services, timeline = {}, {}
        for sid, bks in self.svc_b.items():
            s, d = self.svc[sid], self.samples[sid]
            n = [max(1, self.sample_n[i]) for i in range(self.nb)]
            lat = [x for i in window for x in bks[i].lat]
            req = sum(bks[i].n for i in window)
            err = sum(bks[i].errors for i in window)
            rej: dict[str, int] = defaultdict(int)
            for i in window:
                for k, v in bks[i].rejected.items():
                    rej[k] += v
            services[sid] = {
                "rps": round(req / span, 3),
                "error_rate": round(err / req, 4) if req else 0.0,
                "latency_mean_ms": round(1000 * sum(lat) / len(lat), 2) if lat else None,
                "latency_ms": round(1000 * pct(lat, 0.95), 2) if lat else None,
                "latency_p50_ms": round(1000 * pct(lat, 0.5), 2) if lat else None,
                "latency_p99_ms": round(1000 * pct(lat, 0.99), 2) if lat else None,
                "utilization": round(sum(d["busy"][i] / n[i] for i in window) / len(window), 4),
                "queue_mean": round(sum(d["queue"][i] / n[i] for i in window) / len(window), 3),
                "queue_max": max((d["queue_max"][i] for i in window), default=0),
                "cpu_pct": round(100 * sum(d["cpu"][i] for i in window) / len(window), 2),
                "mem_pct": round(100 * max((d["mem"][i] for i in window), default=0), 1),
                "down_share": round(sum(d["down"][i] / n[i] for i in window) / len(window), 3),
                "rejected": dict(rej),
                "replicas": s.replicas,
                "slots": s.slots,
            }
            timeline[sid] = {
                "rps": [round(bks[i].n / bs, 3) for i in range(self.nb)],
                "error_rate": [
                    round(bks[i].errors / bks[i].n, 4) if bks[i].n else 0.0 for i in range(self.nb)
                ],
                "latency_ms": [
                    round(1000 * pct(bks[i].lat, 0.95), 1) if bks[i].lat else None
                    for i in range(self.nb)
                ],
                "utilization": [round(d["busy"][i] / n[i], 3) for i in range(self.nb)],
                "queue": [round(d["queue"][i] / n[i], 2) for i in range(self.nb)],
                "cpu_pct": [round(100 * d["cpu"][i], 1) for i in range(self.nb)],
                "mem_pct": [round(100 * d["mem"][i], 1) for i in range(self.nb)],
                "down": [round(d["down"][i] / n[i], 2) for i in range(self.nb)],
            }
        links, link_tl = {}, {}
        for lid, bks in self.link_b.items():
            att = sum(bks[i].attempts for i in window)
            made = sum(bks[i].made for i in window)
            links[lid] = {
                "calls_per_s": round(att / span, 3),
                "failure_rate": round(sum(bks[i].failures for i in window) / att, 4)
                if att
                else 0.0,
                "latency_ms": round(1000 * sum(bks[i].lat_sum for i in window) / made, 2)
                if made
                else None,
                "circuit_open_share": round(
                    sum(1 for i in window if self.breaker_b[lid][i] == 2) / len(window), 3
                ),
            }
            link_tl[lid] = {
                "calls_per_s": [round(bks[i].attempts / bs, 3) for i in range(self.nb)],
                "failure_rate": [
                    round(bks[i].failures / bks[i].attempts, 3) if bks[i].attempts else 0.0
                    for i in range(self.nb)
                ],
                "circuit": self.breaker_b[lid],
            }
        lat = [x for bks in self.entry_b.values() for i in window for x in bks[i].lat]
        req = sum(bks[i].n for bks in self.entry_b.values() for i in window)
        err = sum(bks[i].errors for bks in self.entry_b.values() for i in window)
        entry = {
            "requests_per_s": round(req / span, 3),
            "throughput_per_s": round((req - err) / span, 3),
            "success_rate": round(1 - err / req, 4) if req else None,
            "latency_mean_ms": round(1000 * sum(lat) / len(lat), 2) if lat else None,
            "latency_ms": round(1000 * pct(lat, 0.95), 2) if lat else None,
            "by_service": {
                sid: {
                    "requests_per_s": round(sum(bks[i].n for i in window) / span, 3),
                    "success_rate": round(
                        1
                        - sum(bks[i].errors for i in window)
                        / max(1, sum(bks[i].n for i in window)),
                        4,
                    ),
                }
                for sid, bks in self.entry_b.items()
            },
            "timeline": {
                "throughput_per_s": [
                    round(sum(b[i].n - b[i].errors for b in self.entry_b.values()) / bs, 3)
                    for i in range(self.nb)
                ],
                "success_rate": [
                    round(
                        1
                        - sum(b[i].errors for b in self.entry_b.values())
                        / max(1, sum(b[i].n for b in self.entry_b.values())),
                        4,
                    )
                    for i in range(self.nb)
                ],
                "latency_ms": [
                    round(1000 * p, 1)
                    if (p := pct([x for b in self.entry_b.values() for x in b[i].lat], 0.95))
                    else None
                    for i in range(self.nb)
                ],
            },
        }
        return {
            "summary": {"services": services, "links": links, "entry": entry},
            "timeline": {"t": t, "services": timeline, "links": link_tl},
            "hosts": {
                h: {"cores": x.spec.cores, "virtual": x.spec.virtual, "processes": x.processes}
                for h, x in self.hosts.items()
            },
            "events": events,
            "wall_s": round(wall, 3),
            "window_s": [sc.warmup_s, sc.duration_s],
        }


# --------------------------------------------------------------------------- structure
def apply_structure(state: VirtualState, scenario: Scenario) -> VirtualState:
    """Servers and resources: changes of the virtual state itself, before the run."""
    st = state.copy()
    for c in scenario.changes:
        if isinstance(c, AddServer):
            n = sum(1 for h in st.hosts.values() if h.virtual) + 1
            hid = f"virtual-server-{n}"
            st.hosts[hid] = HostSpec(hid, c.name if n == 1 else f"{c.name} {n}", c.cores, True)
            for sid in c.services:
                s = _service(st, sid)
                placed = (s.hosts + [s.hosts[0]] * s.replicas)[: s.replicas]
                s.replicas += 1
                s.hosts = placed + [hid]
        elif isinstance(c, ResourceChange):
            s = _service(st, c.service)
            if c.slots is not None:
                s.slots = c.slots
            if c.replicas is not None:
                s.hosts = (s.hosts + [s.hosts[0]] * c.replicas)[: c.replicas]
                s.replicas = c.replicas
            if c.mem_limit_mb is not None:
                s.mem_limit_mb = c.mem_limit_mb
            if c.host_cores is not None:
                st.hosts[s.hosts[0]].cores = c.host_cores
            if c.queue_limit is not None:
                s.queue_cap = c.queue_limit
            if c.cpu_share is not None:
                s.cpu_share = c.cpu_share
    for c in scenario.changes:
        sid = getattr(c, "service", None)
        if sid is not None and not isinstance(c, LoadIncrease | AddServer):
            _service(st, sid)
        if isinstance(c, LoadIncrease) and c.service is not None:
            _service(st, c.service)
        if isinstance(c, NetworkCongestion) and c.link and c.link not in {e.id for e in st.edges}:
            raise KeyError(f"unknown link {c.link}")
    return st


def _service(st: VirtualState, sid: str) -> ServiceSpec:
    if sid not in st.services:
        raise KeyError(f"unknown service {sid}")
    return st.services[sid]


def simulate(state: VirtualState, scenario: Scenario) -> dict:
    return Simulation(state, scenario).run()
