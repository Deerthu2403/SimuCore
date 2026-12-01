import { create } from "zustand";
import type { Mirror } from "./mirror";
import { useTwin } from "./store";
import { useView } from "./view";
import type { Status, TwinComponent, TwinLink } from "./types";

/** What-if mode. Simulations run in the backend on a virtual copy of the infrastructure; the page
 *  shows their result in place of the live twin, clearly marked. Nothing here reaches the bank. */

export type ChangeType =
  | "service_failure" | "load_increase" | "database_slowdown" | "service_latency" | "cpu_overload"
  | "memory_exhaustion" | "network_congestion" | "add_server" | "resource_change" | "service_recovery";

export type Change = { type: ChangeType } & Record<string, unknown>;

export interface Scenario {
  name: string;
  changes: Change[];
  duration_s: number;
  warmup_s: number;
  seed: number;
  bucket_s: number;
}

interface ServiceSummary {
  rps: number; error_rate: number; latency_mean_ms: number | null; latency_ms: number | null;
  latency_p50_ms: number | null; latency_p99_ms: number | null; utilization: number; queue_mean: number;
  queue_max: number; cpu_pct: number; mem_pct: number; down_share: number; rejected: Record<string, number>;
  replicas: number; slots: number; status: Status;
}
interface ServiceTimeline {
  rps: number[]; error_rate: number[]; latency_ms: (number | null)[]; utilization: number[]; queue: number[];
  cpu_pct: number[]; mem_pct: number[]; down: number[]; status: Status[];
}
export interface SimResult {
  summary: {
    services: Record<string, ServiceSummary>;
    links: Record<string, { calls_per_s: number; failure_rate: number; latency_ms: number | null; circuit_open_share: number }>;
    entry: {
      requests_per_s: number; throughput_per_s: number; success_rate: number | null; latency_mean_ms: number | null; latency_ms: number | null;
      timeline: { throughput_per_s: number[]; success_rate: number[]; latency_ms: (number | null)[] };
    };
  };
  timeline: {
    t: number[];
    services: Record<string, ServiceTimeline>;
    links: Record<string, { calls_per_s: number[]; failure_rate: number[]; circuit: number[] }>;
  };
  hosts: Record<string, { cores: number; virtual: boolean; processes: number }>;
  wall_s: number;
  events: number;
}
type Pair = { baseline: number | null; alternative: number | null; change: number | null };
export interface Comparison {
  verdict: string;
  worse: string[];
  better: string[];
  entry: Record<"requests_per_s" | "throughput_per_s" | "success_rate" | "latency_mean_ms" | "latency_ms", Pair>;
  services: Record<string, { name: string; baseline_status: Status; alternative_status: Status } & Record<string, Pair | string>>;
}
export interface VirtualStateView {
  source: "twin" | "defaults";
  taken_at: string | null;
  notes: string[];
  calibration: { rounds?: number; error?: { mean_pct: number | null; p95_pct: number | null; rps_pct: number | null } };
  services: Record<string, { hosts: string[]; replicas: number; slots: number; title: string; name: string }>;
  hosts: Record<string, { id: string; name: string; cores: number; virtual: boolean }>;
  ingress: Record<string, number>;
}
export interface Run {
  id: string;
  created_at: string;
  scenario: Scenario;
  state: VirtualStateView;
  baseline: SimResult;
  alternative: SimResult;
  comparison: Comparison;
}
export interface RunListing {
  id: string; created_at: string; name: string; changes: Change[]; verdict: string;
  success_baseline: number | null; success_alternative: number | null; p95_baseline_ms: number | null; p95_alternative_ms: number | null;
}

export type Side = "baseline" | "alternative";

/** What the 3D scene shows right now: the live mirror, or a simulated moment. Labels and the
 *  inspector read it so that they always agree with the scene. */
export const useSceneMirror = create<{ mirror: Mirror | null; virtual: boolean }>(() => ({ mirror: null, virtual: false }));

