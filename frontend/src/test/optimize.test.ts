import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { candidate, fmtObjective, type Candidate, type Optimization } from "../twin/optimize";

const cand = (id: string, cost: number): Candidate => ({
  id, objectives: { latency_ms: 200, cost, utilization: 0.2, failure_risk: 0.1, unavailability: 0 },
  config: { services: {}, servers: 1 }, changes: [], differences: [], feasible: true,
});

const opt = (): Optimization => ({
  id: "o", created_at: "", evaluations: 10, pop_size: 8, generations: 1, note: "",
  settings: { peak_factor: 3, max_cost: 1000, min_availability: 0.99, duration_s: 40 },
  current: { ...cand("now", 300), dominated_by: 0 },
  front: [cand("a", 200), cand("b", 400)],
  recommendations: [{ ...cand("a", 200), priority: "cheapest", title: "", tradeoffs: [] }],
  history: [],
});

describe("optimisation helpers", () => {
  it("finds a candidate wherever it is", () => {
    expect(candidate(opt(), "a")?.objectives.cost).toBe(200);
    expect(candidate(opt(), "b")?.objectives.cost).toBe(400);
    expect(candidate(opt(), "now")?.id).toBe("now");
    expect(candidate(opt(), "x")).toBeNull();
    expect(candidate(null, "a")).toBeNull();
  });
  it("writes objectives in their units", () => {
    expect(fmtObjective("latency_ms", 211.4)).toBe("211 ms");
    expect(fmtObjective("cost", 276.8)).toBe("277 USD");
    expect(fmtObjective("failure_risk", 0.3669)).toBe("36.7 %");
    expect(fmtObjective("unavailability", 0.0012)).toBe("0.12 %");
    expect(fmtObjective("utilization", null)).toBe("–");
  });
  it("never applies anything: the page only reads optimisations and shows them in what-if mode", () => {
    for (const f of ["../twin/optimize.ts", "../ui/Optimize.tsx"]) {
      const s = readFileSync(new URL(f, import.meta.url), "utf-8");
      expect(s).not.toMatch(/Math\.random/);
      expect(s).not.toMatch(/["'`]bank-[a-z]+["'`]/);
      expect(s).not.toMatch(/bankctl|:81\d\d|\/control/); // no way to the bank
    }
  });
});
