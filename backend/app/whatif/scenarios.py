"""What can be changed in the virtual state: ten kinds of change, each with its own parameters.

A scenario is a list of changes applied to a copy of the virtual state; the baseline is the same
copy without them. Times are seconds of simulated time from the start of the run.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

Id = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{1,60}$")]
At = Annotated[float, Field(ge=0, le=3600)]


class _Change(BaseModel):
    model_config = {"extra": "forbid"}


class ServiceFailure(_Change):
    """1. A banking service fails: it crashes (connections refused) or refuses all work (503)."""

    type: Literal["service_failure"] = "service_failure"
    service: Id
    at_s: At = 0
    until_s: At | None = None
    kind: Literal["crash", "downtime"] = "crash"
    replica: int | None = Field(default=None, ge=0, le=49)  # only this replica; None: all


class LoadIncrease(_Change):
    """2. A sudden increase in requests, from all clients or to one service."""

    type: Literal["load_increase"] = "load_increase"
    factor: float = Field(ge=0, le=20)
    at_s: At = 0
    ramp_s: float = Field(default=0, ge=0, le=600)
    service: Id | None = None


class DatabaseSlowdown(_Change):
    """3. The database answers more slowly: every query takes longer."""

    type: Literal["database_slowdown"] = "database_slowdown"
    latency_ms: float = Field(gt=0, le=10_000)
    at_s: At = 0
    until_s: At | None = None
    service: Id = "bank-database"


class ServiceLatency(_Change):
    """4. A service, e.g. the payment gateway, answers more slowly."""

    type: Literal["service_latency"] = "service_latency"
    service: Id
    latency_ms: float = Field(gt=0, le=10_000)
    jitter: float = Field(default=0.2, ge=0, le=1)
    at_s: At = 0
    until_s: At | None = None


class CpuOverload(_Change):
    """5. Something else burns the CPU of a service's process (magnitude 0..1)."""

    type: Literal["cpu_overload"] = "cpu_overload"
    service: Id
    magnitude: float = Field(gt=0, le=1)
    at_s: At = 0
    until_s: At | None = None


class MemoryExhaustion(_Change):
    """6. A service's memory fills: at once to a share of its budget, or by a leak."""

    type: Literal["memory_exhaustion"] = "memory_exhaustion"
    service: Id
    magnitude: float = Field(default=1.0, gt=0, le=1)
    leak_mb_per_s: float | None = Field(default=None, gt=0, le=1000)
    at_s: At = 0
    until_s: At | None = None


class NetworkCongestion(_Change):
    """7. The network between services is congested: extra delay and lost packets."""

    type: Literal["network_congestion"] = "network_congestion"
    latency_ms: float = Field(ge=0, le=5000)
    loss: float = Field(default=0, ge=0, le=0.5)
    at_s: At = 0
    until_s: At | None = None
    link: str | None = Field(default=None, pattern=r"^[a-z0-9-]+->[a-z0-9-]+$")


class AddServer(_Change):
    """8. A new application server, with replicas of some services on it."""

    type: Literal["add_server"] = "add_server"
    name: str = Field(default="Virtual server", max_length=60)
    cores: int = Field(default=8, ge=1, le=128)
    services: list[Id] = Field(min_length=1, max_length=20)


class ResourceChange(_Change):
    """9. Different resources for a service: worker slots, replicas, memory budget."""

    type: Literal["resource_change"] = "resource_change"
    service: Id
    slots: int | None = Field(default=None, ge=1, le=10_000)
    replicas: int | None = Field(default=None, ge=1, le=50)
    mem_limit_mb: float | None = Field(default=None, ge=32, le=65_536)
    host_cores: int | None = Field(default=None, ge=1, le=128)
    # requests that may wait for a slot; by default as many as there are slots (as the services do)
    queue_limit: int | None = Field(default=None, ge=0, le=100_000)
    # share of a core per replica: one Python process cannot use more than one
    cpu_share: float | None = Field(default=None, ge=0.1, le=1.0)

    @model_validator(mode="after")
    def something(self) -> ResourceChange:
        given = (self.slots, self.replicas, self.mem_limit_mb, self.host_cores, self.queue_limit,
                 self.cpu_share)
        if all(v is None for v in given):
            raise ValueError("change at least one resource")
        return self


class ServiceRecovery(_Change):
    """10. A service fails and is started again; callers recover through their circuit breakers."""

    type: Literal["service_recovery"] = "service_recovery"
    service: Id
    down_at_s: At = 10
    up_at_s: At = 40
    startup_s: float = Field(default=2.0, ge=0, le=120)

    @model_validator(mode="after")
    def order(self) -> ServiceRecovery:
        if self.up_at_s <= self.down_at_s:
            raise ValueError("up_at_s must come after down_at_s")
        return self


Change = Annotated[
    ServiceFailure
    | LoadIncrease
    | DatabaseSlowdown
    | ServiceLatency
    | CpuOverload
    | MemoryExhaustion
    | NetworkCongestion
    | AddServer
    | ResourceChange
    | ServiceRecovery,
    Field(discriminator="type"),
]


class Scenario(BaseModel):
    model_config = {"extra": "forbid"}

    name: str = Field(default="What-if", max_length=120)
    changes: list[Change] = Field(default_factory=list, max_length=20)
    # what the baseline gets too (e.g. the same peak load), so that only the rest is compared
    baseline_changes: list[Change] = Field(default_factory=list, max_length=20)
    duration_s: float = Field(default=120, ge=10, le=900)
    warmup_s: float = Field(default=10, ge=0, le=120)
    seed: int = Field(default=7, ge=0, le=2**31)
    bucket_s: float = Field(default=2, ge=0.5, le=30)

    @model_validator(mode="after")
    def warm(self) -> Scenario:
        if self.warmup_s >= self.duration_s:
            raise ValueError("warmup_s must be shorter than duration_s")
        return self


CATALOGUE = [
    {
        "type": c.model_fields["type"].default,
        "title": t,
        "doc": (c.__doc__ or "").strip(),
        "parameters": {
            k: f.annotation.__name__ if hasattr(f.annotation, "__name__") else str(f.annotation)
            for k, f in c.model_fields.items()
            if k != "type"
        },
    }
    for c, t in [
        (ServiceFailure, "Service failure"),
        (LoadIncrease, "Workload increase"),
        (DatabaseSlowdown, "Database slowdown"),
        (ServiceLatency, "Service latency"),
        (CpuOverload, "CPU overload"),
        (MemoryExhaustion, "Memory exhaustion"),
        (NetworkCongestion, "Network congestion"),
        (AddServer, "Add a server"),
        (ResourceChange, "Resource allocation"),
        (ServiceRecovery, "Service recovery"),
    ]
]