/** The mirror the scene should show for the current state of what-if mode. */
export function sceneMirror(live: Mirror | null): { mirror: Mirror | null; virtual: boolean } {
  const w = useWhatIf.getState();
  if (!live || !w.active || !w.run) return { mirror: live, virtual: false };
  return { mirror: virtualMirror(live, w.run, w.side, w.at), virtual: true };
}

interface Store {
  active: boolean;
  changes: Change[];
  name: string;
  duration: number;
  running: boolean;
  calibrating: boolean;
  calibration: VirtualStateView | null;
  run: Run | null;
  side: Side;
  /** Index into the timeline; the scene shows that moment. */
  at: number;
  playing: boolean;
  runs: RunListing[];
  error: string | null;
}

export const useWhatIf = create<Store>(() => ({
  active: false, changes: [], name: "", duration: 120, running: false, calibrating: false, calibration: null,
  run: null, side: "alternative", at: 0, playing: false, runs: [], error: null,
}));

/** Not a status colour and not the AI's or the propagation's: the colour of what is not real. */
export const VIRTUAL_COLOR = "#7aa7ff";
const BASE = "/api/v2/whatif";

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(BASE + path, init);
  if (!r.ok) {
    let why = `${r.status}`;
    try {
      const body = await r.json();
      why = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail).slice(0, 200);
    } catch { /* not json */ }
    throw new Error(why);
  }
  return (await r.json()) as T;
}

export function enter(): void {
  useWhatIf.setState({ active: true, error: null });
  void listRuns();
}

export function leave(): void {
  useWhatIf.setState({ active: false, playing: false });
  // a virtual server or replica does not exist outside the simulation
  const v = useView.getState();
  if (v.selected && !useTwin.getState().mirror?.components[v.selected.id] && v.selected.kind === "component") v.select(null);
}

export function addChange(c: Change): void {
  const { changes } = useWhatIf.getState();
  if (changes.length >= 20) return;
  useWhatIf.setState({ changes: [...changes, c] });
}

export function removeChange(i: number): void {
  useWhatIf.setState({ changes: useWhatIf.getState().changes.filter((_, n) => n !== i) });
}

export async function calibrate(seconds = 20): Promise<void> {
  useWhatIf.setState({ calibrating: true, error: null });
  try {
    const calibration = await call<VirtualStateView>(`/calibrate?seconds=${seconds}`, { method: "POST" });
    useWhatIf.setState({ calibration });
  } catch (e) {
    useWhatIf.setState({ error: `Calibration: ${(e as Error).message}` });
  } finally {
    useWhatIf.setState({ calibrating: false });
  }
}

export async function simulate(): Promise<void> {
  const s = useWhatIf.getState();
  if (s.running || !s.changes.length) return;
  useWhatIf.setState({ running: true, error: null });
  const scenario: Partial<Scenario> = {
    name: s.name.trim() || describeAll(s.changes, useTwin.getState().mirror?.components), changes: s.changes, duration_s: s.duration,
    warmup_s: Math.min(10, s.duration / 4),
  };
  try {
    const run = await call<Run>("/run", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(scenario) });
    useWhatIf.setState({ run, side: "alternative", at: run.alternative.timeline.t.length - 1, calibration: run.state as VirtualStateView });
    void listRuns();
  } catch (e) {
    useWhatIf.setState({ error: `Simulation: ${(e as Error).message}` });
  } finally {
    useWhatIf.setState({ running: false });
  }
}

export async function listRuns(): Promise<void> {
  try {
    useWhatIf.setState({ runs: await call<RunListing[]>("/runs?limit=30") });
  } catch { /* the list is a convenience */ }
}

export async function openRun(id: string): Promise<void> {
  try {
    const run = await call<Run>(`/runs/${id}`);
    useWhatIf.setState({ run, side: "alternative", at: run.alternative.timeline.t.length - 1, changes: run.scenario.changes, name: run.scenario.name, duration: run.scenario.duration_s });
  } catch (e) {
    useWhatIf.setState({ error: (e as Error).message });
  }
}

