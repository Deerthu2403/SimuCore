import { useEffect, useState } from "react";
import { useTwin } from "../twin/store";
import {
  calibrateNow, candidate, decide, loadApprovals, loadAudit, requestApproval, useGovernance, fmtObjective, inspect, LABEL, latestOptimization, loadCalibration, OBJECTIVES, startOptimization, useOptimize,
  type Candidate, type Objective, type Optimization, type OptSettings,
} from "../twin/optimize";
import { Icon } from "./Icon";
import { useCan, useSession } from "../twin/session";

const short = (n: string) => n.replace(/ Service$/, "");
const PRIORITY_COLOR: Record<string, string> = { cheapest: "#7bc96f", fastest: "#5aa2ff", resilient: "#e0a3ff", balanced: "#f2f2f2" };

/** Optimisation (NSGA-II) and self-calibration (RLS). Recommendations only. */
export function OptimizePanel() {
  useEffect(() => {
    void latestOptimization();
    void loadCalibration();
    const h = setInterval(() => void loadCalibration(), 15000);
    return () => clearInterval(h);
  }, []);
  const error = useOptimize((s) => s.error);
  return (
    <div className="optimize-panel" data-testid="optimize-panel">
      <Run />
      <Tradeoffs />
      <Recommendations />
      <Compare />
      <Calibration />
      <Approvals />
      {error && <p className="note warn" data-testid="optimize-error">{error}</p>}
    </div>
  );
}

function Run() {
  const s = useOptimize((x) => x.settings);
  const job = useOptimize((x) => x.job);
  const busy = job?.status === "running" || job?.status === "calibrating";
  const mayRun = useCan("simulate");
  const set = (k: keyof OptSettings, v: number) => useOptimize.setState({ settings: { ...s, [k]: v } });
  const num = (k: keyof OptSettings, label: string, min: number, max: number, step: number) => (
    <label>{label}<input type="number" aria-label={label} value={s[k]} min={min} max={max} step={step}
      onChange={(e) => set(k, Math.min(max, Math.max(min, Number(e.target.value) || min)))} /></label>
  );
  return (
    <section aria-label="Optimise" data-testid="optimize-run">
      <h3><Icon name="gauge" size={14} /> Optimise the configuration</h3>
      <p className="sub-note"><b>Recommendations only.</b> NSGA-II simulates candidate configurations; nothing is applied to the bank.</p>
      <div className="optimize-form">
        {num("peak_factor", "Peak load ×", 1, 10, 0.5)}
        {num("max_cost", "Budget USD/month", 50, 100000, 50)}
        {num("min_availability", "Availability ≥", 0.5, 1, 0.005)}
        {num("pop_size", "Population", 8, 100, 4)}
        {num("generations", "Generations", 1, 60, 1)}
      </div>
      <button type="button" className="btn text primary" disabled={busy || !mayRun} title={mayRun ? undefined : "Needs the role operator"} onClick={() => void startOptimization()} data-testid="optimize-start">
        {busy ? "Optimising…" : "Find configurations"}
      </button>
      {!mayRun && <p className="sub-note">Your role (viewer) can look at results; running needs the role operator.</p>}
      {job && (
        <div className="optimize-progress" data-testid="optimize-progress" data-status={job.status}>
          <progress max={job.generations} value={job.status === "done" ? job.generations : job.generation} />
          <span className="muted">{job.status === "calibrating" ? "calibrating the model…" : `generation ${job.generation} of ${job.generations} · ${job.evaluations} configurations simulated`}</span>
        </div>
      )}
    </section>
  );
}

/** Two projections of the five-dimensional front: cost against latency, cost against risk. */
function Tradeoffs() {
  const o = useOptimize((s) => s.result);
  const selected = useOptimize((s) => s.selected);
  if (!o) {
    return (
      <section aria-label="Trade-offs" data-testid="optimize-tradeoffs" data-state="none">
        <h3>Trade-offs</h3>
        <p className="empty">No optimisation yet.</p>
      </section>
    );
  }
  return (
    <section aria-label="Trade-offs" data-testid="optimize-tradeoffs" data-state="ready">
      <h3>Trade-offs <span className="count">{o.front.length} on the Pareto front</span></h3>
      <Scatter o={o} y="latency_ms" selected={selected} />
      <Scatter o={o} y="failure_risk" selected={selected} />
      <p className="sub-note legend-row">
        <span><i className="dot" /> Pareto-optimal</span><span><i className="sq" /> current</span>
        {o.recommendations.map((r) => <span key={r.priority}><i className="dot big" style={{ background: PRIORITY_COLOR[r.priority] }} /> {r.priority}</span>)}
      </p>
    </section>
  );
}

