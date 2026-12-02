import { useEffect, useMemo, useState } from "react";
import { STATUS } from "../twin/format";
import { useTwin } from "../twin/store";
import type { Status } from "../twin/types";
import { useView } from "../twin/view";
import {
  addChange, calibrate, describe, leave, listRuns, openRun, removeChange, reportUrl, simulate, useWhatIf, VIRTUAL_COLOR,
  type Change, type Run, type Side,
} from "../twin/whatif";
import { Icon, StatusChip } from "./Icon";
import { useCan } from "../twin/session";

const short = (n: string) => n.replace(/ Service$/, "");
const pct = (x: number | null | undefined) => (x === null || x === undefined ? "–" : `${(x * 100).toFixed(1)} %`);
const ms = (x: number | null | undefined) => (x === null || x === undefined ? "–" : `${Math.round(x)} ms`);

/** What-if mode: experiments on a virtual copy. The real bank is never touched. */
export function WhatIfPanel() {
  useEffect(() => { void listRuns(); }, []);
  const error = useWhatIf((s) => s.error);
  return (
    <div className="whatif-panel" data-testid="whatif-panel">
      <Build />
      <Result />
      <Services />
      <Saved />
      {error && <p className="note warn" data-testid="whatif-error">{error}</p>}
    </div>
  );
}

function useServices() {
  const components = useTwin((s) => s.mirror?.components);
  return useMemo(() => Object.values(components ?? {}).filter((c) => c.type === "microservice")
    .sort((a, b) => a.name.localeCompare(b.name)), [components]);
}

function Build() {
  const services = useServices();
  const selected = useView((s) => (s.selected?.kind === "component" ? s.selected.id : null));
  const [target, setTarget] = useState<string>("");
  const service = services.some((c) => c.id === selected) ? selected! : target || services[0]?.id || "";
  const names = useTwin((s) => s.mirror?.components);
  const { changes, name, duration, running, calibrating, calibration } = useWhatIf();
  const mayRun = useCan("simulate");
  const [v, setV] = useState({ at: 20, latency: 300, cpu: 80, mem: 100, factor: 3, slots: 8, replicas: 2, cores: 8, net: 50, loss: 0, db: 200, down: 20, up: 50, scope: "all" });
  const num = (k: keyof typeof v, min: number, max: number, step = 1, label = "") => (
    <input type="number" aria-label={label || k} value={v[k] as number} min={min} max={max} step={step}
      onChange={(e) => setV({ ...v, [k]: Math.min(max, Math.max(min, Number(e.target.value) || 0)) })} />
  );
  const add = (c: Change) => addChange(c);
  const at = v.at > 0 ? { at_s: v.at } : {};
  const cal = calibration?.calibration?.error;
  return (
    <section aria-label="Build a scenario" data-testid="whatif-build">
      <h3><Icon name="flask" size={14} color={VIRTUAL_COLOR} /> Build a scenario</h3>
      <p className="sub-note">On a virtual copy of the bank. Nothing real is switched off or changed.</p>
      <div className="whatif-target">
        <label>Service
          <select value={service} onChange={(e) => { setTarget(e.target.value); useView.getState().select({ kind: "component", id: e.target.value }); }} data-testid="whatif-service">
            {services.map((c) => <option key={c.id} value={c.id}>{short(c.name)}</option>)}
          </select>
        </label>
        <label>from {num("at", 0, 600, 5, "Start of the change in seconds")} s</label>
      </div>
      <div className="whatif-actions">
        <button type="button" data-action="service_failure" onClick={() => add({ type: "service_failure", service, kind: "crash", ...at })}>Fail it</button>
        <span />
        <button type="button" data-action="service_latency" onClick={() => add({ type: "service_latency", service, latency_ms: v.latency, ...at })}>Slow down</button>
        <label>+{num("latency", 1, 10000, 50, "Added latency in ms")} ms</label>
        <button type="button" data-action="cpu_overload" onClick={() => add({ type: "cpu_overload", service, magnitude: v.cpu / 100, ...at })}>CPU overload</button>
        <label>{num("cpu", 5, 100, 5, "CPU overload in percent")} %</label>
        <button type="button" data-action="memory_exhaustion" onClick={() => add({ type: "memory_exhaustion", service, magnitude: v.mem / 100, ...at })}>Fill memory</button>
        <label>{num("mem", 5, 100, 5, "Memory filled in percent")} %</label>
        <button type="button" data-action="service_recovery" onClick={() => add({ type: "service_recovery", service, down_at_s: v.down, up_at_s: Math.max(v.up, v.down + 1) })}>Fail and recover</button>
        <label>{num("down", 0, 600, 5, "Down at second")}–{num("up", 1, 900, 5, "Up again at second")} s</label>
        <button type="button" data-action="load_increase" onClick={() => add({ type: "load_increase", factor: v.factor, ...(v.scope === "one" ? { service } : {}), ...at })}>More workload</button>
        <label>×{num("factor", 0, 20, 0.5, "Workload factor")}
          <select aria-label="Workload to" value={v.scope} onChange={(e) => setV({ ...v, scope: e.target.value })}><option value="all">all</option><option value="one">this service</option></select>
        </label>
        <button type="button" data-action="resource_change" onClick={() => add({ type: "resource_change", service, slots: v.slots })}>Set worker slots</button>
        <label>{num("slots", 1, 10000, 1, "Worker slots")}</label>
        <button type="button" data-action="resource_change_replicas" onClick={() => add({ type: "resource_change", service, replicas: v.replicas })}>Set replicas</button>
        <label>{num("replicas", 1, 50, 1, "Replicas")}</label>
        <button type="button" data-action="add_server" onClick={() => add({ type: "add_server", services: [service], cores: v.cores })}>Add virtual server</button>
        <label>{num("cores", 1, 128, 1, "Cores of the virtual server")} cores</label>
        <button type="button" data-action="database_slowdown" onClick={() => add({ type: "database_slowdown", latency_ms: v.db, ...at })}>Slow database</button>
        <label>+{num("db", 1, 10000, 50, "Database latency in ms")} ms</label>
        <button type="button" data-action="network_congestion" onClick={() => add({ type: "network_congestion", latency_ms: v.net, loss: v.loss / 100, ...at })}>Congest network</button>
        <label>+{num("net", 0, 5000, 10, "Network delay in ms")} ms, {num("loss", 0, 50, 1, "Packet loss in percent")} % lost</label>
      </div>
      <ul className="chips whatif-changes" data-testid="whatif-changes">
        {changes.map((c, i) => (
          <li key={i}><button type="button" onClick={() => removeChange(i)} title="Remove">{describe(c, names)} <Icon name="close" size={10} /></button></li>
        ))}
        {!changes.length && <li className="empty">No change yet: choose a service and an action.</li>}
      </ul>
      <div className="whatif-run">
        <input type="text" placeholder="Name (optional)" value={name} maxLength={120} aria-label="Name of the scenario" onChange={(e) => useWhatIf.setState({ name: e.target.value })} />
        <select aria-label="Simulated time" value={duration} onChange={(e) => useWhatIf.setState({ duration: Number(e.target.value) })}>
          {[60, 120, 300, 600].map((d) => <option key={d} value={d}>{d / 60} min</option>)}
        </select>
        <button type="button" className="btn text primary" disabled={running || !changes.length || !mayRun} title={mayRun ? undefined : "Needs the role operator"} onClick={() => void simulate()} data-testid="whatif-simulate">
          {running ? "Simulating…" : "Run simulation"}
        </button>
      </div>
      <p className="sub-note" data-testid="whatif-calibration">
        <button type="button" className="linklike" disabled={calibrating || !mayRun} onClick={() => void calibrate(20)}>{calibrating ? "calibrating (20 s)…" : "Calibrate on the live bank"}</button>
        {cal ? `model within ${cal.mean_pct} % (mean) and ${cal.p95_pct} % (p95) of the measured latency` : "calibrates itself from the twin's measurements on the first run"}
      </p>
    </section>
  );
}