export const reportUrl = (id: string) => `${BASE}/runs/${id}/report`;

// --------------------------------------------------------------------------- words
const short = (id: string, names?: Readonly<Record<string, TwinComponent>>) =>
  (names?.[id]?.name ?? id).replace(/ Service$/, "");

export function describe(c: Change, names?: Readonly<Record<string, TwinComponent>>): string {
  const s = (k = "service") => short(String(c[k]), names);
  const at = c.at_s ? ` from ${c.at_s} s` : "";
  switch (c.type) {
    case "service_failure": return `${s()} ${c.kind === "downtime" ? "refuses work" : "crashes"}${at}`;
    case "load_increase": return `workload ×${c.factor}${c.service ? ` to ${s()}` : ""}${at}`;
    case "database_slowdown": return `database +${c.latency_ms} ms${at}`;
    case "service_latency": return `${s()} +${c.latency_ms} ms${at}`;
    case "cpu_overload": return `${s()} CPU overload ${Math.round(Number(c.magnitude) * 100)} %${at}`;
    case "memory_exhaustion": return `${s()} memory ${c.leak_mb_per_s ? `leak ${c.leak_mb_per_s} MB/s` : `${Math.round(Number(c.magnitude ?? 1) * 100)} %`}${at}`;
    case "network_congestion": return `network +${c.latency_ms} ms${c.loss ? `, ${Math.round(Number(c.loss) * 100)} % lost` : ""}${at}`;
    case "add_server": return `virtual server (${c.cores ?? 8} cores) with ${(c.services as string[]).map((x) => short(x, names)).join(", ")}`;
    case "resource_change": return `${s()}: ${[c.slots && `${c.slots} slots`, c.replicas && `${c.replicas} replicas`, c.mem_limit_mb && `${c.mem_limit_mb} MB`].filter(Boolean).join(", ")}`;
    case "service_recovery": return `${s()} down ${c.down_at_s}–${c.up_at_s} s, then restarts`;
  }
}

const describeAll = (cs: Change[], names?: Readonly<Record<string, TwinComponent>>) =>
  cs.map((c) => describe(c, names)).join("; ").slice(0, 120) || "What-if";

// ------------------------------------------------------------------- virtual mirror
const flowOf = (calls: number) => Math.min(1, Math.log10(1 + calls) / 2);

function linkStatus(failure: number, circuit: number): Status {
  if (circuit >= 2 || failure >= 0.5) return "failed";
  return failure >= 0.05 ? "warning" : "healthy";
}

/** The live mirror with the simulated moment in place of the measured one. The live mirror is not
 *  changed: everything that differs is a new object. */
