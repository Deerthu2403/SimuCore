"""Baseline against alternative: statuses of the virtual components, differences, a report.

Both runs use the same virtual state and the same random numbers (common random numbers), so a
difference comes from the changes, not from chance.
"""

from __future__ import annotations

import json

from app.whatif.state import VirtualState

#: the twin's six statuses, decided from simulated values (documented in docs/14)
RULES = {
    "failed": "unreachable most of the time, or at least half of its requests fail",
    "overloaded": "at least 90 % of its worker slots busy, or requests wait or are turned away",
    "warning": "at least 5 % of requests fail, or the p95 latency is at least twice the baseline's "
    "and 50 ms more",
    "healthy": "none of these",
}


def status(s: dict, base: dict | None) -> str:
    if s.get("down_share", 0) >= 0.5 or (s.get("rps", 0) > 0 and s.get("error_rate", 0) >= 0.5):
        return "failed"
    rejected = sum(
        v for k, v in (s.get("rejected") or {}).items() if k in ("queue_full", "no_slot")
    )
    if s.get("utilization", 0) >= 0.9 or (s.get("queue_mean") or 0) >= 1 or rejected > 0:
        return "overloaded"
    p95, b95 = s.get("latency_ms"), (base or {}).get("latency_ms")
    if s.get("error_rate", 0) >= 0.05 or (p95 and b95 and p95 >= 2 * b95 and p95 - b95 >= 50):
        return "warning"
    return "healthy"


def timeline_status(tl: dict, base: dict | None, window: int = 3) -> list[str]:
    """Status at each moment, judged over the last ``window`` buckets (6 s by default): one 2 s
    bucket holds too few requests of a quiet service to say anything on its own."""
    out = []
    for i in range(len(tl["rps"])):
        lo = max(0, i - window + 1)
        span = range(lo, i + 1)
        n = sum(tl["rps"][j] for j in span)
        lat = [tl["latency_ms"][j] for j in span if tl["latency_ms"][j] is not None]
        out.append(
            status(
                {
                    "down_share": sum(tl["down"][j] for j in span) / len(span),
                    "rps": n / len(span),
                    "error_rate": (sum(tl["error_rate"][j] * tl["rps"][j] for j in span) / n)
                    if n
                    else 0.0,
                    "utilization": sum(tl["utilization"][j] for j in span) / len(span),
                    "queue_mean": sum(tl["queue"][j] for j in span) / len(span),
                    "latency_ms": max(lat) if lat else None,
                },
                base,
            )
        )
    return out


def annotate(result: dict, baseline: dict | None) -> dict:
    """Adds statuses to a result, judged against the baseline (or itself)."""
    ref = (baseline or result)["summary"]["services"]
    for sid, s in result["summary"]["services"].items():
        s["status"] = status(s, ref.get(sid))
        result["timeline"]["services"][sid]["status"] = timeline_status(
            result["timeline"]["services"][sid], ref.get(sid)
        )
    return result


QUANTITIES = [
    ("rps", "requests/s", 1),
    ("error_rate", "error rate", -1),
    ("latency_mean_ms", "mean latency ms", -1),
    ("latency_ms", "p95 latency ms", -1),
    ("utilization", "slots busy", -1),
    ("queue_mean", "waiting requests", -1),
    ("cpu_pct", "CPU %", -1),
    ("mem_pct", "memory %", -1),
]


def _delta(a, b):
    if a is None or b is None:
        return None
    return round(b - a, 4)


def compare(state: VirtualState, baseline: dict, alternative: dict) -> dict:
    services = {}
    for sid, b in baseline["summary"]["services"].items():
        a = alternative["summary"]["services"].get(sid, {})
        services[sid] = {
            "name": state.services[sid].title if sid in state.services else sid,
            "baseline_status": b.get("status"),
            "alternative_status": a.get("status"),
            **{
                k: {
                    "baseline": b.get(k),
                    "alternative": a.get(k),
                    "change": _delta(b.get(k), a.get(k)),
                }
                for k, _, _ in QUANTITIES
            },
        }
    be, ae = baseline["summary"]["entry"], alternative["summary"]["entry"]
    entry = {
        k: {"baseline": be.get(k), "alternative": ae.get(k), "change": _delta(be.get(k), ae.get(k))}
        for k in (
            "requests_per_s",
            "throughput_per_s",
            "success_rate",
            "latency_mean_ms",
            "latency_ms",
        )
    }
    worse = [
        sid
        for sid, x in services.items()
        if RANK[x["alternative_status"]] > RANK[x["baseline_status"]]
    ]
    better = [
        sid
        for sid, x in services.items()
        if RANK[x["alternative_status"]] < RANK[x["baseline_status"]]
    ]
    return {
        "entry": entry,
        "services": services,
        "worse": worse,
        "better": better,
        "verdict": verdict(entry, worse, better),
    }


