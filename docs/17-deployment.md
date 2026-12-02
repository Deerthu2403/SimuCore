# 17 · Installation, deployment and security

## 1. Installation

**Requirements**: Windows 10/11, macOS or Linux; Docker Desktop (or Docker Engine with Compose
2.20+); for development and the test harnesses also Python 3.11+ and Node.js 20+; about 8 GB of
free memory. Microsoft Edge (or Chrome) for the browser tests.

```powershell
git clone https://github.com/Deerthu2403/SimuCore.git
cd SimuCore
Copy-Item .env.example .env
Copy-Item banking-sim/.env.example banking-sim/.env
```

Fill in `.env`: every password is required and must be your own random value. To generate one:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(24))"
```

| Setting | Purpose |
|---|---|
| `POSTGRES_PASSWORD`, `*_DB_PASSWORD` | one database role per service, each with only the rights it needs |
| `GRAFANA_ADMIN_PASSWORD` | Grafana's own administrator |
| `SIMUCORE_AUTH_SECRET` | signs the session cookies (keep it secret; changing it signs everybody out) |
| `SIMUCORE_ADMIN_USER`, `SIMUCORE_ADMIN_PASSWORD` | the first administrator, created at the first start (password ≥ 12 characters) |
| `SIMUCORE_SECURE_COOKIES` | `true` when the page is served over HTTPS |
| `SIMUCORE_LOG_FORMAT` | `json` (one object per line, for a log collector) or `text` |
| `SIMUCORE_TELEMETRY_ADAPTER` | data of the old API v1 (`simulated` by default) |
| `MONITOR_SOURCE` | where the monitoring service reads: `prometheus` (default) or `direct` |

In `banking-sim/.env` set `BANK_INTERNAL_KEY` (a random value): the key the bank's services use
among themselves and for fault injection.

For development without Docker (backend and frontend only, see README):

```powershell
cd backend; python -m venv .venv; .\.venv\Scripts\pip install -r requirements-dev.txt
cd ..\frontend; npm install
cd ..\banking-sim; python -m venv .venv; .\.venv\Scripts\pip install -r requirements.txt
cd ..\monitoring; python -m venv .venv; .\.venv\Scripts\pip install -r requirements.txt
cd ..\intelligence; python -m venv .venv; .\.venv\Scripts\pip install -r requirements.txt
```

## 2. Deployment with Docker Compose

**Everything in containers** (platform and bank), from the repository root:

```powershell
docker compose up -d --build
```

The root `docker-compose.yml` includes `infra/docker-compose.yml` (PostgreSQL, a one-shot
migration, monitoring, AI service, backend, frontend, Prometheus, Grafana, exporters) and
`banking-sim/docker-compose.yml` (the eight services). Open http://localhost:8080 and sign in.

**Bank as local processes** (how the experiments ran: faults and crashes are simplest there):

```powershell
docker compose --env-file .env -f infra/docker-compose.yml up -d --build
cd banking-sim; .\.venv\Scripts\python bankctl.py up
.\.venv\Scripts\python bankctl.py workload normal --duration 3600
```

What starts, in order: PostgreSQL → `migrate` (applies `database/migrations` once each and sets
the roles' rights) → monitoring, AI service, backend → frontend. The application containers run as
unprivileged users with `no-new-privileges`, have health checks, and are restarted after a crash
(up to five times; they do not start by themselves with Docker). All ports are
published on 127.0.0.1 only: nothing is reachable from other machines.

| Service | URL |
|---|---|
| 3D interface | http://localhost:8080 (sign in) |
| Backend API | http://localhost:8000/docs (sign in through the page first) |
| Monitoring API, AI API | http://localhost:8200/docs, http://localhost:8300/docs (local only) |
| Prometheus, Grafana | http://localhost:9090, http://localhost:3000 |

**Upgrades**: `git pull` and `docker compose up -d --build`. New migrations are applied by
`migrate`; data volumes are kept. **Backups**: `docker exec simucore-postgres-1 pg_dump -U
simucore simucore > backup.sql`. Removing everything including data: `docker compose down
--volumes`.

**Users**: the administrator adds users through the API (`POST /api/v2/users` with user name,
password ≥ 12 characters and role) and changes or deactivates them (`PATCH /api/v2/users/{name}`).

## 3. Logging and error handling

* Every request gets an id (`X-Request-ID`, kept from the caller when well-formed, otherwise new),
  returned in the answer and written into every log line and audit entry about it.
* The backend logs one access line per request (method, path, status, duration, user) and, with
  `SIMUCORE_LOG_FORMAT=json`, every line as a JSON object for a log collector
  (`docker compose logs backend`).
* An unexpected error answers `500 {"detail": "Internal error", "request_id": ...}`; the stack
  trace goes to the log only, never to the client. Validation errors answer 422 with the field.
* Each service reports its own health (`/api/v1/health`, `/health`), and the twin reports whether
  its sources are live (`/api/v2/twin/sync`); a lost source turns the scene grey and every status
  to *unknown* rather than showing old data as current.

## 4. Security

**Sign-in.** Users are stored in PostgreSQL (`app_user`), passwords as PBKDF2-SHA256 with 600 000
iterations and a random salt. A successful sign-in sets a session cookie: signed with
`SIMUCORE_AUTH_SECRET` (HMAC-SHA256), HttpOnly (the page's scripts cannot read it), SameSite=Strict,
Secure behind HTTPS, valid 8 hours; signing out revokes it. Five failed attempts per user and client
within five minutes block further attempts for that time. Unknown users and wrong passwords take
the same time and get the same answer.

**Roles** (each includes the ones before):

| Role | May |
|---|---|
| viewer | see everything: twin, history, propagation, AI opinions, simulations, optimisations |
| operator | also run what-if simulations, optimisations and self-calibration; request approvals |
| engineer | also read the audit trail |
| admin | also decide on approval requests (never their own) and manage users |

**API and WebSockets.** Every API route except health, readiness and Prometheus metrics needs a
session (a test checks all 49); the role is checked per route. Every changing request must carry
`X-Requested-With: simucore`, which another web site cannot send without the server's consent
(CORS is limited to the page's own origin): together with SameSite cookies this prevents
cross-site request forgery. The WebSockets accept a connection only with a valid session and an
allowed `Origin`. The monitoring and AI services have no sign-in of their own; through the page
they are reached only after nginx has asked the backend whether the session is valid
(`auth_request`), and their own ports are local only.

**Web page.** nginx sends a strict Content-Security-Policy (only the page's own scripts and
connections, no framing), `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy` and
`Permissions-Policy`. The page stores nothing in the browser.

**Audit trail.** Every sign-in (successful or not), sign-out, refused access, every changing
request (with its result), every user change and every approval step is written to `audit_log`:
time, actor, role, action, target, outcome, client, request id. The table is append-only: a
database trigger refuses every UPDATE and DELETE, also for the database owner. Engineers and
administrators read it in the page (Optimise tab) or through `GET /api/v2/audit`.

**Approvals.** SimuCore never changes the bank. Its recommendations (configurations, simulations)
are recommendations; to act on one, an operator files a request (`POST /api/v2/approvals`), and
an administrator who is not the requester approves or rejects it (enforced by the API and by a
check constraint in the database). An approved request records a human decision; carrying it out
is a separate change made by people through the bank's own change process. There is no executor
in SimuCore.

**Data and rights.** Synthetic data only: the bank's customers, accounts and transactions are
generated. Each service uses its own database role (`monitor_writer`, `twin_writer`, `ai_writer`,
`grafana_reader`) with only the rights it needs; no service can change another's records. Secrets
come from the environment, never from the repository (`.env` is ignored by git).

### Restrictions that hold for every future extension

* No connection to real banking customer accounts and no access to real financial records.
* No modification of transactions or of any system of the bank.
* No automatic deployment of infrastructure changes; every operational action needs a human
  approval, recorded in the audit trail, and is carried out outside SimuCore.

## 5. Future Kubernetes deployment

```mermaid
flowchart TB
  subgraph edge["Ingress"]
    ING["Ingress controller<br/>TLS, WAF, rate limits"]
  end
  subgraph ns["Namespace simucore (NetworkPolicies: deny by default)"]
    FE["frontend<br/>Deployment ×2"]
    BE["backend<br/>Deployment ×2<br/>(sessions are stateless)"]
    W["optimisation workers<br/>Job / Deployment, HPA"]
    MON["monitoring<br/>Deployment ×1"]
    AI["ai-service<br/>Deployment ×1"]
    PROM["Prometheus<br/>(operator)"]
  end
  subgraph data["Data"]
    PG[("PostgreSQL<br/>managed or StatefulSet,<br/>backups, PITR")]
  end
  subgraph sec["Secrets"]
    VAULT["Secret store<br/>(External Secrets / Vault)"]
    OIDC["Identity provider<br/>(OIDC)"]
  end
  subgraph bank["Bank's network (read-only)"]
    ADP["Telemetry adapters<br/>(approved, read-only)"]
  end
  ING --> FE --> BE
  ING --> BE
  BE --> PG
  MON --> PG
  AI --> PG
  BE --> W
  PROM --> MON
  ADP -->|"one-way, read-only"| PROM
  VAULT -.-> BE & MON & AI
  OIDC -.-> BE