export function virtualMirror(live: Mirror, run: Run, side: Side, at: number): Mirror {
  const r = run[side];
  const i = Math.max(0, Math.min(at, r.timeline.t.length - 1));
  const components: Record<string, TwinComponent> = {};
  for (const id of live.componentIds) {
    const c = live.components[id];
    components[id] = c.insight || c.impact ? { ...c, insight: null, impact: null } : c;
  }
  for (const [sid, s] of Object.entries(r.timeline.services)) {
    const c = live.components[sid];
    if (!c) continue;
    const lat = s.latency_ms[i];
    components[sid] = {
      ...c, status: s.status[i], insight: null, impact: null, findings: [], root_causes: [],
      reason: `simulated: ${Math.round(s.error_rate[i] * 100)} % errors, ${Math.round(s.utilization[i] * 100)} % of slots busy`,
      metrics: {
        rps: s.rps[i], error_rate: s.error_rate[i], ...(lat !== null ? { latency_ms: lat } : {}),
        cpu_pct: s.cpu_pct[i], mem_pct: s.mem_pct[i], queue_length: s.queue[i],
      },
      display: { ...c.display, load: s.utilization[i], attention: s.status[i] !== "healthy" },
    };
  }
  const entry = r.summary.entry.timeline;
  for (const id of live.componentIds) {
    if (live.components[id].type !== "load_balancer") continue;
    const ok = entry.success_rate[i];
    components[id] = {
      ...components[id], status: ok < 0.5 ? "failed" : ok < 0.95 ? "warning" : "healthy",
      metrics: { ingress_rps: entry.throughput_per_s[i] },
    };
  }
  const links: Record<string, TwinLink> = {};
  const extraIds: string[] = [];
  const extraLinks: string[] = [];
  // virtual servers and the replicas on them: first, so that a service keeps its real host
  for (const [hid, h] of Object.entries(r.hosts)) {
    if (!h.virtual) continue;
    const spec = run.state.hosts[hid];
    components[hid] = {
      id: hid, type: "server", name: spec?.name ?? "Virtual server", description: "Added by the simulation; it does not exist.",
      criticality: 3, status: "healthy", status_since: null, previous_status: null, reason: "virtual", findings: [], root_causes: [],
      metrics: {}, data_quality: "derived", attributes: { virtual: true, cores: h.cores },
      dependencies: { depends_on: [], dependents: [] }, insight: null, impact: null,
      display: { layer: "compute", group: "bank", order: 90, size: 3, load: null, attention: false },
    };
    extraIds.push(hid);
    const placed = servicesOn(run, side, hid);
    for (const [sid, n] of placed) {
      const c = components[sid];
      if (!c) continue;
      const rid = `${sid}--replica-${n}`;
      components[rid] = {
        ...c, id: rid, name: `${c.name} (replica ${n})`, attributes: { ...c.attributes, virtual: true, replica_of: sid },
        dependencies: { depends_on: [], dependents: [] }, display: { ...c.display, order: c.display.order + 50 },
      };
      extraIds.push(rid);
      const lid = `${rid}->${hid}`;
      links[lid] = {
        id: lid, source: rid, target: hid, kind: "hosted_on", mode: "structural", weight: 1, purpose: "virtual replica",
        status: "healthy", status_since: null, reason: "", active: true, metrics: {}, data_quality: "derived",
        display: { flow: 0, attention: false, propagation: 0, propagation_step: null },
      };
      extraLinks.push(lid);
    }
  }
  for (const id of live.linkIds) {
    const k = live.links[id];
    const s = r.timeline.links[id];
    links[id] = s
      ? {
          ...k, status: linkStatus(s.failure_rate[i], s.circuit[i]),
          metrics: { calls_per_s: s.calls_per_s[i], failure_rate: s.failure_rate[i], circuit: s.circuit[i] },
          display: { ...k.display, flow: flowOf(s.calls_per_s[i]), attention: s.failure_rate[i] >= 0.5, propagation: 0, propagation_step: null },
        }
      : k.display.propagation ? { ...k, display: { ...k.display, propagation: 0, propagation_step: null } } : k;
  }
  return {
    ...live, components, links,
    componentIds: extraIds.length ? [...live.componentIds, ...extraIds] : live.componentIds,
    linkIds: extraLinks.length ? [...extraLinks, ...live.linkIds] : live.linkIds,
  };
}

/** Replicas of each service on a virtual host: [service, replica number]. */
function servicesOn(run: Run, side: Side, host: string): [string, number][] {
  if (side === "baseline") return [];
  const out: [string, number][] = [];
  for (const sid of Object.keys(run.alternative.summary.services)) {
    placement(run, sid).forEach((h, n) => { if (h === host) out.push([sid, n + 1]); });
  }
  return out;
}

/** Where a service runs in the alternative: its own hosts, then one replica on each added server
 *  that lists it (numbered as the backend numbers them). */
export function placement(run: Pick<Run, "state" | "scenario">, sid: string): string[] {
  const hosts = [...(run.state.services[sid]?.hosts ?? [])];
  let n = 0;
  for (const c of run.scenario.changes) {
    if (c.type !== "add_server") continue;
    n += 1;
    if ((c.services as string[]).includes(sid)) hosts.push(`virtual-server-${n}`);
  }
  return hosts;
}
