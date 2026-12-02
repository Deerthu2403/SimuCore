# 05 — Database Schema (PostgreSQL 16)

The executable DDL is in [`database/schema/001_init.sql`](../database/schema/001_init.sql)
and is applied automatically by the Postgres container on first start.
Later schema changes are plain SQL migrations in
`database/migrations/`.

## ER overview

```mermaid
erDiagram
  telemetry_source ||--o{ metric_sample : produces
  topology_version ||--o{ infra_node : contains
  topology_version ||--o{ infra_edge : contains
  infra_node ||--o{ infra_edge : "source/target"
  infra_node ||--o{ metric_sample : has
  infra_node ||--o{ anomaly_event : has
  ml_model ||--o{ prediction : made
  infra_node ||--o{ prediction : about
  prediction ||--o| prediction_outcome : resolved_by
  ml_model ||--o{ calibration_run : calibrated_in
  simulation_scenario ||--o{ simulation_run : executed_as
  simulation_run ||--o{ simulation_metric : produces
  optimization_run ||--o{ optimization_solution : yields
  recommendation ||--|| explanation : explained_by
  incident ||--o{ recommendation : triggers
```

## Tables

| Group | Table | Purpose |
|---|---|---|
| Topology | `topology_version` | immutable versions of the structure (for replay / audits) |
| | `infra_node` | service, database, server, network, cache, queue, gateway… |
| | `infra_edge` | dependency `source → target` (source depends on target) with `weight` |
| Telemetry | `telemetry_source` | registered adapters (type, endpoint, read_only flag) |
| | `metric_sample` | time-series, **range-partitioned by month** on `ts` |
| | `node_state_snapshot` | periodic health snapshots (cheap replay in UI timeline) |
| Intelligence | `ml_model` | model registry: type, version, params, metrics, artefact path |
| | `anomaly_event` | detected anomalies |
| | `prediction` | failure predictions |
| | `prediction_outcome` | actual result paired with prediction → calibration input |
| | `calibration_run` | calibration history (before/after metrics, drift, action) |
| Simulation | `simulation_scenario` | reusable what-if definitions (faults JSONB) |
| | `simulation_run` | each execution (seed, params version, status) |
| | `simulation_metric` | time-series KPIs of a run |
| | `propagation_analysis` | stored blast-radius results |
| Optimisation | `optimization_run` | NSGA-II configuration & status |
| | `optimization_solution` | Pareto-front members (decision vector + objectives) |
| Decisions | `incident` | detected/simulated incidents |
| | `recommendation` | advisory actions, priority, status |
| | `explanation` | factors, evidence, narrative for a recommendation |
| Governance | `app_user` | users & roles |
| | `audit_log` | every user action and adapter access |

Design notes:

* UUID primary keys (`gen_random_uuid()`), `timestamptz` everywhere (UTC).
* Flexible per-kind attributes and metrics use `JSONB` with GIN indexes; the hot
  standard metrics are columns on `metric_sample` for fast aggregation.
* Enumerations are PostgreSQL `ENUM` types mirroring `app/domain/models.py`.
* `002_grafana_readonly.sh` creates `grafana_reader`, which can only `SELECT`. Grafana uses it, never
  the owner's account.
* **Partitions.** PostgreSQL refuses to create a monthly partition once rows for that month sit in the
  default partition. `ensure_metric_partitions()` creates them ahead of time and, if it is late, moves
  such rows; the monitoring service calls it hourly.
* Changes after `001` and `002` are in `database/migrations/`, applied once each by the `migrate`
  container. `003_monitoring.sql` adds the full metric set, `origin`, infrastructure samples and
  monitoring events; `004_links_and_twin.sql` adds network connections, the bank database's pool and
  the history of the digital twin.
* The rule "every recommendation has an explanation" is enforced by the Python contract, not yet by
  the database: a recommendation row can exist without an explanation row.
* Retention: raw `metric_sample` partitions dropped after 30 days (configurable);
  downsampled aggregates kept (Phase 2 materialised view `metric_sample_5m`).

## As built (Phase 10)

Generated from the running database: every table, the file that created it, the service role that may write it,
and its columns (`?` = may be null). Tables of `001_init.sql` without a writer were designed in Phase 1 for later
phases that were built differently (for example `optimization_run`: optimisations are in `optimization_result`);
they stay empty. Measurement tables are partitioned by day (partitions not listed). `grafana_reader` reads
everything; each writer reads what it needs. Migrations: `database/migrations/*.sql`, applied once each by
`database/migrate.sh`.

