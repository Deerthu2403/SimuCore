"""Ten end-to-end experiments on the complete, running SimuCore system.

    backend/.venv/Scripts/python experiments/run_experiments.py           about 50 minutes
    backend/.venv/Scripts/python experiments/run_experiments.py E2 E7     a subset

Needs the Docker stack (docker compose -f infra/docker-compose.yml up -d) and a stopped bank:
the script starts the simulated bank as local processes on fresh synthetic data, drives it with a
synthetic workload, causes the situations below, and measures everything through the system's own
interfaces (the twin's API, signed in like the 3D page; the AI service). Nothing is invented: every
number in the report is computed from what this run observed.

 E1  normal banking operation             E6  predictive detection before a failure
 E2  Transaction Processing fails          E7  failure propagation through dependents
 E3  Payment Gateway overload              E8  what-if prediction against the real effect
 E4  database slowdown                     E9  NSGA-II optimisation
 E5  sudden increase of requests           E10 self-calibration, prediction error before/after

Results: experiments/results/experiments.json and .md.
"""

from __future__ import annotations

import json
import statistics
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "backend"))
from simucore_session import login

BANK = ROOT / "banking-sim"
BANK_PY = BANK / ".venv" / "Scripts" / "python.exe"
API = "http://127.0.0.1:8000"
AI = "http://127.0.0.1:8300"
OUT = ROOT / "experiments" / "results"
RPS = 10
SERVICES = [
    "bank-authentication",
    "bank-customer",
    "bank-account",
    "bank-transaction",
    "bank-payment",
    "bank-fraud",
    "bank-notification",
    "bank-database",
]
GRACE_S = (
    15  # after a fault starts: excluded from precision/recall (detection takes time)
)

http = login(httpx.Client(timeout=120, trust_env=False))
plain = httpx.Client(
    timeout=30, trust_env=False
)  # the AI service (internal, no sign-in)
load: subprocess.Popen | None = None


# ------------------------------------------------------------------------- the bank
def ctl(*a: str) -> str:
    r = subprocess.run(
        [str(BANK_PY), "bankctl.py", *a],
        cwd=BANK,
        capture_output=True,
        text=True,
        check=False,
        timeout=400,
    )
    if r.returncode:
        raise RuntimeError(
            f"bankctl {' '.join(a)}: {(r.stderr or r.stdout).strip()[-300:]}"
        )
    return r.stdout


