-- Self-expiring, purpose-bound research permissions (app.core.permission).
--
-- Before this, a steward approval sat in `approved_pending_release` indefinitely: the release path
-- re-pinned the dataset and consent-policy version, which catches the DATA changing, but nothing
-- expressed that an approval itself goes stale. An approval granted in March could be cashed in in
-- December against an unchanged dataset.
--
-- The grant TERMS are insert-only. A permission that could be edited after issue would be no
-- constraint at all, so UPDATE is revoked outright and revocation is a separate appended row.
-- Consumption (`permission_epsilon`) is a ledger and is updated, exactly as epsilon_ledger is.
CREATE TABLE IF NOT EXISTS genomeguard_runtime.research_permissions (
  permission_id TEXT PRIMARY KEY,
  requester_id BIGINT NOT NULL REFERENCES genomeguard_runtime.requesters(id),
  organization_id TEXT,
  issued_by TEXT NOT NULL,
  issued_at DOUBLE PRECISION NOT NULL,
  expires_at DOUBLE PRECISION NOT NULL,
  not_before DOUBLE PRECISION,
  purposes_json TEXT NOT NULL,
  diseases_json TEXT,
  max_data_level TEXT NOT NULL,
  cohort_ids_json TEXT,
  populations_json TEXT,
  dataset_version TEXT,
  policy_version TEXT,
  max_epsilon DOUBLE PRECISION,
  note TEXT,
  created_at TEXT,
  CONSTRAINT research_permissions_must_expire CHECK (expires_at > issued_at)
);

CREATE INDEX IF NOT EXISTS research_permissions_requester
  ON genomeguard_runtime.research_permissions(requester_id, expires_at);

CREATE TABLE IF NOT EXISTS genomeguard_runtime.permission_revocations (
  permission_id TEXT PRIMARY KEY
    REFERENCES genomeguard_runtime.research_permissions(permission_id),
  revoked_at DOUBLE PRECISION NOT NULL,
  revoked_by TEXT NOT NULL,
  reason TEXT,
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS genomeguard_runtime.permission_epsilon (
  permission_id TEXT PRIMARY KEY
    REFERENCES genomeguard_runtime.research_permissions(permission_id),
  epsilon_spent DOUBLE PRECISION NOT NULL,
  updated_at TEXT
);

-- Issuing and revoking are steward actions; a requester must never mint or extend its own grant.
ALTER TABLE genomeguard_runtime.research_permissions ENABLE ROW LEVEL SECURITY;
ALTER TABLE genomeguard_runtime.research_permissions FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS research_permissions_admin_insert
  ON genomeguard_runtime.research_permissions;
CREATE POLICY research_permissions_admin_insert ON genomeguard_runtime.research_permissions
  FOR INSERT WITH CHECK (current_setting('gg.admin_access', true) = 'on');
-- Every request must be authorized against the live grants, so the runtime may read them.
DROP POLICY IF EXISTS research_permissions_read ON genomeguard_runtime.research_permissions;
CREATE POLICY research_permissions_read ON genomeguard_runtime.research_permissions
  FOR SELECT USING (true);

ALTER TABLE genomeguard_runtime.permission_revocations ENABLE ROW LEVEL SECURITY;
ALTER TABLE genomeguard_runtime.permission_revocations FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS permission_revocations_admin_insert
  ON genomeguard_runtime.permission_revocations;
CREATE POLICY permission_revocations_admin_insert ON genomeguard_runtime.permission_revocations
  FOR INSERT WITH CHECK (current_setting('gg.admin_access', true) = 'on');
-- A revocation that the runtime could not see would not be enforced, so reads stay open.
DROP POLICY IF EXISTS permission_revocations_read ON genomeguard_runtime.permission_revocations;
CREATE POLICY permission_revocations_read ON genomeguard_runtime.permission_revocations
  FOR SELECT USING (true);

ALTER TABLE genomeguard_runtime.permission_epsilon ENABLE ROW LEVEL SECURITY;
ALTER TABLE genomeguard_runtime.permission_epsilon FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS permission_epsilon_scoped_write ON genomeguard_runtime.permission_epsilon;
CREATE POLICY permission_epsilon_scoped_write ON genomeguard_runtime.permission_epsilon
  FOR ALL
  USING (
    current_setting('gg.admin_access', true) = 'on'
    OR NULLIF(current_setting('gg.organization_id', true), '') IS NOT NULL
    OR current_setting('gg.allow_unscoped_demo', true) = 'on'
  )
  WITH CHECK (
    current_setting('gg.admin_access', true) = 'on'
    OR NULLIF(current_setting('gg.organization_id', true), '') IS NOT NULL
    OR current_setting('gg.allow_unscoped_demo', true) = 'on'
  );

DO $gg_permission_privileges$
DECLARE
  runtime_role text;
BEGIN
  FOREACH runtime_role IN ARRAY ARRAY['genomeguard_runtime', 'genomeguard_app_runtime']
  LOOP
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = runtime_role) THEN
      EXECUTE format(
        'GRANT SELECT, INSERT ON TABLE genomeguard_runtime.research_permissions, '
        'genomeguard_runtime.permission_revocations TO %I',
        runtime_role
      );
      EXECUTE format(
        'GRANT SELECT, INSERT, UPDATE ON TABLE genomeguard_runtime.permission_epsilon TO %I',
        runtime_role
      );
      -- Grant terms and revocations are historical facts: never rewritable, never erasable.
      EXECUTE format(
        'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE genomeguard_runtime.research_permissions, '
        'genomeguard_runtime.permission_revocations FROM %I',
        runtime_role
      );
      EXECUTE format(
        'REVOKE DELETE, TRUNCATE ON TABLE genomeguard_runtime.permission_epsilon FROM %I',
        runtime_role
      );
    END IF;
  END LOOP;
END;
$gg_permission_privileges$;
