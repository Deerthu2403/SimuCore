"""Validation of the what-if simulation against controlled experiments on the simulated bank.

    backend/.venv/Scripts/python backend/live/whatif_validation.py          about 25 minutes
    backend/.venv/Scripts/python backend/live/whatif_validation.py V04 V06  only these

Needs the Docker stack and a stopped bank. It starts the bank on fresh synthetic data with a steady
workload, lets the backend calibrate the model on a normal-load window, and then, for every
experiment:

1. asks the backend for a prediction (POST /api/v2/whatif/run) and keeps it, unchanged;
2. causes the same situation in the real bank (more workload, an injected fault, a crash);
3. measures the bank through the digital twin over the steady part of the experiment;
4. compares prediction and measurement service by service.

Network congestion and added servers have no equivalent in a bank of local processes, so they are
not validated here (see docs/14). Synthetic data and traffic only.
Results: backend/results/whatif_validation.json and .md.
"""

from __future__ import annotations

import json
import statistics
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
BANK = ROOT / "banking-sim"
BANK_PY = BANK / ".venv" / "Scripts" / "python.exe"
API = "http://127.0.0.1:8000"
RPS = 10
FILL_S = 15  # the twin's rates are 10 s windows: give them time to show the new situation
MEASURE_S = 60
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
KEYS = ("rps", "latency_mean_ms", "latency_ms", "error_rate", "cpu_pct")

http = httpx.Client(timeout=30, trust_env=False)
sys.path.insert(0, str(ROOT / "tools"))
from simucore_session import login  # noqa: E402

login(http)  # the backend needs a session, as for the 3D page
load: subprocess.Popen | None = None


def ctl(*a: str) -> str:
    r = subprocess.run(
        [str(BANK_PY), "bankctl.py", *a], cwd=BANK, capture_output=True, text=True, timeout=400
    )
    if r.returncode:
        raise RuntimeError(f"bankctl {' '.join(a)}: {(r.stderr or r.stdout).strip()[-300:]}")
    return r.stdout