function Scatter({ o, y, selected }: { o: Optimization; y: Objective; selected: string | null }) {
  const W = 300, H = 120, P = 24;
  const pts: Candidate[] = [...o.front, o.current];
  const xs = pts.map((c) => c.objectives.cost);
  const ys = pts.map((c) => c.objectives[y]);
  const [x0, x1] = [Math.min(...xs), Math.max(...xs)];
  const [y0, y1] = [Math.min(...ys), Math.max(...ys)];
  const sx = (v: number) => P + ((v - x0) / (x1 - x0 || 1)) * (W - P - 6);
  const sy = (v: number) => H - P + 4 - ((v - y0) / (y1 - y0 || 1)) * (H - P - 4);
  const rec = new Map(o.recommendations.map((r) => [r.id, r.priority]));
  const pick = (id: string) => useOptimize.setState({ selected: id });
  return (
    <figure className="optimize-chart" aria-label={`cost against ${LABEL[y]}`}>
      <svg viewBox={`0 0 ${W} ${H}`} role="img">
        <line x1={P} x2={W} y1={H - P + 4} y2={H - P + 4} stroke="var(--line)" />
        <line x1={P} x2={P} y1={0} y2={H - P + 4} stroke="var(--line)" />
        <text x={P} y={H - 6} className="axis">{fmtObjective("cost", x0)}</text>
        <text x={W - 4} y={H - 6} className="axis" textAnchor="end">{fmtObjective("cost", x1)} →</text>
        <text x={2} y={10} className="axis">{fmtObjective(y, y1)}</text>
        <text x={2} y={H - P} className="axis">{fmtObjective(y, y0)}</text>
        {o.front.map((c) => {
          const pr = rec.get(c.id);
          return (
            <circle key={c.id} cx={sx(c.objectives.cost)} cy={sy(c.objectives[y])} r={pr ? 5.5 : 3.2}
              fill={pr ? PRIORITY_COLOR[pr] : "var(--text3)"} stroke={c.id === selected ? "#fff" : "var(--panel)"} strokeWidth={c.id === selected ? 2 : 1}
              className="pt" data-id={c.id} onClick={() => pick(c.id)}>
              <title>{pr ? `${pr}: ` : ""}{OBJECTIVES.map((k) => `${LABEL[k]} ${fmtObjective(k, c.objectives[k])}`).join(" · ")}</title>
            </circle>
          );
        })}
        <rect x={sx(o.current.objectives.cost) - 4.5} y={sy(o.current.objectives[y]) - 4.5} width={9} height={9}
          fill="none" stroke="#ffcc66" strokeWidth={2} className="pt" onClick={() => pick(o.current.id)}>
          <title>current: {OBJECTIVES.map((k) => `${LABEL[k]} ${fmtObjective(k, o.current.objectives[k])}`).join(" · ")}</title>
        </rect>
      </svg>
      <figcaption>cost (→) against {LABEL[y]} (↑); lower and further left is better in both</figcaption>
    </figure>
  );
}

function Recommendations() {
  const o = useOptimize((s) => s.result);
  const selected = useOptimize((s) => s.selected);
  const mayRequest = useCan("simulate");
  if (!o) return null;
  return (
    <section aria-label="Recommendations" data-testid="optimize-recommendations">
      <h3>Recommendations</h3>
      <p className="sub-note">No configuration is best in every objective. Each one is best for a priority, and gives something up.</p>
      <ul className="optimize-cards">
        {o.recommendations.map((r) => (
          <li key={r.priority} className={r.id === selected ? "on" : ""} data-priority={r.priority} style={{ "--c": PRIORITY_COLOR[r.priority] } as React.CSSProperties}>
            <button type="button" className="head" onClick={() => useOptimize.setState({ selected: r.id })}>
              <b>{r.priority}</b> <span className="muted">{r.title}</span>
            </button>
            <ul className="tradeoffs">{r.tradeoffs.slice(0, 5).map((t) => <li key={t}>{t}</li>)}</ul>
            <details><summary>{r.differences.length} changes</summary><ul>{r.differences.map((d) => <li key={d}>{d}</li>)}</ul></details>
            <button type="button" className="linklike" data-testid={`inspect-${r.priority}`} onClick={() => void inspect(r, `Optimised (${r.priority}) against current, at peak ×${o.settings.peak_factor}`)}>Inspect in 3D against the current configuration</button>
            {mayRequest && <button type="button" className="linklike" data-testid={`request-${r.priority}`} onClick={() => void requestApproval(r, o)}>Request approval to apply</button>}
          </li>
        ))}
      </ul>
    </section>
  );
}