| Table | Created by | Written by |
|---|---|---|
| `action_request` | 009_security.sql | twin_writer |
| `anomaly_event` | 001_init.sql | ai_writer |
| `app_user` | 001_init.sql | twin_writer |
| `audit_log` | 001_init.sql | twin_writer (insert only; append-only for all) |
| `calibration_event` | 008_optimization.sql | twin_writer |
| `calibration_run` | 001_init.sql | – (unused) |
| `explanation` | 001_init.sql | – (unused) |
| `incident` | 001_init.sql | – (unused) |
| `infra_edge` | 001_init.sql | – (unused) |
| `infra_metric_sample` | 003_monitoring.sql | monitor_writer |
| `infra_node` | 001_init.sql | – (unused) |
| `link_metric_sample` | 004_links_and_twin.sql | monitor_writer |
| `metric_sample` | 001_init.sql | monitor_writer |
| `ml_model` | 001_init.sql | ai_writer |
| `monitoring_event` | 003_monitoring.sql | monitor_writer |
| `node_state_snapshot` | 001_init.sql | – (unused) |
| `optimization_result` | 008_optimization.sql | twin_writer |
| `optimization_run` | 001_init.sql | – (unused) |
| `optimization_solution` | 001_init.sql | – (unused) |
| `prediction` | 001_init.sql | ai_writer |
| `prediction_outcome` | 001_init.sql | ai_writer |
| `prediction_warning` | 005_intelligence.sql | ai_writer |
| `propagation_analysis` | 001_init.sql | – (unused) |
| `propagation_event` | 006_propagation.sql | twin_writer |
| `recommendation` | 001_init.sql | – (unused) |
| `schema_migration` | migrate.sh | migrate (owner) |
| `simulation_metric` | 001_init.sql | – (unused) |
| `simulation_run` | 001_init.sql | – (unused) |
| `simulation_scenario` | 001_init.sql | – (unused) |
| `telemetry_source` | 001_init.sql | monitor_writer |
| `topology_version` | 001_init.sql | – (unused) |
| `twin_snapshot` | 004_links_and_twin.sql | twin_writer |
| `twin_structure` | 004_links_and_twin.sql | twin_writer |
| `twin_transition` | 004_links_and_twin.sql | twin_writer |
| `whatif_run` | 007_whatif.sql | twin_writer |

### Columns

