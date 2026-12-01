"""The optimisation as a report: trade-offs first, then the configurations."""

from __future__ import annotations

import json

from app.optimize.problem import LABELS, OBJECTIVES

FMT = {
    "latency_ms": "{:.0f} ms",
    "cost": "{:.0f} USD",
    "utilization": "{:.0%}",
    "failure_risk": "{:.1%}",
    "unavailability": "{:.2%}",
}


def fmt(k: str, v: float | None) -> str:
    return "–" if v is None else FMT[k].format(v)


def markdown(r: dict) -> str:
    s = r["settings"]
    lines = [
        "# Configuration optimisation (NSGA-II)",
        "",
        f"{r['created_at']} · {r['evaluations']} configurations simulated "
        f"({r['pop_size']} per generation, {r['generations']} generations, "
        f"seed {r.get('seed', '–')}).",
        f"Peak load ×{s['peak_factor']:g}, budget {s['max_cost']:.0f} USD/month, availability "
        f"target {s['min_availability']:.1%}.",
        "",
        "**Recommendations only. Nothing has been changed in the bank.** No configuration is best "
        "in every objective: each recommendation below is the best for one priority and gives "
        "something up for it.",
        "",
        "| | " + " | ".join(LABELS[k] for k in OBJECTIVES) + " |",
        "|---|" + "---|" * len(OBJECTIVES),
        "| **current** | "
        + " | ".join(fmt(k, r["current"]["objectives"][k]) for k in OBJECTIVES)
        + " |",
    ]
    for x in r["recommendations"]:
        lines.append(
            f"| {x['priority']} | "
            + " | ".join(fmt(k, x["objectives"][k]) for k in OBJECTIVES)
            + " |"
        )
    n = r["current"].get("dominated_by", 0)
    lines += [
        "",
        f"The current configuration is beaten in every objective at once by {n} of the "
        f"{len(r['front'])} configurations on the Pareto front."
        if n
        else f"No configuration on the Pareto front ({len(r['front'])}) beats the current one in "
        "every objective at once: every improvement costs something.",
        "",
    ]
    for x in r["recommendations"]:
        lines += [f"## {x['priority'].capitalize()}: {x['title']}", ""]
        lines += [f"* {t}" for t in x["tradeoffs"]]
        lines += ["", "Changes against the current configuration:", ""]
        lines += [f"* {d}" for d in x["differences"]] or ["* none"]
        lines.append("")
    lines += [
        "## How it was evaluated",
        "",
        "Each configuration was simulated (docs/14) at the measured load, at peak load, and "
        "with one replica of each critical service failing in turn. Costs come from an "
        "illustrative price list, not a quote. The model's accuracy and its known limits "
        "(docs/14, docs/15) apply to every number here.",
        "",
    ]
    return "\n".join(lines)


def json_report(r: dict) -> str:
    return json.dumps(
        {
            k: r.get(k)
            for k in (
                "id",
                "created_at",
                "settings",
                "evaluations",
                "current",
                "recommendations",
                "history",
            )
        },
        indent=1,
        default=str,
    )