RANK = {"healthy": 0, "warning": 1, "overloaded": 2, "failed": 3, None: 0}


def verdict(entry: dict, worse: list[str], better: list[str]) -> str:
    sr, p95 = entry["success_rate"], entry["latency_ms"]
    parts = []
    if sr["baseline"] is not None and sr["alternative"] is not None:
        d = (sr["alternative"] - sr["baseline"]) * 100
        if abs(d) >= 0.5:
            parts.append(f"{abs(d):.1f} points {'more' if d > 0 else 'fewer'} successful requests")
    if p95["baseline"] and p95["alternative"]:
        r = p95["alternative"] / p95["baseline"]
        if r >= 1.1 or r <= 0.9:
            parts.append(f"p95 latency x{r:.2f}")
    if worse:
        parts.append(f"{len(worse)} component(s) in a worse state")
    if better:
        parts.append(f"{len(better)} in a better state")
    return "; ".join(parts) or "no notable difference"


def fmt(v, k=""):
    if v is None:
        return "–"
    if k in ("error_rate", "success_rate", "utilization"):
        return f"{v * 100:.1f} %"
    return f"{v:g}" if isinstance(v, int) else f"{v:.1f}"


def markdown(run: dict) -> str:
    c = run["comparison"]
    lines = [
        f"# What-if: {run['scenario']['name']}",
        "",
        f"Simulated {run['scenario']['duration_s']:g} s (first {run['scenario']['warmup_s']:g} s "
        f"not counted), seed {run['scenario']['seed']}, virtual state from "
        f"{run['state']['source']} ({run['state'].get('taken_at') or 'no time'}). "
        "Nothing in the real bank was changed.",
        "",
        f"**{c['verdict']}**",
        "",
        "## Changes",
        "",
    ]
    lines += [
        f"* `{ch['type']}` " + ", ".join(f"{k}={v}" for k, v in ch.items() if k != "type")
        for ch in run["scenario"]["changes"]
    ] or ["* none"]
    lines += [
        "",
        "## Customers (requests from outside)",
        "",
        "| | Baseline | Alternative |",
        "|---|---|---|",
    ]
    for k, label in [
        ("requests_per_s", "requests/s"),
        ("throughput_per_s", "successful/s"),
        ("success_rate", "success rate"),
        ("latency_mean_ms", "mean latency ms"),
        ("latency_ms", "p95 latency ms"),
    ]:
        x = c["entry"][k]
        lines.append(f"| {label} | {fmt(x['baseline'], k)} | {fmt(x['alternative'], k)} |")
    lines += [
        "",
        "## Services",
        "",
        "| Service | Status | Requests/s | Errors | p95 ms | Slots busy | Waiting | CPU % |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for x in c["services"].values():

        def pair(k, x=x):
            return f"{fmt(x[k]['baseline'], k)} → {fmt(x[k]['alternative'], k)}"

        lines.append(
            f"| {x['name']} | {x['baseline_status']} → {x['alternative_status']} | "
            f"{pair('rps')} | {pair('error_rate')} | {pair('latency_ms')} | "
            f"{pair('utilization')} | {pair('queue_mean')} | {pair('cpu_pct')} |"
        )
    if run["state"].get("notes"):
        lines += ["", "## Notes on the virtual state", ""] + [
            f"* {n}" for n in run["state"]["notes"]
        ]
    cal = run["state"].get("calibration") or {}
    if cal.get("error"):
        lines += [
            "",
            f"Calibration: simulated mean latency within {cal['error']['mean_pct']} % "
            f"of the measured one on average (p95 within {cal['error']['p95_pct']} %).",
        ]
    lines += [
        "",
        "Statuses: " + "; ".join(f"{k}: {v}" for k, v in RULES.items()) + ".",
        "A simulation is an estimate from a model calibrated on measurements; see "
        "docs/14-whatif-simulation.md for what it does not model.",
        "",
    ]
    return "\n".join(lines)


def json_report(run: dict) -> str:
    """The comparison and both summaries, without the timelines."""
    return json.dumps(
        {
            "id": run["id"],
            "created_at": run.get("created_at"),
            "scenario": run["scenario"],
            "comparison": run["comparison"],
            "baseline": run["baseline"]["summary"],
            "alternative": run["alternative"]["summary"],
            "calibration": run["state"].get("calibration"),
            "notes": run["state"].get("notes"),
        },
        indent=1,
        default=str,
    )