* **`action_request`**: id `uuid`, created_at `timestamp with time zone`, requested_by `text`, kind `text`, title `text`, source_ref? `text`, details `jsonb`, status `text`, decided_by? `text`, decided_at? `timestamp with time zone`, decision_note? `text`
* **`anomaly_event`**: id `uuid`, ts `timestamp with time zone`, node_id `text`, score `real`, severity `severity`, contributing_metrics `jsonb`, model_id? `uuid`, last_seen `timestamp with time zone`, closed_at? `timestamp with time zone`, level `text`, condition `text`, origin `text`
* **`app_user`**: id `uuid`, username `text`, display_name? `text`, role `user_role`, created_at `timestamp with time zone`, password_hash? `text`, active `boolean`, last_login? `timestamp with time zone`
* **`audit_log`**: id `bigint`, ts `timestamp with time zone`, actor `text`, action `text`, target? `text`, details `jsonb`, role? `text`, outcome? `text`, request_id? `text`, client? `text`
* **`calibration_event`**: id `uuid`, ts `timestamp with time zone`, twin_run_id? `uuid`, accepted `boolean`, reason `text`, eligible `text[]`, latency_mape_before? `real`, latency_mape_after? `real`, cpu_mae_before? `real`, cpu_mae_after? `real`, params_before? `jsonb`, params_after? `jsonb`, detail `jsonb`, origin? `text`
* **`calibration_run`**: id `uuid`, started_at `timestamp with time zone`, target `text`, model_id? `uuid`, metric_name `text`, metric_before? `real`, metric_after? `real`, drift `jsonb`, action `text`, status `run_status`
* **`explanation`**: recommendation_id `uuid`, summary `text`, factors `jsonb`, evidence `jsonb`, method `text`
* **`incident`**: id `uuid`, opened_at `timestamp with time zone`, closed_at? `timestamp with time zone`, is_simulated `boolean`, severity `severity`, root_nodes `text[]`, summary? `text`
* **`infra_edge`**: topology_version `integer`, source_id `text`, target_id `text`, kind `edge_kind`, weight `real`, attributes `jsonb`
* **`infra_metric_sample`**: ts `timestamp with time zone`, component `text`, status `text`, metrics `jsonb`, origin `text`
* **`infra_node`**: id `text`, topology_version `integer`, name `text`, kind `node_kind`, layer `node_layer`, criticality `smallint`, capacity `jsonb`, attributes `jsonb`
* **`link_metric_sample`**: ts `timestamp with time zone`, source `text`, target `text`, calls_per_s? `real`, failure_rate? `real`, latency_ms? `real`, circuit? `real`, origin `text`
* **`metric_sample`**: ts `timestamp with time zone`, node_id `text`, source_id? `uuid`, cpu_pct? `real`, mem_pct? `real`, latency_ms? `real`, error_rate? `real`, rps? `real`, availability? `real`, extra `jsonb`, mem_bytes? `double precision`, latency_mean_ms? `real`, net_rx_bps? `double precision`, net_tx_bps? `double precision`, db_response_ms? `real`, active_connections? `real`, queue_length? `real`, in_flight? `real`, status `text`, origin `text`, db_pool_in_use? `real`, db_pool_size? `real`, db_failure_rate? `real`
* **`ml_model`**: id `uuid`, name `text`, version `integer`, algorithm `text`, params `jsonb`, metrics `jsonb`, artefact_uri? `text`, is_active `boolean`, trained_at `timestamp with time zone`, fingerprint? `text`
* **`monitoring_event`**: id `uuid`, opened_at `timestamp with time zone`, last_seen `timestamp with time zone`, closed_at? `timestamp with time zone`, kind `text`, severity `severity`, service? `text`, metric? `text`, message `text`
* **`node_state_snapshot`**: ts `timestamp with time zone`, twin_version `bigint`, node_id `text`, status `health_status`, metrics `jsonb`
* **`optimization_result`**: id `uuid`, created_at `timestamp with time zone`, twin_run_id? `uuid`, settings `jsonb`, pop_size `integer`, generations `integer`, evaluations `integer`, current `jsonb`, front `jsonb`, recommendations `jsonb`, history `jsonb`, state `jsonb`, origin? `text`
* **`optimization_run`**: id `uuid`, created_at `timestamp with time zone`, algorithm `text`, objectives `text[]`, constraints `jsonb`, population `integer`, generations `integer`, seed? `integer`, status `run_status`, finished_at? `timestamp with time zone`
* **`optimization_solution`**: id `uuid`, run_id `uuid`, rank `integer`, decision `jsonb`, objective_values `jsonb`, is_recommended `boolean`
* **`prediction`**: id `uuid`, predicted_at `timestamp with time zone`, node_id `text`, target `text`, horizon_s `integer`, probability? `real`, predicted_value? `real`, top_features `jsonb`, model_id? `uuid`, origin `text`
* **`prediction_outcome`**: prediction_id `uuid`, resolved_at `timestamp with time zone`, actual_event? `boolean`, actual_value? `real`, error? `real`
* **`prediction_warning`**: id `uuid`, node_id `text`, target `text`, opened_at `timestamp with time zone`, closed_at? `timestamp with time zone`, horizon_s `integer`, probability `real`, peak `real`, reasons `jsonb`, outcome `text`, lead_s? `real`, model_id? `uuid`, origin `text`
* **`propagation_analysis`**: id `uuid`, created_at `timestamp with time zone`, origin_nodes `text[]`, method `text`, impacted `jsonb`, business_impact? `real`
* **`propagation_event`**: id `uuid`, opened_at `timestamp with time zone`, run_id `uuid`, origins `text[]`, new_origins `text[]`, graph `text`, level `text`, affected `integer`, expected `real`, business_impact `real`, predicted `text[]`, report `jsonb`, closed_at? `timestamp with time zone`, outcome? `jsonb`, origin? `text`
* **`recommendation`**: id `uuid`, created_at `timestamp with time zone`, incident_id? `uuid`, source_module `text`, source_ref? `uuid`, title `text`, action `jsonb`, target_nodes `text[]`, priority `real`, confidence? `real`, status `rec_status`
* **`schema_migration`**: name `text`, applied_at `timestamp with time zone`
* **`simulation_metric`**: run_id `uuid`, sim_t `real`, node_id `text`, metrics `jsonb`
* **`simulation_run`**: id `uuid`, scenario_id `uuid`, topology_version? `integer`, seed `integer`, params_version? `integer`, status `run_status`, kpis `jsonb`, started_at? `timestamp with time zone`, finished_at? `timestamp with time zone`
* **`simulation_scenario`**: id `uuid`, name `text`, description? `text`, faults `jsonb`, load_multiplier `real`, duration_s `integer`, created_by? `uuid`, created_at `timestamp with time zone`
* **`telemetry_source`**: id `uuid`, name `text`, adapter `text`, endpoint? `text`, read_only `boolean`, enabled `boolean`, created_at `timestamp with time zone`
* **`topology_version`**: id `uuid`, version `integer`, source `text`, checksum `text`, created_at `timestamp with time zone`
* **`twin_snapshot`**: ts `timestamp with time zone`, run_id `uuid`, version `bigint`, structure `text`, origin? `text`, statuses `jsonb`
* **`twin_structure`**: checksum `text`, created_at `timestamp with time zone`, components `jsonb`, links `jsonb`
* **`twin_transition`**: id `bigint`, ts `timestamp with time zone`, run_id `uuid`, version `bigint`, object_kind `text`, object_id `text`, from_status? `text`, to_status `text`, reason `text`, root_causes `text[]`, origin? `text`
* **`whatif_run`**: id `uuid`, created_at `timestamp with time zone`, twin_run_id? `uuid`, name `text`, changes `jsonb`, scenario `jsonb`, state `jsonb`, baseline `jsonb`, alternative `jsonb`, comparison `jsonb`, verdict `text`, success_baseline? `real`, success_alternative? `real`, p95_baseline_ms? `real`, p95_alternative_ms? `real`, source `text`, origin? `text`
