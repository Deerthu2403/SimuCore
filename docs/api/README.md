# API reference

Generated from the backend's OpenAPI document ([openapi.json](openapi.json); interactive at http://localhost:8000/docs). The WebSockets and the monitoring and AI services are described below the table.

**Access**: every route needs a signed-in session (cookie from `POST /api/v2/auth/login`) except `/api/v1/health`, `/api/v1/ready`, the sign-in itself and `/metrics`. Reading needs the role *viewer*; starting simulations, optimisations and calibration needs *operator*; the audit trail *engineer*; users and approval decisions *admin*. Every POST/PATCH also needs the header `X-Requested-With: simucore`.

## security

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v2/approvals` | Approvals |
| POST | `/api/v2/approvals` | Asks for a human decision on an operational action, e.g. applying a recommended |
| POST | `/api/v2/approvals/{request_id}/decision` | Decide |
| GET | `/api/v2/audit` | Audit |
| GET | `/api/v2/auth/check` | For the web server (nginx auth_request): 204 if the session is valid, 401 otherwise. |
| POST | `/api/v2/auth/login` | Login |
| POST | `/api/v2/auth/logout` | Logout |
| GET | `/api/v2/auth/me` | Me |
| GET | `/api/v2/users` | Users |
| POST | `/api/v2/users` | Create User |
| PATCH | `/api/v2/users/{username}` | Change User |

## digital twin v2

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v2/twin` | The complete digital twin: every component and link with status, metrics, dependencies. |
| GET | `/api/v2/twin/catalogue` | Statuses and their meaning, types, layers, units. |
| GET | `/api/v2/twin/components` | Components |
| GET | `/api/v2/twin/components/{component_id}` | Component |
| GET | `/api/v2/twin/components/{component_id}/dependencies` | Everything it depends on and everything that depends on it, directly and indirectly. |
| GET | `/api/v2/twin/history/state` | The complete twin as it was at one moment, with the metrics measured then. |
| GET | `/api/v2/twin/history/timeline/{component_id}` | Intervals of unchanged status, and the share of time spent in each. |
| GET | `/api/v2/twin/history/transitions` | Every change of status, newest first. |
| GET | `/api/v2/twin/insights` | What the AI service thinks about each component: anomalies (Isolation Forest) and predicted |
| GET | `/api/v2/twin/links` | Links |
| GET | `/api/v2/twin/links/{link_id}` | Link |
| GET | `/api/v2/twin/propagation` | How the current, confirmed failures may spread. Empty if nothing has failed. |
| GET | `/api/v2/twin/propagation/analyze` | What would happen if these components failed. Nothing is stored and nothing is changed. |
| GET | `/api/v2/twin/propagation/critical` | Every component failing alone, ranked by what it would do to the rest. |
| GET | `/api/v2/twin/propagation/events` | Stored propagation events: what was expected, and what happened. |
| GET | `/api/v2/twin/propagation/events/live` | The events of this run of the twin, also without a database. Most recent first. |
| GET | `/api/v2/twin/propagation/graph` | The directed, weighted graph the analysis uses: a -> b means a depends on b. |
| GET | `/api/v2/twin/structure` | Only what exists and how it connects. Rarely changes: supports If-None-Match. |
| GET | `/api/v2/twin/summary` | Summary |
| GET | `/api/v2/twin/sync` | How well the twin is synchronised. |

## what-if simulation

| Method | Path | What it does |
|---|---|---|
| POST | `/api/v2/whatif/calibrate` | Averages the twin's measurements for ``seconds`` and fits the model to them. Reads only. |
| POST | `/api/v2/whatif/run` | Simulates the baseline and the scenario on the virtual state and compares them. The result |
| GET | `/api/v2/whatif/runs` | Recent simulations, most recent first: from the database if there is one. |
| GET | `/api/v2/whatif/runs/{run_id}` | One Run |
| GET | `/api/v2/whatif/runs/{run_id}/report` | Report |
| GET | `/api/v2/whatif/scenarios` | The ten kinds of change and how a simulated status is decided. |
| GET | `/api/v2/whatif/state` | The virtual state simulations run on: calibrated if a calibration is recent, otherwise the |

## optimisation and self-calibration

| Method | Path | What it does |
|---|---|---|
| POST | `/api/v2/optimize` | Starts an optimisation. Recommendations only: nothing is applied to the bank. |
| GET | `/api/v2/optimize/jobs/{job_id}` | Job |
| GET | `/api/v2/optimize/model` | Decision variables, objectives, constraints and the price list used. |
| GET | `/api/v2/optimize/runs` | Runs |
| GET | `/api/v2/optimize/runs/{run_id}` | One |
| GET | `/api/v2/optimize/runs/{run_id}/report` | Run Report |
| GET | `/api/v2/whatif/calibration` | The model's current parameters, the RLS estimators and the recent cycles. |
| POST | `/api/v2/whatif/calibration/cycle` | Runs one self-calibration cycle now: predicted against measured, RLS update. It changes |
| GET | `/api/v2/whatif/calibration/history` | Calibration History |

## twin

| Method | Path | What it does |
|---|---|---|
| POST | `/api/v1/propagation/analyze` | Analyze Propagation |
| GET | `/api/v1/topology` | Topology |
| GET | `/api/v1/twin/nodes/{node_id}` | Node Detail |
| GET | `/api/v1/twin/state` | Twin State |

## health

| Method | Path | What it does |
|---|---|---|
| GET | `/api/v1/health` | Health |
| GET | `/api/v1/ready` | Ready |

## WebSockets

| Path | Served by | Content |
|---|---|---|
| `/ws/v2/twin` | backend | the twin: a snapshot, then deltas with versions; `{"type": "resync"}` and `{"type": "subscribe", ...}` from the client. Needs a session and an allowed origin. Format: [twin-v2.schema.json](twin-v2.schema.json) |
| `/ws/twin` | backend | API v1 twin stream (Phase 1). Needs a session. |
| `/monitoring/ws/metrics` | monitoring (through nginx) | every measurement, every 2 s. Needs a session through the page. |
| `/ws/insights` | AI service (internal) | the AI's opinions; read by the backend only |

## Monitoring and AI services

Their own OpenAPI pages: http://localhost:8200/docs and http://localhost:8300/docs (local only). Through the page they are reached under `/monitoring/` and `/ai/` after the session check. Both only read and record; neither can change the bank.
