-- What-if simulations: the scenario, the virtual state it ran on, both runs and their comparison.
-- A simulation never touches the bank; this table only records what was calculated.

CREATE TABLE whatif_run (
  id                  uuid PRIMARY KEY,
  created_at          timestamptz NOT NULL,
  twin_run_id         uuid,                  -- the twin process whose state was copied
  name                text NOT NULL CHECK (length(name) BETWEEN 1 AND 120),
  changes             jsonb NOT NULL,        -- the scenario's changes
  scenario            jsonb NOT NULL,
  state               jsonb NOT NULL,        -- the virtual state, with its calibration
  baseline            jsonb NOT NULL,        -- summary and timeline of the run without changes
  alternative         jsonb NOT NULL,
  comparison          jsonb NOT NULL,
  verdict             text NOT NULL,
  success_baseline    real CHECK (success_baseline BETWEEN 0 AND 1),
  success_alternative real CHECK (success_alternative BETWEEN 0 AND 1),
  p95_baseline_ms     real CHECK (p95_baseline_ms >= 0),
  p95_alternative_ms  real CHECK (p95_alternative_ms >= 0),
  source              text NOT NULL CHECK (source IN ('twin', 'defaults')),
  origin              text CHECK (origin IN ('measured', 'synthetic'))
);
CREATE INDEX whatif_run_created_idx ON whatif_run (created_at DESC);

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
  -- simulations are kept longer: they are the record of decisions considered
  DELETE FROM whatif_run WHERE created_at < now() - make_interval(days => keep_days * 4);
  GET DIAGNOSTICS n = ROW_COUNT; total := total + n;
  RETURN total;
END $$;
REVOKE ALL ON FUNCTION prune_twin_history(integer) FROM PUBLIC;