function Compare() {
  const o = useOptimize((s) => s.result);
  const selected = useOptimize((s) => s.selected);
  const names = useTwin((s) => s.mirror?.components);
  const c = candidate(o, selected);
  if (!o || !c) return null;
  const cur = o.current;
  return (
    <section aria-label="Current against selected" data-testid="optimize-compare">
      <h3>Current → selected</h3>
      <table className="numbers">
        <tbody>
          {OBJECTIVES.map((k) => (
            <tr key={k} data-objective={k}>
              <th scope="row">{LABEL[k]}</th>
              <td>{fmtObjective(k, cur.objectives[k])}</td>
              <td>→ <b>{fmtObjective(k, c.objectives[k])}</b></td>
            </tr>
          ))}
          <tr><th scope="row">servers</th><td>{cur.config.servers}</td><td>→ <b>{c.config.servers}</b></td></tr>
        </tbody>
      </table>
      <table className="numbers optimize-config">
        <thead><tr><th>Service</th><th>Replicas</th><th>Slots</th><th>vCPU</th><th>MB</th></tr></thead>
        <tbody>
          {Object.entries(c.config.services).map(([sid, s]) => {
            const b = cur.config.services[sid];
            const d = (x: number, y: number) => (x === y ? <>{y}</> : <b>{x}→{y}</b>);
            return (
              <tr key={sid} data-id={sid}>
                <th scope="row">{short(names?.[sid]?.name ?? sid)}</th>
                <td>{d(b.replicas, s.replicas)}</td><td>{d(b.slots, s.slots)}</td><td>{d(b.cpu, s.cpu)}</td><td>{d(b.memory, s.memory)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
      <p className="sub-note">{o.current.dominated_by
        ? `The current configuration is beaten in every objective at once by ${o.current.dominated_by} configuration(s).`
        : "Nothing beats the current configuration in every objective at once: each improvement costs something."}</p>
    </section>
  );
}

function Calibration() {
  const info = useOptimize((s) => s.calibration);
  const cycling = useOptimize((s) => s.cycling);
  const mayRun = useCan("simulate");
  const names = useTwin((s) => s.mirror?.components);
  const ev = (info?.events ?? []).filter((e) => e.error_before);
  const last = ev[0];
  const W = 300, H = 60;
  const series = [...ev].reverse();
  const top = Math.max(0.05, ...series.flatMap((e) => [e.error_before?.latency_mape ?? 0, e.error_after?.latency_mape ?? 0]));
  const x = (i: number) => (i / Math.max(1, series.length - 1)) * W;
  const y = (v: number) => H - (v / top) * (H - 4);
  const line = (k: "error_before" | "error_after") => series.map((e, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(e[k]?.latency_mape ?? 0).toFixed(1)}`).join("");
  return (
    <section aria-label="Self-calibration" data-testid="selfcal">
      <h3>Self-calibration (RLS) <span className="count">{info?.cycles ?? 0} cycles</span>
        <button type="button" className="linklike" disabled={cycling || !mayRun} onClick={() => void calibrateNow()} data-testid="selfcal-now">{cycling ? "measuring (20 s)…" : "calibrate now"}</button>
      </h3>
      <p className="sub-note">The model's predictions are compared with the bank's measurements; processing times, their growth with load, CPU and calls per request are updated by recursive least squares. Updates that would make the error worse are undone.</p>
      {last ? (
        <p data-testid="selfcal-last">Last cycle: latency error {pct(last.error_before?.latency_mape)} → <b>{pct(last.error_after?.latency_mape)}</b>, {last.accepted ? "accepted" : "undone"} <span className="muted">({last.reason})</span></p>
      ) : <p className="empty">No cycle yet. One runs every minute while the bank is live and healthy.</p>}
      {series.length > 1 && (
        <figure className="whatif-chart">
          <svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" role="img" aria-label="latency error before and after each cycle">
            <path d={line("error_before")} fill="none" stroke="var(--text3)" strokeWidth={2} vectorEffect="non-scaling-stroke" />
            <path d={line("error_after")} fill="none" stroke="#7bc96f" strokeWidth={2} vectorEffect="non-scaling-stroke" />
          </svg>
          <figcaption><span><i style={{ background: "var(--text3)" }} />error before</span><span><i style={{ background: "#7bc96f" }} />after</span><span className="muted">max {pct(top)}</span></figcaption>
        </figure>
      )}
      {info?.params && (
        <table className="numbers" data-testid="selfcal-params">
          <thead><tr><th>Service</th><th title="own processing time">own ms</th><th title="ms more per request/s">per req/s</th><th title="CPU per request">CPU ms</th><th title="CPU without requests">idle %</th></tr></thead>
          <tbody>
            {Object.entries(info.params.services).map(([sid, p]) => (
              <tr key={sid}><th scope="row">{short(names?.[sid]?.name ?? sid)}</th><td>{p.own_ms.toFixed(1)}</td><td>{p.own_ms_per_rps.toFixed(2)}</td><td>{p.cpu_ms.toFixed(1)}</td><td>{p.idle_cpu_pct.toFixed(1)}</td></tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

/** Human approval of operational actions, and the audit trail. SimuCore never applies anything. */
function Approvals() {
  const { approvals, audit, note } = useGovernance();
  const me = useSession((s) => s.me);
  const decider = useCan("decide");
  const auditor = useCan("audit");
  const [text, setText] = useState("");
  useEffect(() => {
    void loadApprovals();
    if (auditor) void loadAudit();
    const h = setInterval(() => { void loadApprovals(); if (auditor) void loadAudit(); }, 15000);
    return () => clearInterval(h);
  }, [auditor]);
  return (
    <section aria-label="Approvals and audit" data-testid="approvals">
      <h3>Approvals <span className="count">{approvals.filter((a) => a.status === "pending").length} pending</span></h3>
      <p className="sub-note">Applying a configuration needs a request and the decision of an administrator other than the requester. Approved or not, <b>SimuCore changes nothing</b>: the change is made by people through the bank's own change process.</p>
      {note && <p className="note" data-testid="approvals-note">{note}</p>}
      <table className="numbers approvals">
        <thead><tr><th>Requested</th><th>Action</th><th>By</th><th>Status</th><th /></tr></thead>
        <tbody>
          {approvals.slice(0, 12).map((a) => (
            <tr key={a.id} data-id={a.id} data-status={a.status}>
              <td>{a.created_at.slice(0, 16).replace("T", " ")}</td>
              <td>{a.title}</td>
              <td>{a.requested_by}</td>
              <td>{a.status}{a.decided_by ? ` by ${a.decided_by}` : ""}</td>
              <td>
                {a.status === "pending" && decider && a.requested_by !== me?.username && <>
                  <button type="button" className="linklike" data-testid="approve" onClick={() => void decide(a.id, "approved", text)}>approve</button>
                  <button type="button" className="linklike" data-testid="reject" onClick={() => void decide(a.id, "rejected", text)}>reject</button>
                </>}
                {a.status === "pending" && a.requested_by === me?.username && (
                  <button type="button" className="linklike" onClick={() => void decide(a.id, "withdrawn", "")}>withdraw</button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {decider && <input type="text" className="approval-note" placeholder="Note for your decision (optional)" value={text} maxLength={1000} onChange={(e) => setText(e.target.value)} aria-label="Decision note" />}
      {auditor && (
        <>
          <h3>Audit trail <span className="count">latest {audit.length}</span></h3>
          <table className="numbers audit" data-testid="audit">
            <thead><tr><th>Time</th><th>Who</th><th>Action</th><th>Outcome</th></tr></thead>
            <tbody>
              {audit.map((e, i) => (
                <tr key={i}><td>{e.ts.slice(11, 19)}</td><td>{e.actor} <span className="muted">{e.role ?? ""}</span></td><td>{e.action}{e.target ? ` · ${e.target.slice(0, 12)}` : ""}</td><td>{e.outcome}</td></tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </section>
  );
}

const pct = (v: number | null | undefined) => (v === null || v === undefined ? "–" : `${(v * 100).toFixed(1)} %`);