function Result() {
  const run = useWhatIf((s) => s.run);
  const side = useWhatIf((s) => s.side);
  const at = useWhatIf((s) => s.at);
  const playing = useWhatIf((s) => s.playing);
  useEffect(() => {
    if (!playing || !run) return;
    const h = setInterval(() => {
      const s = useWhatIf.getState();
      const last = run.alternative.timeline.t.length - 1;
      if (s.at >= last) useWhatIf.setState({ playing: false });
      else useWhatIf.setState({ at: s.at + 1 });
    }, 200);
    return () => clearInterval(h);
  }, [playing, run]);
  if (!run) {
    return (
      <section className="whatif-result" aria-label="Result" data-testid="whatif-result" data-state="none">
        <h3>Prediction</h3>
        <p className="empty">Run a simulation to see what would happen. The scene then shows the simulated bank, in blue.</p>
      </section>
    );
  }
  const c = run.comparison;
  const t = run.alternative.timeline.t;
  const e = c.entry;
  return (
    <section className="whatif-result" aria-label="Result" data-testid="whatif-result" data-state="ready">
      <h3>{run.scenario.name}</h3>
      <p className="verdict" data-testid="whatif-verdict">{c.verdict}</p>
      <table className="numbers" data-testid="whatif-entry">
        <thead><tr><th>Customers</th><th>Baseline</th><th>Alternative</th></tr></thead>
        <tbody>
          <tr><th scope="row">Successful</th><td>{pct(e.success_rate.baseline)}</td><td>{pct(e.success_rate.alternative)}</td></tr>
          <tr><th scope="row">Throughput</th><td>{e.throughput_per_s.baseline?.toFixed(1)}/s</td><td>{e.throughput_per_s.alternative?.toFixed(1)}/s</td></tr>
          <tr><th scope="row">p95 latency</th><td>{ms(e.latency_ms.baseline)}</td><td>{ms(e.latency_ms.alternative)}</td></tr>
        </tbody>
      </table>
      <div className="whatif-side" role="radiogroup" aria-label="Shown in the scene">
        {(["baseline", "alternative"] as Side[]).map((s) => (
          <button key={s} type="button" role="radio" aria-checked={side === s} className={side === s ? "on" : ""} data-side={s} onClick={() => useWhatIf.setState({ side: s })}>
            {s === "baseline" ? "Baseline" : "Alternative"}
          </button>
        ))}
      </div>
      <Chart run={run} at={at} />
      <div className="whatif-time">
        <button type="button" className="btn" aria-label={playing ? "Pause" : "Play"} onClick={() => useWhatIf.setState({ playing: !playing, at: !playing && at >= t.length - 1 ? 0 : at })}>
          <Icon name={playing ? "pause" : "play"} size={13} />
        </button>
        <input type="range" min={0} max={t.length - 1} value={at} aria-label="Simulated moment" data-testid="whatif-time"
          onChange={(ev) => useWhatIf.setState({ at: Number(ev.target.value), playing: false })} />
        <span className="num">{t[at]?.toFixed(0)} s</span>
      </div>
      <p className="sub-note">The scene shows the {side} at {t[at]?.toFixed(0)} s. <a href={reportUrl(run.id)} download="whatif-report.md" data-testid="whatif-report">Report (Markdown)</a></p>
    </section>
  );
}