```

* One Deployment per service, as now one container per service; the backend scales out because
  sessions are signed cookies (revocations would move to a shared store such as Redis).
* The what-if engine and NSGA-II move from the backend's worker processes to a queue of worker
  Pods (Kubernetes Jobs or a Deployment scaled by the queue's length).
* PostgreSQL managed by the platform (or a StatefulSet with an operator), with backups and
  point-in-time recovery; migrations as a Job before each release.
* Secrets from a secret store instead of `.env`; sign-in through the bank's identity provider
  (OIDC) instead of local passwords, roles mapped from its groups.
* NetworkPolicies allow only the flows of section 2 of doc 16; Pods run as non-root with
  read-only file systems; images are scanned and signed; resource requests and limits on every
  container; liveness and readiness probes from the existing health endpoints.
* Observability: the services already expose Prometheus metrics and JSON logs, which the cluster's
  Prometheus and log collector pick up.

## 6. Connecting real banking infrastructure: read-only telemetry adapters

SimuCore is built so that a real bank can be observed without being touched. The twin core reads
only what the monitoring service publishes; the monitoring service reads only metrics. To connect
a real environment:

1. **Approval first**: the bank's security and change processes approve which systems may be
   observed, which metrics, by whom, and for how long; the approval is recorded.
2. **Telemetry only**: adapters read *operational* metrics (latency, rates, errors, CPU,
   memory, connection pools, calls between services) from the bank's existing monitoring
   (Prometheus federation, OpenTelemetry collectors, APM exports). They never read customer data,
   account data, transaction contents or logs with personal data, and they never call business APIs.
3. **Read-only by construction**: the adapter base class (`backend/app/adapters/base.py`) offers
   only read operations; the monitoring service's sources (`monitoring/monitor/sources/`) only
   issue GET requests or PromQL queries. A new adapter implements the same interfaces; there is
   no write path to add.
4. **One-way network**: the adapter runs inside the bank's network and pushes (or is scraped)
   outward through a one-way channel; SimuCore has no route into the bank's systems.
5. **Least privilege**: the adapter's credentials are read-only service accounts for the
   monitoring system only, stored in the bank's secret store, rotated, and audited.
6. **Mapping**: the bank's service inventory (CMDB, service mesh) provides the dependency map
   that `banking-sim/dependency_map.json` provides today; the twin builds its virtual
   infrastructure from it.
7. **Validation before trust**: as with the simulated bank, the twin's statuses, the AI models
   and the simulation are validated against the real environment's measurements before anyone
   relies on them; the AI models are retrained on that environment's normal operation.

What stays the same: recommendations remain recommendations, and any operational action stays a
human decision through the approval workflow, carried out by the bank's own people and processes.
