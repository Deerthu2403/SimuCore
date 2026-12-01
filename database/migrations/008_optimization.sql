-- Phase 9: configuration optimisation (NSGA-II) and self-calibration (RLS).
-- (optimization_run and optimization_solution of 001_init.sql were placeholders of Phase 1 with another
-- design; they stay unused and untouched.)
-- Optimisation results are recommendations only; nothing in this table is ever applied.

CREATE TABLE optimization_result (
  id               uuid PRIMARY KEY,
  created_at       timestamptz NOT NULL,
  twin_run_id      uuid,
  settings         jsonb NOT NULL,       -- peak factor, budget, availability target, seed ...
  pop_size         integer NOT NULL CHECK (pop_size BETWEEN 4 AND 500),
  generations      integer NOT NULL CHECK (generations BETWEEN 0 AND 500),
  evaluations      integer NOT NULL CHECK (evaluations >= 0),
  current          jsonb NOT NULL,       -- the configuration of the bank, evaluated the same way
  front            jsonb NOT NULL,       -- the Pareto-optimal configurations
  recommendations  jsonb NOT NULL,
  history          jsonb NOT NULL,       -- hypervolume per generation
  state            jsonb NOT NULL,       -- the virtual state it was computed on
  origin           text CHECK (origin IN ('measured', 'synthetic'))
);
CREATE INDEX optimization_result_created_idx ON optimization_result (created_at DESC);

CREATE TABLE calibration_event (
  id               uuid PRIMARY KEY,
  ts               timestamptz NOT NULL,
  twin_run_id      uuid,
  accepted         boolean NOT NULL,
  reason           text NOT NULL,
  eligible         text[] NOT NULL,      -- services that took part
  latency_mape_before real,
  latency_mape_after  real,
  cpu_mae_before   real,
  cpu_mae_after    real,
  params_before    jsonb,
  params_after     jsonb,
  detail           jsonb NOT NULL,       -- errors per service, updates and their reasons
  origin           text CHECK (origin IN ('measured', 'synthetic'))
);
CREATE INDEX calibration_event_ts_idx ON calibration_event (ts DESC);

CREATE OR REPLACE FUNCTION prune_twin_history(keep_days integer) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE n integer; total integer := 0;
BEGIN
  IF keep_days < 7 THEN RAISE EXCEPTION 'refusing to keep less than 7 days'; END IF;
  DELETE FROM twin_transition WHERE ts < now() - make_interval(days => keep_days);
  GET DIAGNOSTICS n = ROW_COUNT; total := total + n;
  DELETE FROM twin_snapshot WHERE ts < now() - make_interval(days => keep_days);
  GET DIAGNOSTICS n = ROW_COUNT; total := total + n;
  DELETE FROM propagation_event WHERE opened_at < now() - make_interval(days => keep_days);
  GET DIAGNOSTICS n = ROW_COUNT; total := total + n;
  DELETE FROM whatif_run WHERE created_at < now() - make_interval(days => keep_days * 4);
  GET DIAGNOSTICS n = ROW_COUNT; total := total + n;
  DELETE FROM optimization_result WHERE created_at < now() - make_interval(days => keep_days * 4);
  GET DIAGNOSTICS n = ROW_COUNT; total := total + n;
  DELETE FROM calibration_event WHERE ts < now() - make_interval(days => keep_days);
  GET DIAGNOSTICS n = ROW_COUNT; total := total + n;
  RETURN total;
END $$;
REVOKE ALL ON FUNCTION prune_twin_history(integer) FROM PUBLIC;
