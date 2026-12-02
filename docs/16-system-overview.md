# 16 · The system as built

This document describes SimuCore as it was built and tested (Phases 1–10). Document 01 is the
original plan of Phase 1; where they differ, this one describes what exists.

SimuCore is a 3D digital twin of a **simulated** bank. It measures the bank, mirrors it, detects
unusual behaviour, predicts failures, shows how failures spread, simulates alternatives,
recommends configurations and keeps its own simulation model calibrated. It only reads from the
bank; it changes nothing in it; every operational action would need human approval and is carried
out outside SimuCore.

## 1. Components

| # | Component | Where | Runs as | Port (127.0.0.1) |
|---|---|---|---|---|
| 1 | Banking microservices (8) | `banking-sim/` | local processes or containers | 8101–8108 |
| 2 | Prometheus monitoring | `infra/prometheus/` | container | 9090 |
| 3 | Real-time metrics collection | `monitoring/` (monitoring service) | container | 8200 |
| 4 | Digital twin backend | `backend/app/digital_twin`, `backend/app/api` | container (FastAPI) | 8000 |
| 5 | Interactive 3D frontend | `frontend/` (React, Three.js) | container (nginx) | 8080 |
| 6 | Isolation Forest (anomalies) | `intelligence/` (AI service) | container | 8300 |
| 7 | XGBoost (failure prediction) | `intelligence/` (AI service) | container | 8300 |
| 8 | Dependency graph and BFS | `backend/app/digital_twin/propagation.py` | in the backend | – |
| 9 | SimPy simulation engine | `backend/app/whatif/` | in the backend | – |
| 10 | NSGA-II optimisation | `backend/app/optimize/` | in the backend (worker processes) | – |
| 11 | Recursive least squares calibration | `backend/app/calibration/` | in the backend (every minute) | – |
| 12 | PostgreSQL storage | `database/` | container | 5432 |
| 13 | WebSocket communication | `/ws/metrics`, `/ws/insights`, `/ws/v2/twin` | monitoring, AI, backend | – |

Plus Grafana (3000) for dashboards on the same data, and exporters for the host and PostgreSQL.

## 2. How data flows

```mermaid
flowchart LR
  subgraph Bank["Simulated bank (synthetic data only)"]
    S1["8 microservices<br/>/metrics, /telemetry"]
  end
  subgraph Platform["SimuCore platform"]
    PROM["Prometheus<br/>scrapes every 1 s"]
    MON["Monitoring service<br/>14 metrics per service,<br/>links, quality checks"]
    AI["AI service<br/>Isolation Forest + XGBoost"]
    subgraph BE["Backend (FastAPI)"]
      TWIN["Digital twin core<br/>17 components, 40 links,<br/>6 statuses, root causes"]
      PROP["Propagation<br/>weighted BFS"]
      SIM["What-if<br/>SimPy on a virtual copy"]
      OPT["NSGA-II<br/>recommendations only"]
      RLS["Self-calibration<br/>RLS"]
      SEC["Sign-in, roles,<br/>audit, approvals"]
    end
    PG[("PostgreSQL<br/>history, events,<br/>runs, audit")]
    NGINX["nginx + 3D frontend"]
    GRAF["Grafana"]
  end
  USER(["Engineer's browser"])

  S1 -->|"scrape (read-only)"| PROM --> MON
  MON -->|"WS /ws/metrics"| TWIN
  MON -->|"WS /ws/metrics"| AI
  AI -->|"WS /ws/insights<br/>(opinions, never statuses)"| TWIN
  TWIN --> PROP
  TWIN -->|"virtual copy"| SIM
  SIM --> OPT
  TWIN -->|"measured vs predicted"| RLS -->|"model parameters"| SIM
  MON --> PG
  AI --> PG
  TWIN --> PG
  SEC --> PG
  USER -->|"HTTPS, session cookie"| NGINX
  NGINX -->|"/api, WS /ws/v2/twin"| BE
  NGINX -->|"/monitoring, /ai<br/>(session checked)"| MON
  NGINX --> AI
  PROM --> GRAF
  PG --> GRAF
```

* **Measuring**: the bank's services publish Prometheus metrics; Prometheus scrapes them every
  second; the monitoring service turns them into 14 metrics per service and per link (CPU,
  memory, latency p95 and mean, requests, errors, traffic, database time, connections,
  availability, queue, calls, failures), checks their quality, stores them and streams them.
* **Mirroring**: the twin core holds the virtual infrastructure (the dependency map plus where
  services run), applies each measurement, decides six statuses with reasons and root causes, and
  streams changes to the 3D page over a WebSocket (snapshot, then deltas with versions).
* **Intelligence**: the AI service reads the same stream, scores anomalies (Isolation Forest) and
  predicts degradation and failure within two minutes (XGBoost). The twin shows its opinions next
  to the statuses, never in place of them.
* **Analysis**: propagation (weighted BFS over the dependency graph) runs on every change; the
  what-if engine (SimPy) simulates on a calibrated virtual copy; NSGA-II searches configurations
  through the simulation; RLS updates the simulation's parameters from new measurements.
* **Storage**: PostgreSQL keeps measurements (partitioned), the twin's history, AI events with
  outcomes, propagation events, simulations, optimisations, calibration cycles, users, the audit
  trail and approval requests. Each service has its own database role with only the rights it
  needs; the audit trail is append-only.

## 3. Security boundaries

```mermaid
flowchart TB
  B(["Browser"]) -->|"8080: page, /api, /ws (session cookie)"| N["nginx"]
  N -->|"every request: backend checks session and role"| BE["backend"]
  N -->|"auth_request: session checked first"| M["monitoring"] & A["AI service"]
  BE -->|"own role: twin_writer"| PG[("PostgreSQL")]
  M -->|"monitor_writer"| PG
  A -->|"ai_writer"| PG
  BANK["Bank"] -->|"read-only scrape"| P["Prometheus"]
  X["anything else"] -. "all ports on 127.0.0.1 only" .-x N
```

Details in [docs/17](17-deployment.md#4-security).

## 4. What is where

| Topic | Document |
|---|---|
| Banking services, faults, workload | [08](08-banking-microservices.md) |
| Monitoring and metrics | [09](09-monitoring.md) |
| Twin core, statuses, API v2 | [10](10-digital-twin-core.md) |
| 3D interface | [11](11-3d-interface.md) |
| Anomaly detection and failure prediction | [12](12-ai-module.md) |
| Failure propagation | [13](13-failure-propagation.md) |
| What-if simulation | [14](14-whatif-simulation.md) |
| Optimisation and self-calibration | [15](15-optimization-calibration.md) |
| Installation, deployment, security, Kubernetes, adapters | [17](17-deployment.md) |
| Testing report and performance evaluation | [18](18-testing-and-evaluation.md) |
| Demonstration workflow | [19](19-demonstration.md) |
| Algorithms | [20](20-algorithms.md) |
| API reference | [api/README.md](api/README.md) |
| Database schema | [05](05-database-schema.md) |
