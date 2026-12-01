import { create } from "zustand";
import { useView } from "./view";
import { enter, useWhatIf, type Change, type Run } from "./whatif";

/** Configuration optimisation (NSGA-II) and self-calibration (RLS). Recommendations only: the page
 *  never applies a configuration; it can only show one in the what-if mode. */

export const OBJECTIVES = ["latency_ms", "cost", "utilization", "failure_risk", "unavailability"] as const;
export type Objective = (typeof OBJECTIVES)[number];
export type Objectives = Record<Objective, number>;

export interface ServiceConfig { replicas: number; slots: number; cpu: number; memory: number }
export interface Candidate {
  id: string;
  objectives: Objectives;
  config: { services: Record<string, ServiceConfig>; servers: number };
  changes: Change[];
  differences: string[];
  feasible: boolean;
}
export interface Recommendation extends Candidate {
  priority: "cheapest" | "fastest" | "resilient" | "balanced";
  title: string;
  tradeoffs: string[];
}
export interface Optimization {
  id: string;
  created_at: string;
  settings: { peak_factor: number; max_cost: number; min_availability: number; duration_s: number };
  evaluations: number;
  pop_size: number;
  generations: number;
  current: Candidate & { dominated_by: number };
  front: Candidate[];
  recommendations: Recommendation[];
  history: { generation: number; front: number; evaluations: number; hypervolume: number }[];
  note: string;
  calibration?: { mean_pct: number | null; p95_pct: number | null } | null;
}
export interface Job {
  id: string; status: "calibrating" | "running" | "done" | "failed"; generation: number; generations: number;
  evaluations: number; pop_size: number; result_id: string | null; error: string | null;
}
export interface CalibrationEvent {
  id: string; ts: string; accepted: boolean; reason: string; eligible: string[];
  error_before?: { latency_mape: number | null; cpu_mae_points: number | null };
  error_after?: { latency_mape: number | null; cpu_mae_points: number | null };
}
export interface CalibrationInfo {
  cycles: number;
  params: { services: Record<string, { own_ms: number; own_ms_per_rps: number; cpu_ms: number; idle_cpu_pct: number }> } | null;
  events: CalibrationEvent[];
}

export interface OptSettings { peak_factor: number; max_cost: number; min_availability: number; pop_size: number; generations: number }

interface Store {
  settings: OptSettings;
  job: Job | null;
  result: Optimization | null;
  selected: string | null;
  calibration: CalibrationInfo | null;
  cycling: boolean;
  error: string | null;
}

export const useOptimize = create<Store>(() => ({
  settings: { peak_factor: 3, max_cost: 2500, min_availability: 0.99, pop_size: 24, generations: 10 },
  job: null, result: null, selected: null, calibration: null, cycling: false, error: null,
}));

export const LABEL: Record<Objective, string> = {
  latency_ms: "p95 at peak", cost: "cost / month", utilization: "utilisation",
  failure_risk: "lost if a replica fails", unavailability: "failed requests",
};
export const fmtObjective = (k: Objective, v: number | null | undefined): string => {
  if (v === null || v === undefined) return "–";
  switch (k) {
    case "latency_ms": return `${Math.round(v)} ms`;
    case "cost": return `${Math.round(v)} USD`;
    case "utilization": return `${Math.round(v * 100)} %`;
    case "failure_risk": return `${(v * 100).toFixed(1)} %`;
    case "unavailability": return `${(v * 100).toFixed(2)} %`;
  }
};

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(`/api/v2${path}`, init);
  if (!r.ok) {
    let why = `${r.status}`;
    try {
      const b = await r.json();
      why = typeof b.detail === "string" ? b.detail : JSON.stringify(b.detail).slice(0, 200);
    } catch { /* not json */ }
    throw new Error(why);
  }
  return (await r.json()) as T;
}

let polling: ReturnType<typeof setInterval> | null = null;

export async function startOptimization(): Promise<void> {
  const { settings, job } = useOptimize.getState();
  if (job && (job.status === "running" || job.status === "calibrating")) return;
  useOptimize.setState({ error: null });
  try {
    const j = await call<Job>("/optimize", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(settings) });
    useOptimize.setState({ job: j });
    poll(j.id);
  } catch (e) {
    useOptimize.setState({ error: `Optimisation: ${(e as Error).message}` });
  }
}

function poll(id: string): void {
  if (polling) clearInterval(polling);
  polling = setInterval(async () => {
    try {
      const j = await call<Job>(`/optimize/jobs/${id}`);
      useOptimize.setState({ job: j });
      if (j.status === "done" && j.result_id) {
        clearInterval(polling!);
        polling = null;
        await openOptimization(j.result_id);
      } else if (j.status === "failed") {
        clearInterval(polling!);
        polling = null;
        useOptimize.setState({ error: `Optimisation failed: ${j.error}` });
      }
    } catch { /* try again */ }
  }, 1000);
}

export async function openOptimization(id: string): Promise<void> {
  try {
    const result = await call<Optimization>(`/optimize/runs/${id}`);
    useOptimize.setState({ result, selected: result.recommendations.find((r) => r.priority === "balanced")?.id ?? null });
  } catch (e) {
    useOptimize.setState({ error: (e as Error).message });
  }
}

export async function latestOptimization(): Promise<void> {
  try {
    const list = await call<{ id: string }[]>("/optimize/runs?limit=1");
    if (list[0] && !useOptimize.getState().result) await openOptimization(list[0].id);
  } catch { /* none yet */ }
}

export function candidate(o: Optimization | null, id: string | null): Candidate | null {
  if (!o || !id) return null;
  return o.recommendations.find((r) => r.id === id) ?? o.front.find((c) => c.id === id) ?? (o.current.id === id ? o.current : null);
}

/** Shows a configuration in the 3D what-if mode, against the current one, both at peak load. */
export async function inspect(c: Candidate, title: string): Promise<void> {
  const o = useOptimize.getState().result;
  const load: Change = { type: "load_increase", factor: o?.settings.peak_factor ?? 3 };
  enter();
  useView.getState().set({ bottom: true, bottomTab: "whatif" });
  useWhatIf.setState({ running: true, error: null, changes: [...c.changes, load], name: title });
  try {
    const r = await fetch("/api/v2/whatif/run", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: title.slice(0, 120), changes: [...c.changes, load], baseline_changes: [load], duration_s: 90, warmup_s: 10 }),
    });
    if (!r.ok) throw new Error(`${r.status}`);
    const run = (await r.json()) as Run;
    useWhatIf.setState({ run, side: "alternative", at: run.alternative.timeline.t.length - 1 });
  } catch (e) {
    useWhatIf.setState({ error: `Inspection: ${(e as Error).message}` });
  } finally {
    useWhatIf.setState({ running: false });
  }
}

// ---------------------------------------------------------------- self-calibration
export async function loadCalibration(): Promise<void> {
  try {
    useOptimize.setState({ calibration: await call<CalibrationInfo>("/whatif/calibration") });
  } catch { /* the panel says so */ }
}

export async function calibrateNow(): Promise<void> {
  useOptimize.setState({ cycling: true, error: null });
  try {
    await call("/whatif/calibration/cycle?seconds=20", { method: "POST" });
    await loadCalibration();
  } catch (e) {
    useOptimize.setState({ error: `Self-calibration: ${(e as Error).message}` });
  } finally {
    useOptimize.setState({ cycling: false });
  }
}