def workload(rps: float) -> None:
    global load
    stop_workload()
    load = subprocess.Popen(
        [
            str(BANK_PY),
            "bankctl.py",
            "workload",
            "normal",
            "--rps",
            str(rps),
            "--duration",
            "7200",
        ],
        cwd=BANK,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def stop_workload() -> None:
    global load
    if load is not None:
        subprocess.run(
            ["taskkill", "/PID", str(load.pid), "/T", "/F"], capture_output=True, check=False
        )
        load = None


def fault(service: str, type_: str, **kw) -> None:
    args = ["fault", service, type_]
    for k, v in kw.items():
        args += [f"--{k.replace('_', '-')}", str(v)]
    ctl(*args)


# ------------------------------------------------------------------------ the twin
def twin() -> dict:
    return http.get(f"{API}/api/v2/twin").raise_for_status().json()


def comps() -> dict[str, dict]:
    return {c["id"]: c for c in twin()["components"]}


def healthy() -> bool:
    return all(
        c["status"] == "healthy"
        for c in twin()["components"]
        if c["type"] == "microservice"
    )


def quiet() -> bool:
    s = twin()["summary"]
    return healthy() and not s["anomalies"] and not s["predicted"]


def wait(what: str, f, seconds: float, every: float = 2.0) -> float:
    t0 = time.monotonic()
    while True:
        try:
            if f():
                return round(time.monotonic() - t0, 2)
        except httpx.HTTPError:
            pass
        if time.monotonic() - t0 > seconds:
            raise TimeoutError(f"not within {seconds} s: {what}")
        time.sleep(every)


def detect(f, seconds: float) -> float | None:
    """Seconds until ``f`` holds, polled four times a second; None if it never did."""
    try:
        return wait("", f, seconds, 0.25)
    except TimeoutError:
        return None


# ------------------------------------------------------------- continuous sampling
class Sampler(threading.Thread):
    """The twin's view of every service, once a second, with the experiment's label."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.rows: list[dict] = []
        self.label: dict = {"exp": None}
        self.running = True

    def run(self) -> None:
        c = login(httpx.Client(timeout=10, trust_env=False))
        while self.running:
            t = time.time()
            try:
                body = c.get(f"{API}/api/v2/twin").json()
                cs = {x["id"]: x for x in body["components"]}
                row = {"t": t, **self.label, "services": {}}
                for sid in SERVICES:
                    x = cs.get(sid, {})
                    ins = x.get("insight") or {}
                    an = ins.get("anomaly") or {}
                    row["services"][sid] = {
                        "status": x.get("status"),
                        "anomaly": bool(an.get("since")),
                        "anomaly_score": an.get("score"),
                        "warning": bool(ins.get("warnings")),
                        **{
                            k: x.get("metrics", {}).get(k)
                            for k in (
                                "rps",
                                "latency_ms",
                                "latency_mean_ms",
                                "error_rate",
                                "cpu_pct",
                                "mem_pct",
                                "in_flight",
                                "queue_length",
                            )
                        },
                    }
                lb = cs.get("lb-clients", {})
                row["ingress_rps"] = lb.get("metrics", {}).get("ingress_rps")
                row["entry_status"] = lb.get("status")
                self.rows.append(row)
            except Exception:  # noqa: BLE001, S110 - a missed sample is not a failed run
                pass
            time.sleep(max(0.0, 1.0 - (time.time() - t)))


sampler = Sampler()


def phase(
    exp: str, name: str, targets: list[str] | None = None, kind: str = "normal"
) -> None:
    sampler.label = {
        "exp": exp,
        "phase": name,
        "targets": targets or [],
        "kind": kind,
        "phase_t0": time.time(),
    }


def rows(exp: str, name: str | None = None) -> list[dict]:
    return [
        r
        for r in sampler.rows
        if r.get("exp") == exp and (name is None or r["phase"] == name)
    ]


def mean(xs) -> float | None:
    xs = [x for x in xs if isinstance(x, int | float)]
    return round(statistics.fmean(xs), 3) if xs else None


def service_stats(rs: list[dict]) -> dict:
    out = {}
    for sid in SERVICES:
        v = [r["services"][sid] for r in rs]
        out[sid] = {
            "rps": mean(x["rps"] for x in v),
            "latency_mean_ms": mean(x["latency_mean_ms"] for x in v),
            "latency_p95_ms": mean(x["latency_ms"] for x in v),
            "error_rate": mean(x["error_rate"] for x in v),
            "cpu_pct": mean(x["cpu_pct"] for x in v),
            "busy_slots": mean(x["in_flight"] for x in v),
            "statuses": {
                s: sum(1 for x in v if x["status"] == s)
                for s in {x["status"] for x in v}
            },
        }
    return out


# --------------------------------------------------------------------- experiments
def e1() -> dict:
    """Normal operation: five minutes at the normal workload."""
    phase("E1", "normal")
    time.sleep(300)
    rs = rows("E1")
    st = service_stats(rs)
    return {
        "seconds": 300,
        "samples": len(rs),
        "ingress_rps": mean(r["ingress_rps"] for r in rs),
        "services": st,
        "healthy_share": round(
            sum(
                1
                for r in rs
                for s in r["services"].values()
                if s["status"] == "healthy"
            )
            / max(1, 8 * len(rs)),
            4,
        ),
        "anomaly_samples": sum(
            1 for r in rs for s in r["services"].values() if s["anomaly"]
        ),
        "warning_samples": sum(
            1 for r in rs for s in r["services"].values() if s["warning"]
        ),
    }


def propagation_event(origin: str, after: float) -> dict | None:
    for e in http.get(f"{API}/api/v2/twin/propagation/events/live").json():
        if (
            origin in e["new_origins"]
            and datetime.fromisoformat(e["opened_at"]).timestamp() >= after - 5
        ):
            return e
    return None


def judged(eid: str, seconds: float = 90) -> dict | None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        for e in http.get(f"{API}/api/v2/twin/propagation/events/live").json():
            if e["id"] == eid and e["closed_at"]:
                return e
        time.sleep(2)
    return None


def crash(exp: str, service: str, down_s: float) -> dict:
    sid = f"bank-{service}"
    t0 = time.time()
    phase(exp, f"{service} down", [sid], "crash")
    ctl("kill", service)
    detected = detect(lambda: comps()[sid]["status"] == "failed", 30)
    time.sleep(3)
    ev = propagation_event(sid, t0)
    cs = comps()
    dependents = {
        c: x["status"] for c, x in cs.items() if c != sid and x["status"] != "healthy"
    }
    impact = {
        c: (x["impact"] or {}).get("level") for c, x in cs.items() if x.get("impact")
    }
    time.sleep(max(0.0, down_s - (time.time() - t0)))
    phase(exp, f"{service} back", [sid], "recovery")
    t1 = time.time()
    ctl("start", service)
    recovered = detect(lambda: comps()[sid]["status"] == "healthy", 120)
    outcome = judged(ev["id"]) if ev else None
    return {
        "service": sid,
        "detection_s": detected,
        "recovered_after_restart_s": recovered,
        "restart_at": t1,
        "dependents_not_healthy": dependents,
        "impact_levels": impact,
        "propagation": {
            "predicted": ev["predicted"] if ev else None,
            "outcome": (outcome or {}).get("outcome"),
        },
    }


def e2() -> dict:
    return crash("E2", "transaction", 60)


def e3() -> dict:
    """Payment Gateway overload: only one of its 48 worker slots left, each request 400 ms."""
    sid = "bank-payment"
    phase("E3", "overload", [sid], "overload")
    fault(
        "payment",
        "resource_exhaustion",
        mode="slots",
        magnitude=round(47 / 48, 4),
        duration=100,
    )
    fault("payment", "latency", latency_ms=400, duration=100)
    seen = {}

    def any_change() -> bool:
        s = comps()[sid]["status"]
        if s != "healthy":
            seen.setdefault("first", s)
        if s == "overloaded":
            seen.setdefault("overloaded", True)
            return True
        return False

    t_over = detect(any_change, 60)
    time.sleep(max(0.0, 90 - (t_over or 60)))
    st = service_stats(rows("E3", "overload")[GRACE_S:])
    ctl("clear")
    phase("E3", "after", [sid], "recovery")
    back = detect(lambda: comps()[sid]["status"] == "healthy", 120)
    return {
        "detection_overloaded_s": t_over,
        "first_status": seen.get("first"),
        "recovered_s": back,
        "payment": st[sid],
        "transaction": st["bank-transaction"],
    }


def e4() -> dict:
    """Database slowdown: +150 ms on every database request for 90 s."""
    sid = "bank-database"
    before = service_stats(rows("E1")[-60:]) if rows("E1") else None
    phase("E4", "slow", [sid], "slowdown")
    fault("database", "latency", latency_ms=150, duration=100)
    t_warn = detect(lambda: comps()[sid]["status"] != "healthy", 60)
    t_anom = detect(
        lambda: bool(
            (comps()[sid].get("insight") or {}).get("anomaly", {})
            and comps()[sid]["insight"]["anomaly"].get("since")
        ),
        60,
    )
    time.sleep(60)
    st = service_stats(rows("E4", "slow")[GRACE_S:])
    ctl("clear")
    phase("E4", "after", [sid], "recovery")
    back = detect(lambda: comps()[sid]["status"] == "healthy", 120)
    deps = {
        s: {
            "latency_mean_ms_before": before[s]["latency_mean_ms"] if before else None,
            "latency_mean_ms_during": st[s]["latency_mean_ms"],
        }
        for s in ("bank-account", "bank-customer", "bank-transaction", "bank-database")
    }
    return {
        "detection_status_s": t_warn,
        "detection_anomaly_s": t_anom,
        "recovered_s": back,
        "latency": deps,
    }


def e5() -> dict:
    """A sudden increase: 10 to 30 requests/s for 90 s."""
    phase("E5", "before")
    time.sleep(20)
    phase("E5", "surge", SERVICES, "surge")
    workload(3 * RPS)
    time.sleep(90)
    workload(RPS)
    phase("E5", "after")
    time.sleep(30)
    b, s = rows("E5", "before"), rows("E5", "surge")[GRACE_S:]
    return {
        "ingress_before": mean(r["ingress_rps"] for r in b),
        "ingress_surge": mean(r["ingress_rps"] for r in s),
        "before": service_stats(b),
        "surge": service_stats(s),
        "statuses_surge": {sid: service_stats(s)[sid]["statuses"] for sid in SERVICES},
    }


def e6() -> dict:
    """A memory leak in the account service until it fails: is the failure predicted first?"""
    sid = "bank-account"
    wait("AI quiet", quiet, 240, 2)
    phase("E6", "leak", [sid], "leak")
    t0 = time.monotonic()
    at: dict = {}
    while time.monotonic() - t0 < 180:
        x = min(1.0, (time.monotonic() - t0) / 130)
        try:
            fault(
                "account",
                "resource_exhaustion",
                mode="memory",
                magnitude=round(0.22 + 0.78 * x, 3),
                duration=90,
            )
        except RuntimeError:
            pass
        end = time.monotonic() + 2.5
        while time.monotonic() < end:
            c = comps()[sid]
            ins = c.get("insight") or {}
            now = round(time.monotonic() - t0, 2)
            if ins.get("warnings") and "warning" not in at:
                at["warning"] = now
                at["warning_status"] = c["status"]
                at["probability"] = max(w["probability"] for w in ins["warnings"])
            if (ins.get("anomaly") or {}).get("since") and "anomaly" not in at:
                at["anomaly"] = now
            if c["status"] == "failed" and "failed" not in at:
                at["failed"] = now
            time.sleep(0.25)
        if "failed" in at:
            break
    ctl("clear")
    phase("E6", "after", [sid], "recovery")
    detect(lambda: comps()[sid]["status"] == "healthy", 120)
    lead = (
        round(at["failed"] - at["warning"], 2)
        if "failed" in at and "warning" in at
        else None
    )
    return {**at, "lead_time_s": lead}


def e7() -> dict:
    """Propagation: the database and the payment gateway crash, one after the other."""
    out = {}
    for service in ("database", "payment"):
        wait("healthy", healthy, 180)
        out[service] = crash("E7", service, 45)
    return out


def e8() -> dict:
    """What-if: predicted first, then caused in the bank; plus a configuration comparison."""
    results = {}
    for name, changes, act, rps in [
        (
            "payment +400 ms",
            [{"type": "service_latency", "service": "bank-payment", "latency_ms": 400}],
            lambda: fault("payment", "latency", latency_ms=400, duration=100),
            RPS,
        ),
        (
            "workload x2",
            [{"type": "load_increase", "factor": 2}],
            lambda: workload(2 * RPS),
            2 * RPS,
        ),
    ]:
        wait("healthy", healthy, 180)
        pred = (
            http.post(
                f"{API}/api/v2/whatif/run",
                json={
                    "name": f"experiment: {name}",
                    "changes": changes,
                    "duration_s": 100,
                    "warmup_s": 15,
                    "seed": 23,
                },
            )
            .raise_for_status()
            .json()
        )
        phase("E8", name, [], "whatif")
        act()
        time.sleep(15)
        start = len(sampler.rows)
        time.sleep(60)
        meas = service_stats(sampler.rows[start:])
        ctl("clear")
        if rps != RPS:
            workload(RPS)
        errs, rows_ = [], {}
        for sid in SERVICES:
            p = pred["alternative"]["summary"]["services"][sid]
            m = meas[sid]
            if (m["rps"] or 0) >= 1 and m["latency_mean_ms"]:
                e = abs(p["latency_mean_ms"] - m["latency_mean_ms"]) / max(
                    m["latency_mean_ms"], 10
                )
                errs.append(e)
                rows_[sid] = {
                    "predicted_ms": p["latency_mean_ms"],
                    "measured_ms": m["latency_mean_ms"],
                    "rel_error": round(e, 3),
                    "predicted_status": p["status"],
                    "measured_status": max(m["statuses"], key=m["statuses"].get),
                }
        results[name] = {
            "median_rel_error_latency": round(statistics.median(errs), 4),
            "services": rows_,
            "prediction_id": pred["id"],
        }
    alt = (
        http.post(
            f"{API}/api/v2/whatif/run",
            json={
                "name": "experiment: 2 transaction replicas at peak x3",
                "changes": [
                    {"type": "load_increase", "factor": 3},
                    {
                        "type": "resource_change",
                        "service": "bank-transaction",
                        "replicas": 2,
                    },
                ],
                "baseline_changes": [{"type": "load_increase", "factor": 3}],
                "duration_s": 90,
                "warmup_s": 10,
            },
        )
        .raise_for_status()
        .json()
    )
    results["configuration comparison"] = {
        "verdict": alt["comparison"]["verdict"],
        "entry": alt["comparison"]["entry"],
    }
    return results


def e9() -> dict:
    t0 = time.monotonic()
    job = http.post(
        f"{API}/api/v2/optimize",
        json={"pop_size": 24, "generations": 8, "peak_factor": 3, "seed": 7},
    ).json()
    while True:
        j = http.get(f"{API}/api/v2/optimize/jobs/{job['id']}").json()
        if j["status"] in ("done", "failed"):
            break
        time.sleep(2)
    if j["status"] != "done":
        return {"error": j.get("error")}
    r = http.get(f"{API}/api/v2/optimize/runs/{j['result_id']}").json()
    return {
        "wall_s": round(time.monotonic() - t0, 1),
        "evaluations": r["evaluations"],
        "front": len(r["front"]),
        "current": r["current"]["objectives"],
        "current_dominated_by": r["current"]["dominated_by"],
        "recommendations": {
            x["priority"]: {
                "objectives": x["objectives"],
                "changes": len(x["differences"]),
                "tradeoffs": x["tradeoffs"][:4],
            }
            for x in r["recommendations"]
        },
        "hypervolume": [round(h["hypervolume"], 4) for h in r["history"]],
    }


def e10() -> dict:
    """Self-calibration: cycles at changing load, then both models at an unseen load."""
    from app.calibration.selfcal import SelfCalibrator, eligible, measured_ingress
    from app.whatif.state import VirtualState

    http.post(
        f"{API}/api/v2/whatif/calibrate", params={"seconds": 30}
    ).raise_for_status()
    static = VirtualState.from_view(http.get(f"{API}/api/v2/whatif/state").json())
    cycles = []
    for rps in (10, 20, 30):
        workload(rps)
        time.sleep(25)
        for _ in range(2):
            ev = http.post(
                f"{API}/api/v2/whatif/calibration/cycle", params={"seconds": 20}
            ).json()
            cycles.append(
                {
                    "rps": rps,
                    "accepted": ev.get("accepted"),
                    "reason": ev.get("reason"),
                    "before": (ev.get("error_before") or {}).get("latency_mape"),
                    "after": (ev.get("error_after") or {}).get("latency_mape"),
                }
            )
    learned = VirtualState.from_view(http.get(f"{API}/api/v2/whatif/state").json())
    workload(25)
    time.sleep(25)
    comp, links = measure_window(30)
    workload(RPS)

    def score(model):
        cal = SelfCalibrator(duration_s=120)
        w = model.copy()
        w.ingress = measured_ingress(w, comp, links) or w.ingress
        sids = [s for s in w.services if eligible(comp.get(s, {}))]
        return cal.errors(cal.predict(w), comp, links, sids)

    a, b = score(static), score(learned)
    return {
        "cycles": cycles,
        "held_out_rps": 25,
        "static": {
            "latency_mape": a["latency_mape"],
            "cpu_mae_points": a["cpu_mae_points"],
        },
        "self_calibrated": {
            "latency_mape": b["latency_mape"],
            "cpu_mae_points": b["cpu_mae_points"],
        },
    }


def measure_window(seconds: float) -> tuple[dict, dict]:
    acc: dict = {}
    lk: dict = {}
    status: dict = {}
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        t = twin()
        for c in t["components"]:
            status.setdefault(c["id"], []).append(c["status"])
            for k, v in c["metrics"].items():
                acc.setdefault(c["id"], {}).setdefault(k, []).append(v)
        for k in t["links"]:
            for m, v in k["metrics"].items():
                if v is not None:
                    lk.setdefault(k["id"], {}).setdefault(m, []).append(v)
        time.sleep(2)
    avg = {o: {k: statistics.fmean(v) for k, v in m.items()} for o, m in acc.items()}
    for cid, st in status.items():
        avg.setdefault(cid, {})["status"] = max(set(st), key=st.count)
    return avg, {
        o: {k: statistics.fmean(v) for k, v in m.items()} for o, m in lk.items()
    }


# ---------------------------------------------------------------------- measures
def anomaly_quality() -> dict:
    """Per sample and per service: the AI's anomaly flag against what was done to the bank.

    Positive: the service a fault was injected into (overload, slowdown, leak), from 15 s after
    the fault started. Negative: every service during normal operation (E1). Services that were
    only affected through their dependencies, crashes (the AI does not judge a service that is
    down) and the first 15 s of a fault are left out: their truth is not clear-cut."""
    tp = fp = fn = tn = 0
    per_kind: dict = {}
    for r in sampler.rows:
        kind = r.get("kind")
        if r.get("exp") == "E1":
            for s in r["services"].values():
                fp += s["anomaly"]
                tn += not s["anomaly"]
        elif (
            kind in ("overload", "slowdown", "leak")
            and r["t"] - r["phase_t0"] >= GRACE_S
        ):
            for sid in r["targets"]:
                s = r["services"][sid]
                if s["status"] == "failed":
                    continue
                tp += s["anomaly"]
                fn += not s["anomaly"]
                k = per_kind.setdefault(kind, [0, 0])
                k[0] += s["anomaly"]
                k[1] += 1
    return {
        "true_positive": tp,
        "false_positive": fp,
        "false_negative": fn,
        "true_negative": tn,
        "precision": round(tp / (tp + fp), 4) if tp + fp else None,
        "recall": round(tp / (tp + fn), 4) if tp + fn else None,
        "false_positive_rate": round(fp / (fp + tn), 4) if fp + tn else None,
        "recall_by_fault": {k: round(a / n, 4) for k, (a, n) in per_kind.items()},
    }


def prediction_quality(minutes: int) -> dict:
    """What the AI service itself recorded about its predictive warnings during the run."""
    try:
        return plain.get(
            f"{AI}/api/v1/ai/performance", params={"minutes": minutes}
        ).json()
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


# -------------------------------------------------------------------------- main
EXPERIMENTS = {
    "E1": e1,
    "E2": e2,
    "E3": e3,
    "E4": e4,
    "E5": e5,
    "E6": e6,
    "E7": e7,
    "E8": e8,
    "E9": e9,
    "E10": e10,
}


def main() -> int:
    only = [a for a in sys.argv[1:] if a in EXPERIMENTS] or list(EXPERIMENTS)
    if any(r["live"] != "stopped" for r in json.loads(ctl("status", "--json"))):
        sys.exit("The bank is running. Stop it first: bankctl.py down")
    started = time.time()
    ctl("reset")
    ctl("up")
    workload(RPS)
    res: dict = {
        "run_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "workload_rps": RPS,
    }
    sampler.start()
    try:
        wait("bank healthy", healthy, 240, 3)
        time.sleep(40)
        for code in only:
            t = time.monotonic()
            print(f"{code} ...", flush=True)
            try:
                wait("healthy", healthy, 240, 2)
                ctl("clear")
                res[code] = EXPERIMENTS[code]()
            except Exception as exc:  # noqa: BLE001 - one failed experiment must not hide the rest
                res[code] = {"error": f"{type(exc).__name__}: {exc}"}
                subprocess.run(
                    [str(BANK_PY), "bankctl.py", "up"], cwd=BANK, capture_output=True, check=False
                )
                ctl("clear")
                workload(RPS)
            res[code]["wall_s"] = round(time.monotonic() - t)
            print(code, json.dumps(res[code], default=str)[:400], flush=True)
            phase("idle", "between")
        res["anomaly_detection"] = anomaly_quality()
        res["failure_prediction"] = prediction_quality(
            int((time.time() - started) / 60) + 5
        )
    finally:
        sampler.running = False
        stop_workload()
        ctl("down")
    res["samples"] = len(sampler.rows)
    res["duration_s"] = round(time.time() - started)
    OUT.mkdir(parents=True, exist_ok=True)
    name = "experiments" if len(only) == len(EXPERIMENTS) else "experiments_partial"
    (OUT / f"{name}.json").write_text(
        json.dumps(res, indent=1, default=str) + "\n", encoding="utf-8", newline="\n"
    )
    (OUT / f"{name}_samples.json").write_text(
        json.dumps(sampler.rows, default=str) + "\n", encoding="utf-8", newline="\n"
    )
    print("written", OUT / f"{name}.json", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
