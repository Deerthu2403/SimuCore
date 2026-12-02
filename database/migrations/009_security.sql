-- Phase 10: sign-in, roles, audit trail and human approval of operational actions.
-- app_user and audit_log come from 001_init.sql (Phase 1, unused until now).

ALTER TABLE app_user
  ADD COLUMN password_hash text,            -- pbkdf2_sha256$iterations$salt$hash; NULL: cannot sign in
  ADD COLUMN active boolean NOT NULL DEFAULT true,
  ADD COLUMN last_login timestamptz;

ALTER TABLE audit_log
  ADD COLUMN role text,
  ADD COLUMN outcome text,                  -- 'ok', 'denied', 'failed', HTTP status ...
  ADD COLUMN request_id text,
  ADD COLUMN client text;                   -- address of the client
CREATE INDEX audit_log_actor_idx ON audit_log (actor, ts DESC);

-- The audit trail can be added to, never changed: not by the backend, not by anyone.
CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'audit_log is append-only';
END $$;
CREATE TRIGGER audit_log_no_update BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION audit_log_append_only();

-- An operational action proposed from a recommendation. SimuCore has no executor: an approved
-- request records a human decision; carrying it out is a separate, manual change process.
CREATE TABLE action_request (
  id             uuid PRIMARY KEY,
  created_at     timestamptz NOT NULL,
  requested_by   text NOT NULL,
  kind           text NOT NULL CHECK (kind IN ('apply_configuration')),
  title          text NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
  source_ref     text,                      -- e.g. optimization_result id + priority
  details        jsonb NOT NULL,
  status         text NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'approved', 'rejected', 'withdrawn')),
  decided_by     text,
  decided_at     timestamptz,
  decision_note  text,
  -- four eyes: nobody approves their own request
  CHECK (decided_by IS NULL OR status = 'withdrawn' OR decided_by <> requested_by)
);
CREATE INDEX action_request_status_idx ON action_request (status, created_at DESC);
