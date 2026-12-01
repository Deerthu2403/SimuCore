import { readFileSync } from "node:fs";
import { describe as group, expect, it } from "vitest";
import { World, type ViewInput } from "../scene/world";
import { apply, type Mirror } from "../twin/mirror";
import { describe, placement, virtualMirror, VIRTUAL_COLOR, type Run, type SimResult } from "../twin/whatif";
import { STATUS } from "../twin/format";
import { AI_COLOR } from "../twin/ai";
import { IMPACT_COLOR } from "../twin/impact";
import type { Status } from "../twin/types";
import { bank, component, message } from "./fixtures";

const live = (): Mirror => {
  const b = bank();
  b.components[1] = { ...b.components[1], insight: null, impact: { role: "predicted", impact: 0.5, level: "high", score: 1, steps: 1, chain: ["b", "a"], links: ["a->b"], origins: ["b"] } };
  const r = apply(null, message("snapshot", 1, b.components, b.links));
  if (!r.ok) throw new Error(r.why);
  return r.mirror;
};

/** Two moments of a simulation: everything healthy, then b failed. */
function result(failedAt: Status = "failed", hosts: SimResult["hosts"] = { host: { cores: 8, virtual: false, processes: 3 } }): SimResult {
  const tl = (st: Status[]) => ({ rps: [5, 5], error_rate: [0, 0.6], latency_ms: [20, 400], utilization: [0.1, 0.4], queue: [0, 1], cpu_pct: [5, 9], mem_pct: [20, 20], down: [0, 0], status: st });
  return {
    summary: {
      services: {},
      links: {},
      entry: { requests_per_s: 5, throughput_per_s: 4, success_rate: 0.8, latency_mean_ms: 30, latency_ms: 90, timeline: { throughput_per_s: [5, 2], success_rate: [1, 0.4], latency_ms: [50, 900] } },
    },
    timeline: {
      t: [2, 4],
      services: { a: tl(["healthy", "warning"]), b: tl(["healthy", failedAt]) },
      links: { "a->b": { calls_per_s: [3, 3], failure_rate: [0, 1], circuit: [0, 2] } },
    },
    hosts, wall_s: 0.1, events: 10,
  };
}

function run(over: Partial<Run> = {}): Run {
  const r = result();
  return {
    id: "r1", created_at: "", comparison: { verdict: "", worse: [], better: [], entry: {} as Run["comparison"]["entry"], services: {} },
    scenario: { name: "x", changes: [], duration_s: 4, warmup_s: 0, seed: 1, bucket_s: 2 },
    state: { source: "twin", taken_at: null, notes: [], calibration: {}, ingress: {}, services: { b: { hosts: ["host"], replicas: 1, slots: 4, title: "b", name: "b" } }, hosts: { host: { id: "host", name: "Host", cores: 8, virtual: false } } },
    baseline: result("healthy"), alternative: r, ...over,
  };
}

group("virtual mirror", () => {
  it("shows the simulated moment and leaves the live mirror alone", () => {
    const m = live();
    const before = JSON.stringify(m);
    const v = virtualMirror(m, run(), "alternative", 1);
    expect(v.components.b.status).toBe("failed");
    expect(v.components.a.status).toBe("warning");
    expect(v.components.b.display.load).toBe(0.4);
    expect(v.components.b.metrics.latency_ms).toBe(400);
    expect(v.links["a->b"].status).toBe("failed");
    expect(v.links["a->b"].display.propagation).toBe(0);
    expect(v.components.entry.status).toBe("failed"); // 40 % of customers succeed
    expect(v.components.a.impact).toBeNull(); // no propagation overlay on a simulation
    expect(JSON.stringify(m)).toBe(before);
    expect(v.componentIds).toBe(m.componentIds); // same structure, same array
  });
  it("can show the baseline and any moment", () => {
    const v0 = virtualMirror(live(), run(), "alternative", 0);
    expect(v0.components.b.status).toBe("healthy");
    expect(virtualMirror(live(), run(), "baseline", 1).components.b.status).toBe("healthy");
    expect(virtualMirror(live(), run(), "alternative", 99).components.b.status).toBe("failed");
  });
  it("adds a virtual server with replicas, without moving the real racks", () => {
    const alt = result("failed", { host: { cores: 8, virtual: false, processes: 3 }, "virtual-server-1": { cores: 4, virtual: true, processes: 1 } });
    alt.summary.services = { b: { replicas: 2 } as SimResult["summary"]["services"][string] };
    const r = run({ alternative: alt, scenario: { name: "x", changes: [{ type: "add_server", services: ["b"], cores: 4 }], duration_s: 4, warmup_s: 0, seed: 1, bucket_s: 2 } });
    r.state.hosts["virtual-server-1"] = { id: "virtual-server-1", name: "Virtual server", cores: 4, virtual: true };
    const v = virtualMirror(live(), r, "alternative", 1);
    expect(v.componentIds.slice(-2)).toEqual(["virtual-server-1", "b--replica-2"]);
    expect(v.components["virtual-server-1"].attributes.virtual).toBe(true);
    expect(v.components["b--replica-2"].status).toBe("failed");
    expect(v.links["b--replica-2->virtual-server-1"].kind).toBe("hosted_on");
    // in the baseline the server does not exist
    expect(virtualMirror(live(), r, "baseline", 1).componentIds).not.toContain("b--replica-2");
    // the scene can draw it; the real rack keeps its place
    const w = new World();
    const view: ViewInput = { reach: null, mode: "normal", selected: null, selectedLink: null, hovered: null, hiddenTypes: new Set(), statusFilter: null, structural: false };
    w.sync(live());
    w.view(view);
    const x = w.nodes.get("b")!.toX;
    w.sync(v);
    w.view(view);
    expect(w.nodes.has("b--replica-2") && w.nodes.has("virtual-server-1")).toBe(true);
    expect(w.nodes.get("b")!.toX).toBe(x);
  });
  it("places replicas as the backend does", () => {
    const r = { state: run().state, scenario: { ...run().scenario, changes: [
      { type: "add_server" as const, services: ["b"] }, { type: "add_server" as const, services: ["c"] }, { type: "add_server" as const, services: ["b", "c"] }] } };
    expect(placement(r, "b")).toEqual(["host", "virtual-server-1", "virtual-server-3"]);
  });
  it("describes changes in words", () => {
    const names = { "bank-payment": component("bank-payment", { name: "Payment Gateway Service" }) };
    expect(describe({ type: "service_failure", service: "bank-payment", kind: "crash", at_s: 30 }, names)).toBe("Payment Gateway crashes from 30 s");
    expect(describe({ type: "load_increase", factor: 3 })).toBe("workload ×3");
    expect(describe({ type: "network_congestion", latency_ms: 50, loss: 0.05 })).toBe("network +50 ms, 5 % lost");
  });
  it("has a colour of its own", () => {
    const taken = [...Object.values(STATUS).map((s) => s.color), ...Object.values(AI_COLOR), IMPACT_COLOR].map((c) => c.toLowerCase());
    expect(taken).not.toContain(VIRTUAL_COLOR.toLowerCase());
  });
  it("names no component and invents no numbers", () => {
    for (const f of ["../ui/WhatIf.tsx", "../twin/whatif.ts"]) {
      const s = readFileSync(new URL(f, import.meta.url), "utf-8");
      expect(s).not.toMatch(/Math\.random/);
      expect(s).not.toMatch(/["'`]bank-[a-z]+["'`]/);
    }
  });
});