/** Customer throughput over time, baseline and alternative; the line marks the moment shown. */
function Chart({ run, at }: { run: Run; at: number }) {
  const W = 300;
  const H = 70;
  const b = run.baseline.summary.entry.timeline.throughput_per_s;
  const a = run.alternative.summary.entry.timeline.throughput_per_s;
  const top = Math.max(1, ...a, ...b) * 1.1;
  const x = (i: number) => (i / Math.max(1, a.length - 1)) * W;
  const y = (v: number) => H - (v / top) * H;
  const path = (vs: number[]) => vs.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join("");
  return (
    <figure className="whatif-chart" aria-label="Successful customer requests per second">
      <svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" role="img">
        <path d={path(b)} fill="none" stroke="var(--text3)" strokeWidth={2} vectorEffect="non-scaling-stroke" />
        <path d={path(a)} fill="none" stroke={VIRTUAL_COLOR} strokeWidth={2} vectorEffect="non-scaling-stroke" />
        <line x1={x(at)} x2={x(at)} y1={0} y2={H} stroke="var(--text2)" strokeWidth={1} vectorEffect="non-scaling-stroke" strokeDasharray="3 3" />
      </svg>
      <figcaption>
        <span><i style={{ background: "var(--text3)" }} />baseline</span>
        <span><i style={{ background: VIRTUAL_COLOR }} />alternative</span>
        <span className="muted">successful requests/s, max {top.toFixed(0)}</span>
      </figcaption>
    </figure>
  );
}

function Services() {
  const run = useWhatIf((s) => s.run);
  const { select } = useView.getState();
  if (!run) return null;
  const rows = Object.entries(run.comparison.services);
  const v = (x: unknown) => x as { baseline: number | null; alternative: number | null };
  return (
    <section aria-label="Services, baseline and alternative" data-testid="whatif-services">
      <h3>Services: baseline → alternative</h3>
      <table className="numbers whatif-table">
        <thead><tr><th>Service</th><th>Status</th><th>p95</th><th>Errors</th><th title="Worker slots busy">Busy</th><th title="Requests waiting for a slot">Waiting</th></tr></thead>
        <tbody>
          {rows.map(([sid, s]) => (
            <tr key={sid} data-id={sid} data-status={s.alternative_status} tabIndex={0} onClick={() => select({ kind: "component", id: sid }, { fly: true })}>
              <th scope="row">{short(s.name)}</th>
              <td><Pair a={s.baseline_status} b={s.alternative_status} /></td>
              <td>{ms(v(s.latency_ms).baseline)} → <b>{ms(v(s.latency_ms).alternative)}</b></td>
              <td>{pct(v(s.error_rate).baseline)} → <b>{pct(v(s.error_rate).alternative)}</b></td>
              <td>{pct(v(s.utilization).baseline)} → <b>{pct(v(s.utilization).alternative)}</b></td>
              <td>{v(s.queue_mean).baseline?.toFixed(1)} → <b>{v(s.queue_mean).alternative?.toFixed(1)}</b></td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

function Pair({ a, b }: { a: Status; b: Status }) {
  if (a === b) return <StatusChip status={a} small />;
  return <span className="pair"><StatusChip status={a} small /> → <StatusChip status={b} small /></span>;
}

function Saved() {
  const runs = useWhatIf((s) => s.runs);
  const current = useWhatIf((s) => s.run?.id);
  return (
    <section aria-label="Saved simulations" data-testid="whatif-saved">
      <h3>Saved simulations <span className="count">{runs.length}</span>
        <button type="button" className="linklike" onClick={leave} data-testid="whatif-leave">back to the live bank</button>
      </h3>
      {!runs.length && <p className="empty">None yet.</p>}
      <ul className="ai-history">
        {runs.map((r) => (
          <li key={r.id}>
            <button type="button" className={`ai-row ${r.id === current ? "selected" : ""}`} data-id={r.id} onClick={() => void openRun(r.id)}>
              <span className="grow">{r.name}</span>
              <span className="muted">{r.verdict}</span>
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}

export const STATUS_OF = STATUS;
