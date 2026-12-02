# SimuCore

**An Intelligent, Self-Calibrating 3D Digital Twin Framework for Banking Infrastructure**

SimuCore mirrors a banking software estate (eight microservices, their database, servers,
network and the dependencies between them) in an interactive 3D environment. It measures the bank
in real time, detects unusual behaviour (Isolation Forest), predicts degradation and failure
(XGBoost), shows how a failure spreads (dependency graph and BFS), simulates alternatives (SimPy),
recommends configurations with their trade-offs (NSGA-II) and keeps its simulation calibrated
against measurements (recursive least squares).

> **Synthetic data only.** The bank is simulated ([`banking-sim/`](banking-sim)): its customers,
> accounts and transactions are generated. SimuCore only reads from it; it changes nothing; every
> operational action would need a human approval and is carried out outside SimuCore.

## Architecture

```mermaid
flowchart LR
  BANK["Simulated bank<br/>8 microservices"] -->|scrape| PROM["Prometheus"] --> MON["Monitoring<br/>service"]
  MON -->|WebSocket| TWIN["Digital twin backend<br/>statuses · propagation (BFS) ·<br/>what-if (SimPy) · NSGA-II · RLS ·<br/>sign-in, roles, audit"]
  MON -->|WebSocket| AI["AI service<br/>Isolation Forest · XGBoost"] -->|WebSocket| TWIN
  TWIN -->|"WebSocket, REST"| UI["3D interface<br/>(React, Three.js)"]
  MON & AI & TWIN --> PG[("PostgreSQL")]
```

Details: [doc 16, the system as built](docs/16-system-overview.md).

| Capability | Where | Document |
|---|---|---|
| Simulated banking microservices, faults, workload | `banking-sim/` | [08](docs/08-banking-microservices.md) |
| Monitoring and real-time metrics | `monitoring/`, `infra/prometheus` | [09](docs/09-monitoring.md) |
| Digital twin core, six statuses, API v2, WebSocket | `backend/app/digital_twin` | [10](docs/10-digital-twin-core.md) |
| Interactive 3D interface | `frontend/` | [11](docs/11-3d-interface.md) |
| Anomaly detection and failure prediction | `intelligence/` | [12](docs/12-ai-module.md) |
| Failure propagation (dependency graph, BFS) | `backend/app/digital_twin/propagation.py` | [13](docs/13-failure-propagation.md) |
| What-if simulation (SimPy) | `backend/app/whatif` | [14](docs/14-whatif-simulation.md) |
| Optimisation (NSGA-II) and self-calibration (RLS) | `backend/app/optimize`, `backend/app/calibration` | [15](docs/15-optimization-calibration.md) |
| Sign-in, roles, audit trail, approvals | `backend/app/security` | [17](docs/17-deployment.md#4-security) |

## Quick start

Requirements: Docker Desktop (Compose 2.20+); for the bank as local processes and the tests also
Python 3.11+ and Node.js 20+.

```powershell
Copy-Item .env.example .env
Copy-Item banking-sim/.env.example banking-sim/.env
```

Fill in every value in both files (they say how). Then the whole system, bank included, in containers:

```powershell
docker compose up -d --build
```

Open http://localhost:8080 and sign in with `SIMUCORE_ADMIN_USER` / `SIMUCORE_ADMIN_PASSWORD`.
Every port is published on 127.0.0.1 only. Give the bank traffic:

```powershell
cd banking-sim; $env:BANKCTL_MODE = "docker"; python bankctl.py workload normal --rps 10 --duration 3600
```

Installation in detail, the bank as local processes, configuration, security, upgrades, backups, a
future Kubernetes deployment and connecting real infrastructure through read-only adapters:
[doc 17](docs/17-deployment.md). A guided demonstration: [doc 19](docs/19-demonstration.md).

## Results

All measured on the running system; nothing is estimated or copied from elsewhere. Testing report
and performance evaluation: [doc 18](docs/18-testing-and-evaluation.md), including the ten
end-to-end experiments and what did not work as hoped.

## Documentation

| | |
|---|---|
| [16 · The system as built](docs/16-system-overview.md) | components, data flow, security boundaries |
| [17 · Installation, deployment and security](docs/17-deployment.md) | install, Compose, configuration, sign-in and roles, audit, approvals, Kubernetes, read-only adapters |
| [18 · Testing and evaluation](docs/18-testing-and-evaluation.md) | test suites, ten end-to-end experiments, performance |
| [19 · Demonstration workflow](docs/19-demonstration.md) | a 25-minute guided demonstration |
| [20 · Algorithms](docs/20-algorithms.md) | statuses, Isolation Forest, XGBoost, BFS, SimPy, NSGA-II, RLS |
| [API reference](docs/api/README.md) | every endpoint, WebSockets, [OpenAPI](docs/api/openapi.json) |
| [05 · Database schema](docs/05-database-schema.md) | tables, roles, migrations |
| [08](docs/08-banking-microservices.md) – [15](docs/15-optimization-calibration.md) | one document per part, with its own validation |
| [01](docs/01-system-architecture.md) – [07](docs/07-roadmap.md) | the original design of Phase 1 and the roadmap |

## Repository

```
backend/        FastAPI: digital twin core, propagation, what-if, optimisation, calibration, security
frontend/       React + TypeScript + Three.js 3D interface; e2e/ tests in a real browser
banking-sim/    eight simulated banking microservices, workloads, fault injection (bankctl.py)
monitoring/     monitoring service: collection, quality checks, history, streaming
intelligence/   AI service: Isolation Forest, XGBoost, training and validation
database/       PostgreSQL schema and migrations
infra/          Docker Compose, Prometheus, Grafana; tests/ stack check
experiments/    the ten end-to-end experiments and their results
tools/          helpers for the test harnesses
docs/           documentation
```

## Tests

```powershell
cd backend; .\.venv\Scripts\python -m pytest -q
cd frontend; npm test; npm run typecheck; npm run build
```

```powershell
cd frontend; node e2e/run.mjs                                   # 46 checks in Edge, about 40 minutes
backend\.venv\Scripts\python infra/tests/stack_check.py         # the Docker stack, about 3 minutes
backend\.venv\Scripts\python experiments/run_experiments.py     # ten end-to-end experiments, about 50 minutes
```

Each part also has a live check against the running bank; see its document.

## Security restrictions

No connection to real banking customer accounts, no access to real financial records, no
modification of transactions, no automatic deployment of infrastructure changes. Recommendations
are recommendations; any operational action needs a recorded human approval by someone other than
the requester and is carried out outside SimuCore.
