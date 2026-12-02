"""How quickly the platform itself answers, under the normal workload.

    backend/.venv/Scripts/python experiments/platform_perf.py      about 3 minutes

Needs the Docker stack and a stopped bank (it starts the bank and a workload of 10 requests/s).
Results: experiments/results/platform.json.
"""

from __future__ import annotations

import asyncio
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

import httpx
import websockets

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from simucore_session import login, ws_headers

BANK = ROOT / "banking-sim"
BANK_PY = BANK / ".venv" / "Scripts" / "python.exe"


def pctl(xs: list[float], q: float) -> float:
    s = sorted(xs)
    return round(s[min(len(s) - 1, int(q * len(s)))], 2)


def timed(c: httpx.Client, url: str, n: int) -> dict:
    t = []
    for _ in range(n):
        t0 = time.perf_counter()
        c.get(url).raise_for_status()
        t.append((time.perf_counter() - t0) * 1000)
    return {"n": n, "p50_ms": pctl(t, 0.5), "p95_ms": pctl(t, 0.95), "max_ms": round(max(t), 2)}


async def stream(headers: dict, seconds: float) -> dict:
    t0 = time.perf_counter()
    async with websockets.connect("ws://127.0.0.1:8080/ws/v2/twin", max_size=2**23,
                                  additional_headers=headers) as ws:
        first = json.loads(await ws.recv())
        snap_ms = (time.perf_counter() - t0) * 1000
        sizes, n = [], 0
        end = time.perf_counter() + seconds
        while time.perf_counter() < end:
            raw = await asyncio.wait_for(ws.recv(), 10)
            m = json.loads(raw)
            if m["type"] == "delta":
                n += 1
                sizes.append(len(raw))
    return {"first_snapshot_ms": round(snap_ms, 1), "snapshot_type": first["type"],
            "deltas_per_s": round(n / seconds, 2), "delta_bytes_median": statistics.median(sizes)
            if sizes else None}


def main() -> int:
    subprocess.run([str(BANK_PY), "bankctl.py", "reset"], cwd=BANK, check=True, capture_output=True)
    subprocess.run([str(BANK_PY), "bankctl.py", "up"], cwd=BANK, check=True, capture_output=True)
    load = subprocess.Popen([str(BANK_PY), "bankctl.py", "workload", "normal", "--rps", "10",
                             "--duration", "600"], cwd=BANK, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        time.sleep(60)
        t0 = time.perf_counter()
        c = login(httpx.Client(trust_env=False, timeout=30), "http://127.0.0.1:8080")
        out = {"sign_in_ms": round((time.perf_counter() - t0) * 1000, 1)}
        out["twin_direct"] = timed(c, "http://127.0.0.1:8000/api/v2/twin", 200)
        out["twin_through_nginx"] = timed(c, "http://127.0.0.1:8080/api/v2/twin", 200)
        out["component"] = timed(c, "http://127.0.0.1:8080/api/v2/twin/components/bank-account", 200)
        out["monitoring_through_nginx"] = timed(
            c, "http://127.0.0.1:8080/monitoring/api/v1/metrics/catalog", 100)
        out["websocket"] = asyncio.run(stream(ws_headers(c), 60))
    finally:
        subprocess.run(["taskkill", "/PID", str(load.pid), "/T", "/F"], capture_output=True,
                       check=False)
        subprocess.run([str(BANK_PY), "bankctl.py", "down"], cwd=BANK, capture_output=True,
                       check=False)
    (ROOT / "experiments/results/platform.json").write_text(json.dumps(out, indent=1) + "\n",
                                                           encoding="utf-8", newline="\n")
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
