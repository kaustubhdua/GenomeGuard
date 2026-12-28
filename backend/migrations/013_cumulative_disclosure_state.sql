-- Durable state for the cumulative disclosure firewall (app.core.disclosure).
--
-- The sliding-window anomaly monitor keeps its history in process memory, so a restart erases it
-- and a requester who spaces queries beyond the window is never assessed against its earlier
-- answers. The firewall's knowledge state must therefore outlive the process: one row per release
-- the service actually answered, which is what a principal has genuinely been told.
--
-- Rows record cohort membership and released variant indices. They are governance metadata, not
-- genotypes: no allele value is stored here.
CREATE TABLE IF NOT EXISTS genomeguard_runtime.disclosure_measurements (
  id BIGSERIAL PRIMARY KEY,
  requester_id BIGINT NOT NULL REFERENCES genomeguard_runtime.requesters(id),
  dataset_id TEXT NOT NULL,
  query_ref TEXT NOT NULL,
  cohort_json TEXT NOT NULL,
  variants_json TEXT NOT NULL,
  fidelity DOUBLE PRECISION NOT NULL,
  record_level INTEGER NOT NULL,
  ts DOUBLE PRECISION NOT NULL,
  created_at TEXT
);

CREATE INDEX IF NOT EXISTS disclosure_requester
  ON genomeguard_runtime.disclosure_measurements(requester_id, dataset_id);

-- The firewall is only sound if its own record cannot be quietly edited: a principal who could
-- rewrite history could erase the earlier disclosure that makes a new request dangerous.
-- Rows are therefore append-only, and removal is reserved for an authenticated administrator
-- (consent withdrawal and post-review resets both need it).
ALTER TABLE genomeguard_runtime.disclosure_measurements ENABLE ROW LEVEL SECURITY;
ALTER TABLE genomeguard_runtime.disclosure_measurements FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS disclosure_scoped_insert ON genomeguard_runtime.disclosure_measurements;
CREATE POLICY disclosure_scoped_insert ON genomeguard_runtime.disclosure_measurements
  FOR INSERT
  WITH CHECK (
    current_setting('gg.admin_access', true) = 'on'
    OR NULLIF(current_setting('gg.organization_id', true), '') IS NOT NULL
    OR current_setting('gg.allow_unscoped_demo', true) = 'on'
  );

-- Assessing a new request requires reading the accumulated state, including a coalition's rows,
-- so the runtime may read; only an administrator may delete.
DROP POLICY IF EXISTS disclosure_runtime_read ON genomeguard_runtime.disclosure_measurements;
CREATE POLICY disclosure_runtime_read ON genomeguard_runtime.disclosure_measurements
  FOR SELECT USING (true);

DROP POLICY IF EXISTS disclosure_admin_delete ON genomeguard_runtime.disclosure_measurements;
CREATE POLICY disclosure_admin_delete ON genomeguard_runtime.disclosure_measurements
  FOR DELETE USING (current_setting('gg.admin_access', true) = 'on');

DO $gg_disclosure_privileges$
DECLARE
  runtime_role text;
BEGIN
  FOREACH runtime_role IN ARRAY ARRAY['genomeguard_runtime', 'genomeguard_app_runtime']
  LOOP
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = runtime_role) THEN
      EXECUTE format(
        'GRANT SELECT, INSERT, DELETE ON TABLE genomeguard_runtime.disclosure_measurements TO %I',
        runtime_role
      );
      EXECUTE format(
        'GRANT USAGE, SELECT ON SEQUENCE genomeguard_runtime.disclosure_measurements_id_seq TO %I',
        runtime_role
      );
      -- Never updatable: an answered release is a historical fact.
      EXECUTE format(
        'REVOKE UPDATE, TRUNCATE ON TABLE genomeguard_runtime.disclosure_measurements FROM %I',
        runtime_role
      );
    END IF;
  END LOOP;
END;
$gg_disclosure_privileges$;
