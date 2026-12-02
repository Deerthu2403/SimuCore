"""Self-calibration on the real simulated bank: does RLS make the model predict better?

    backend/.venv/Scripts/python backend/live/selfcal_live.py          about 20 minutes

Needs the Docker stack and a stopped bank. Synthetic data and traffic only.

1. The bank runs at 10 requests/s; the backend calibrates the model once (batch, Phase 8). That
   model is kept unchanged: the *static* model.
2. Learning: the workload steps through 10, 20, 30, 20, 10, 30 requests/s; at each step two RLS
   cycles run through the API (predicted against measured, eligible parameters updated).
3. The *self-calibrated* model is taken at that point and kept unchanged.
4. Test, at loads never used for learning (15 and 25 requests/s): both models predict the
   measured situation; their errors are compared.

Results: backend/results/selfcal_live.json and .md.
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
sys.path.insert(0, str(ROOT / "backend"))

from app.calibration.selfcal import SelfCalibrator, eligible, measured_ingress  # noqa: E402
from app.whatif.state import VirtualState  # noqa: E402

BANK = ROOT / "banking-sim"
BANK_PY = BANK / ".venv" / "Scripts" / "python.exe"
API = "http://127.0.0.1:8000"
LEARN = [10, 20, 30, 20, 10, 30]
TEST = [15, 25]
http = httpx.Client(timeout=180, trust_env=False)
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
    stop()
    load = subprocess.Popen(
        [str(BANK_PY), "bankctl.py", "workload", "normal", "--rps", str(rps), "--duration", "7200"],
        cwd=BANK,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def stop() -> None:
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


def wait(f, seconds: float) -> None:
    t0 = time.monotonic()
    while not f():
        if time.monotonic() - t0 > seconds:
            raise TimeoutError("the bank is not healthy")
        time.sleep(2)


def measure(seconds: float = 30) -> tuple[dict, dict]:
    comps: dict[str, dict[str, list[float]]] = {}
    links: dict[str, dict[str, list[float]]] = {}
    status: dict[str, list[str]] = {}
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        t = twin()
        for c in t["components"]:
            status.setdefault(c["id"], []).append(c["status"])
            for k, v in c["metrics"].items():
                comps.setdefault(c["id"], {}).setdefault(k, []).append(v)
        for k in t["links"]:
            for m, v in k["metrics"].items():
                if v is not None:
                    links.setdefault(k["id"], {}).setdefault(m, []).append(v)
        time.sleep(2)
    avg = lambda d: {o: {k: statistics.fmean(v) for k, v in m.items()} for o, m in d.items()}  # noqa: E731
    comp = avg(comps)
    for cid, st in status.items():
        comp.setdefault(cid, {})["status"] = max(set(st), key=st.count)
    return comp, avg(links)


def state() -> VirtualState:
    return VirtualState.from_view(http.get(f"{API}/api/v2/whatif/state").raise_for_status().json())


def score(model: VirtualState, comp: dict, links: dict) -> dict:
    cal = SelfCalibrator(duration_s=120)
    w = model.copy()
    w.ingress = measured_ingress(w, comp, links) or w.ingress
    sids = [s for s in w.services if eligible(comp.get(s, {}))]
    return cal.errors(cal.predict(w), comp, links, sids)


def main() -> int:
    if any(r["live"] != "stopped" for r in json.loads(ctl("status", "--json"))):
        sys.exit("The bank is running. Stop it first: bankctl.py down")
    ctl("reset")
    ctl("up")
    workload(10)
    out: dict = {
        "run_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cycles": [],
        "test": [],
    }
    try:
        wait(healthy, 240)
        time.sleep(40)
        r = http.post(f"{API}/api/v2/whatif/calibrate", params={"seconds": 30})
        r.raise_for_status()
        static = state()
        out["batch_calibration"] = static.calibration.get("error")
        print("batch calibration", out["batch_calibration"], flush=True)
        for rps in LEARN:
            workload(rps)
            time.sleep(25)
            for _ in range(2):
                ev = http.post(
                    f"{API}/api/v2/whatif/calibration/cycle", params={"seconds": 20}
                ).json()
                out["cycles"].append(
                    {
                        "rps": rps,
                        "accepted": ev.get("accepted"),
                        "reason": ev.get("reason"),
                        "before": (ev.get("error_before") or {}).get("latency_mape"),
                        "after": (ev.get("error_after") or {}).get("latency_mape"),
                    }
                )
                print(rps, out["cycles"][-1], flush=True)
        learned = state()  # taken now: the background loop may go on learning afterwards
        out["learned_params"] = {
            sid: {
                "own_ms": round(s.own_ms, 3),
                "own_ms_per_rps": round(s.own_ms_per_rps, 4),
                "idle_cpu_pct": round(s.idle_cpu_pct, 3),
                "cpu_ms": round(s.cpu_ms, 3),
            }
            for sid, s in learned.services.items()
        }
        out["static_params"] = {
            sid: {"own_ms": round(s.own_ms, 3), "cpu_ms": round(s.cpu_ms, 3)}
            for sid, s in static.services.items()
        }
        for rps in TEST:
            workload(rps)
            time.sleep(25)
            comp, links = measure(30)
            a, b = score(static, comp, links), score(learned, comp, links)
            out["test"].append({"rps": rps, "static": a, "self_calibrated": b})
            print(
                "test",
                rps,
                "static",
                a["latency_mape"],
                a["cpu_mae_points"],
                "self-calibrated",
                b["latency_mape"],
                b["cpu_mae_points"],
                flush=True,
            )
        hist = http.get(f"{API}/api/v2/whatif/calibration/history", params={"minutes": 120})
        out["stored_events"] = len(hist.json()) if hist.status_code == 200 else None
    finally:
        stop()
        ctl("down")
    write(out)
    return 0


def write(res: dict) -> None:
    out = ROOT / "backend" / "results" / "selfcal_live"
    out.with_suffix(".json").write_text(
        json.dumps(res, indent=1, default=str) + "\n", encoding="utf-8", newline="\n"
    )
    cyc = res["cycles"]
    acc = sum(1 for c in cyc if c["accepted"])
    lines = [
        "# Self-calibration on the simulated bank",
        "",
        f"Run at {res['run_at']}. Batch calibration at 10 requests/s (Phase 8): "
        f"{res.get('batch_calibration')}. Then RLS learned during workload steps {LEARN} "
        f"requests/s ({len(cyc)} cycles, {acc} accepted); both models were then tested at "
        f"{TEST} requests/s, loads not used for learning. Generated by "
        "`backend/live/selfcal_live.py`.",
        "",
        "| Load | Mean latency error, static | self-calibrated | CPU error (points), static | "
        "self-calibrated |",
        "|---|---|---|---|---|",
    ]
    for t in res["test"]:
        a, b = t["static"], t["self_calibrated"]
        lines.append(
            f"| {t['rps']} req/s | {a['latency_mape']:.1%} | {b['latency_mape']:.1%} | "
            f"{a['cpu_mae_points']:.2f} | {b['cpu_mae_points']:.2f} |"
        )
    lines += [
        "",
        "## Learning cycles",
        "",
        "| Load | Accepted | Error before | Error after | Reason |",
        "|---|---|---|---|---|",
    ]
    for c in cyc:
        pct = lambda v: f"{v:.1%}" if isinstance(v, int | float) else "–"  # noqa: E731
        lines.append(
            f"| {c['rps']} | {c['accepted']} | {pct(c['before'])} | {pct(c['after'])} | "
            f"{c['reason']} |"
        )
    lines += [
        "",
        f"Calibration events stored in PostgreSQL during the run: {res.get('stored_events')}.",
        "",
    ]
    out.with_suffix(".md").write_text("\n".join(lines), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    sys.exit(main())