def workload(rps: float) -> None:
    global load
    stop_workload()
    load = subprocess.Popen(
        [str(BANK_PY), "bankctl.py", "workload", "normal", "--rps", str(rps), "--duration", "7200"],
        cwd=BANK,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def stop_workload() -> None:
    global load
    if load is not None:
        subprocess.run(["taskkill", "/PID", str(load.pid), "/T", "/F"], capture_output=True)
        load = None


def twin() -> dict:
    return http.get(f"{API}/api/v2/twin").raise_for_status().json()


def healthy() -> bool:
    return all(
        c["status"] == "healthy" for c in twin()["components"] if c["type"] == "microservice"
    )


def wait(what: str, f, seconds: float, every: float = 2) -> None:
    t0 = time.monotonic()
    while not f():
        if time.monotonic() - t0 > seconds:
            raise TimeoutError(f"not within {seconds} s: {what}")
        time.sleep(every)


def measure(seconds: float, every: float = 2) -> dict:
    """Mean of the twin's per-service measurements, and how often each service had each status."""
    vals: dict[str, dict[str, list[float]]] = {s: {k: [] for k in KEYS} for s in SERVICES}
    status: dict[str, list[str]] = {s: [] for s in SERVICES}
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        for c in twin()["components"]:
            if c["id"] in vals:
                status[c["id"]].append(c["status"])
                for k in KEYS:
                    v = c["metrics"].get(k)
                    if isinstance(v, int | float):
                        vals[c["id"]][k].append(float(v))
        time.sleep(every)
    out = {}
    for s in SERVICES:
        out[s] = {k: (statistics.fmean(v) if v else None) for k, v in vals[s].items()}
        out[s]["status"] = max(set(status[s]), key=status[s].count) if status[s] else None
    return out


def predict(name: str, changes: list[dict], duration: float = FILL_S + MEASURE_S + 30) -> dict:
    body = {
        "name": f"validation: {name}",
        "changes": changes,
        "duration_s": duration,
        "warmup_s": FILL_S,
        "seed": 23,
    }
    r = http.post(f"{API}/api/v2/whatif/run", json=body, timeout=120)
    r.raise_for_status()
    return r.json()


# --------------------------------------------------------------------------- experiments
def fault(service: str, **kw) -> None:
    args = ["fault", service, kw.pop("type")]
    for k, v in kw.items():
        args += [f"--{k.replace('_', '-')}", str(v)]
    ctl(*args)


EXPERIMENTS = [
    # code, title, changes for the simulation, what to do in the bank, workload during it
    ("V01", "No change (a different moment than the calibration)", [], [], RPS),
    ("V02", "Workload x2", [{"type": "load_increase", "factor": 2}], [], 2 * RPS),
    ("V03", "Workload x3", [{"type": "load_increase", "factor": 3}], [], 3 * RPS),
    (
        "V04",
        "Database slowdown +150 ms",
        [{"type": "database_slowdown", "latency_ms": 150}],
        [("fault", "database", {"type": "latency", "latency_ms": 150, "duration": 300})],
        RPS,
    ),
    (
        "V05",
        "Payment gateway latency +400 ms",
        [{"type": "service_latency", "service": "bank-payment", "latency_ms": 400}],
        [("fault", "payment", {"type": "latency", "latency_ms": 400, "duration": 300})],
        RPS,
    ),
    (
        "V06",
        "Payment gateway crash",
        [{"type": "service_failure", "service": "bank-payment"}],
        [("kill", "payment", {})],
        RPS,
    ),
    (
        "V07",
        "CPU overload of the transaction service (80 %)",
        [{"type": "cpu_overload", "service": "bank-transaction", "magnitude": 0.8}],
        [
            (
                "fault",
                "transaction",
                {"type": "resource_exhaustion", "mode": "cpu", "magnitude": 0.8, "duration": 300},
            )
        ],
        RPS,
    ),
    (
        "V08",
        "Memory exhaustion of the account service",
        [{"type": "memory_exhaustion", "service": "bank-account", "magnitude": 1.0}],
        [
            (
                "fault",
                "account",
                {
                    "type": "resource_exhaustion",
                    "mode": "memory",
                    "magnitude": 1.0,
                    "duration": 300,
                },
            )
        ],
        RPS,
    ),
    (
        "V09",
        "Resource allocation: 2 database worker slots, database +100 ms",
        [
            # the fault holds 94 slots; the waiting queue keeps its 96 places
            {"type": "resource_change", "service": "bank-database", "slots": 2, "queue_limit": 96},
            {"type": "database_slowdown", "latency_ms": 100},
        ],
        [
            (
                "fault",
                "database",
                {
                    "type": "resource_exhaustion",
                    "mode": "slots",
                    "magnitude": round(94 / 96, 4),
                    "duration": 300,
                },
            ),
            ("fault", "database", {"type": "latency", "latency_ms": 100, "duration": 300}),
        ],
        RPS,
    ),
]


def do(actions: list) -> None:
    for kind, service, kw in actions:
        if kind == "fault":
            fault(service, **dict(kw))
        elif kind == "kill":
            ctl("kill", service)


def undo(actions: list) -> None:
    ctl("clear")
    for kind, service, _ in actions:
        if kind == "kill":
            ctl("start", service)


def rel(p: float | None, m: float | None, floor: float = 0.0) -> float | None:
    """Relative error; ``floor`` keeps sub-millisecond values from looking like huge errors."""
    if p is None or m is None or max(m, floor) <= 0:
        return None
    return round((p - m) / max(m, floor), 3)


def compare(pred: dict, meas: dict) -> dict:
    rows = {}
    for s in SERVICES:
        p, m = pred["alternative"]["summary"]["services"][s], meas[s]
        rows[s] = {
            "status": {"predicted": p["status"], "measured": m["status"]},
            **{k: {"predicted": p.get(k), "measured": m.get(k)} for k in KEYS},
            "latency_mean_rel": rel(p.get("latency_mean_ms"), m.get("latency_mean_ms"), 10.0),
            "latency_p95_rel": rel(p.get("latency_ms"), m.get("latency_ms"), 10.0),
            "rps_rel": rel(p.get("rps"), m.get("rps")),
            "error_abs": (
                round(p["error_rate"] - m["error_rate"], 4)
                if m.get("error_rate") is not None
                else None
            ),
        }
    busy = [s for s in SERVICES if (meas[s].get("rps") or 0) >= 1]

    def med(key):
        xs = [abs(rows[s][key]) for s in busy if rows[s][key] is not None]
        return round(statistics.median(xs) * 100, 1) if xs else None

    agree = [
        rows[s]["status"]["predicted"] == rows[s]["status"]["measured"]
        for s in SERVICES
        if rows[s]["status"]["measured"] is not None
    ]
    return {
        "services": rows,
        "median_abs_error_pct": {
            "latency_mean": med("latency_mean_rel"),
            "latency_p95": med("latency_p95_rel"),
            "rps": med("rps_rel"),
        },
        "max_error_rate_diff_points": round(
            100
            * max(
                (abs(rows[s]["error_abs"]) for s in SERVICES if rows[s]["error_abs"] is not None),
                default=0,
            ),
            1,
        ),
        "status_agreement": f"{sum(agree)}/{len(agree)}",
    }


def steady(code: str, title: str, changes: list, actions: list, rps: float) -> dict:
    wait("healthy before", healthy, 120)
    prediction = predict(title, changes)  # frozen before anything is done to the bank
    if rps != RPS:
        workload(rps)
    do(actions)
    try:
        time.sleep(FILL_S)
        measured = measure(MEASURE_S)
    finally:
        undo(actions)
        if rps != RPS:
            workload(RPS)
    cmp_ = compare(prediction, measured)
    time.sleep(10)
    return {
        "code": code,
        "title": title,
        "changes": changes,
        "workload_rps": rps,
        "prediction_id": prediction["id"],
        "comparison": cmp_,
        "predicted_entry": prediction["alternative"]["summary"]["entry"] | {"timeline": None},
    }


def recovery() -> dict:
    """V10: the account service crashes, is started 25 s later; how long until it works again."""
    title = "Recovery: account service down for 25 s"
    wait("healthy before", healthy, 120)
    down_at, up_at = 20, 45
    p = predict(
        title,
        [
            {
                "type": "service_recovery",
                "service": "bank-account",
                "down_at_s": down_at,
                "up_at_s": up_at,
                "startup_s": 3,
            }
        ],
        duration=120,
    )
    t0 = time.monotonic()
    samples = []

    def sample():
        c = {x["id"]: x for x in twin()["components"]}
        samples.append(
            (
                round(time.monotonic() - t0, 1),
                c["bank-account"]["status"],
                c["bank-transaction"]["metrics"].get("error_rate"),
                c["bank-transaction"]["status"],
            )
        )

    while time.monotonic() - t0 < down_at:
        sample()
        time.sleep(2)
    ctl("kill", "account")
    while time.monotonic() - t0 < up_at:
        sample()
        time.sleep(2)
    ctl("start", "account")
    while time.monotonic() - t0 < 110:
        sample()
        time.sleep(2)
    tl = p["alternative"]["timeline"]
    sim_t = tl["t"]
    # the twin's error rate is a 10 s window: the simulated one gets the same window
    raw = tl["services"]["bank-transaction"]["error_rate"]
    rps = tl["services"]["bank-transaction"]["rps"]
    width = max(1, round(10 / (sim_t[1] - sim_t[0])))
    sim_err = []
    for i in range(len(raw)):
        lo = max(0, i - width + 1)
        n = sum(rps[lo : i + 1])
        weighted = sum(e * r for e, r in zip(raw[lo : i + 1], rps[lo : i + 1], strict=True))
        sim_err.append(weighted / n if n else 0.0)

    def back(times, errs):  # first moment after the restart from which errors stay below 1 %
        for i, t in enumerate(times):
            if t > up_at and all((x or 0) < 0.01 for x in errs[i:]):
                return round(t - up_at, 1)
        return None

    m_t = [s[0] for s in samples]
    m_err = [s[2] for s in samples]
    during_sim = [e for t, e in zip(sim_t, sim_err, strict=True) if down_at + 10 <= t <= up_at]
    during_meas = [
        e for t, e in zip(m_t, m_err, strict=True) if down_at + 10 <= t <= up_at and e is not None
    ]
    return {
        "code": "V10",
        "title": title,
        "changes": "account down 20 s - 45 s",
        "recovered_after_s": {
            "predicted": back(sim_t, sim_err),
            "measured": back(m_t, m_err),
            "note": "both as 10 s windows, as the twin measures",
        },
        "transaction_errors_while_down": {
            "predicted": round(statistics.fmean(during_sim), 3) if during_sim else None,
            "measured": round(statistics.fmean(during_meas), 3) if during_meas else None,
        },
        "measured_samples": samples,
        "prediction_id": p["id"],
    }


def main() -> int:
    only = set(sys.argv[1:])
    if any(r["live"] != "stopped" for r in json.loads(ctl("status", "--json"))):
        sys.exit("The bank is running. Stop it first: bankctl.py down")
    ctl("reset")
    ctl("up")
    workload(RPS)
    results = []
    calibration = None
    try:
        wait("bank healthy", healthy, 240, 3)
        time.sleep(40)
        r = http.post(f"{API}/api/v2/whatif/calibrate", params={"seconds": 30}, timeout=180)
        r.raise_for_status()
        calibration = r.json()["calibration"]
        print("calibrated:", calibration.get("error"), flush=True)
        for code, title, changes, actions, rps in EXPERIMENTS:
            if only and code not in only:
                continue
            try:
                res = steady(code, title, changes, actions, rps)
                c = res["comparison"]
                print(
                    f"{code} {title}: latency mean err "
                    f"{c['median_abs_error_pct']['latency_mean']} %, "
                    f"p95 {c['median_abs_error_pct']['latency_p95']} %, rps "
                    f"{c['median_abs_error_pct']['rps']} %, errors <= "
                    f"{c['max_error_rate_diff_points']} points, statuses {c['status_agreement']}",
                    flush=True,
                )
            except Exception as exc:  # one failed experiment must not hide the others
                res = {"code": code, "title": title, "error": f"{type(exc).__name__}: {exc}"}
                print(code, res["error"], flush=True)
                subprocess.run([str(BANK_PY), "bankctl.py", "up"], cwd=BANK, capture_output=True)
                ctl("clear")
            results.append(res)
        if not only or "V10" in only:
            try:
                res = recovery()
                print(
                    "V10",
                    res["recovered_after_s"],
                    res["transaction_errors_while_down"],
                    flush=True,
                )
            except Exception as exc:
                res = {"code": "V10", "title": "Recovery", "error": f"{type(exc).__name__}: {exc}"}
                print("V10", res["error"], flush=True)
            results.append(res)
    finally:
        stop_workload()
        ctl("down")
    write(results, calibration, partial=bool(only))
    return 0 if all("error" not in r for r in results) else 1


def write(results: list, calibration: dict | None, partial: bool) -> None:
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = (
        ROOT
        / "backend"
        / "results"
        / ("whatif_validation_partial" if partial else "whatif_validation")
    )
    out.with_suffix(".json").write_text(
        json.dumps(
            {"run_at": stamp, "calibration": calibration, "experiments": results},
            indent=1,
            default=str,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    cal = (calibration or {}).get("error") or {}
    lines = [
        "# What-if simulation: predictions against controlled experiments",
        "",
        f"Run at {stamp} on the simulated bank (local processes, fresh synthetic data, synthetic "
        f"workload of {RPS} requests/s). The model was calibrated once, on 30 s of normal load "
        f"(mean latency within {cal.get('mean_pct')} %, p95 within {cal.get('p95_pct')} %). For "
        "each experiment the prediction was made first and kept; then the same situation was "
        f"caused in the bank and measured through the twin for {MEASURE_S} s, after {FILL_S} s "
        "for the 10 s measuring windows to fill. Generated by `backend/live/whatif_validation.py`.",
        "",
        "Median absolute error over the services with at least 1 request/s (latency relative to "
        "the measured value, but at least 10 ms); error rates as the "
        "largest difference in percentage points; statuses: predicted = measured (most frequent "
        "status during the measurement).",
        "",
        "| | Experiment | Mean latency | p95 latency | Requests/s | Error rate (max diff) "
        "| Statuses |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in results:
        if "error" in r:
            lines.append(f"| {r['code']} | {r['title']} | {r['error'][:100]} |||||")
            continue
        if r["code"] == "V10":
            continue
        c = r["comparison"]
        e = c["median_abs_error_pct"]
        lines.append(
            f"| {r['code']} | {r['title']} | {e['latency_mean']} % | {e['latency_p95']} % "
            f"| {e['rps']} % | {c['max_error_rate_diff_points']} points | "
            f"{c['status_agreement']} |"
        )
    for r in results:
        if r["code"] == "V10" and "error" not in r:
            a, b = r["recovered_after_s"], r["transaction_errors_while_down"]
            lines += [
                "",
                f"**V10 {r['title']}.** Transaction errors while the account service was "
                f"down: predicted {b['predicted']}, measured {b['measured']}. Errors below 1 % "
                f"again after the restart: predicted after {a['predicted']} s, measured after "
                f"{a['measured']} s ({a['note']}).",
            ]
    lines += ["", "## Per service", ""]
    for r in results:
        if "error" in r or r["code"] == "V10":
            continue
        lines += [
            f"### {r['code']} {r['title']}",
            "",
            "| Service | Status (pred / meas) | Mean ms (pred / meas) | p95 ms | Requests/s | "
            "Errors |",
            "|---|---|---|---|---|---|",
        ]
        for s, x in r["comparison"]["services"].items():

            def pm(k, f="{:.1f}", x=x):
                p, m = x[k]["predicted"], x[k]["measured"]
                a = f.format(p) if p is not None else "–"
                b = f.format(m) if m is not None else "–"
                return f"{a} / {b}"

            lines.append(
                f"| {s.replace('bank-', '')} | {x['status']['predicted']} / "
                f"{x['status']['measured']} | {pm('latency_mean_ms')} | {pm('latency_ms')} "
                f"| {pm('rps')} | {pm('error_rate', '{:.3f}')} |"
            )
        lines.append("")
    lines += [
        "Not validated here: network congestion and added servers have no equivalent in a "
        "bank of local processes. Their simulation rests on the same mechanisms (call delays; "
        "replicas with their own slots and CPU), which the experiments above exercise.",
        "",
    ]
    out.with_suffix(".md").write_text("\n".join(lines), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    sys.exit(main())
