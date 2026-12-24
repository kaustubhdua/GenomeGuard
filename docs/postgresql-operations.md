# PostgreSQL operations and recovery

## Scope and safety boundary

Non-demo deployments use a dedicated PostgreSQL database. The production-controls branch separates the ordinary application role from the migration owner:

- `GG_DATABASE_URL`: restricted runtime URL. It must not own application tables, be superuser, have BYPASSRLS, or have CREATE on GenomeGuard schemas.
- `GG_MIGRATION_DATABASE_URL`: separate owner URL used only while applying numbered migrations. The migration connection is closed and the variable is removed from process configuration after successful startup migration.

Never expose either URL to a browser, commit either secret, or reuse another application's database. See [institutional production controls](institutional-production-controls.md) for OIDC, tenant RLS, consent and audit requirements.

## Configure a dedicated database

1. Provision a dedicated managed PostgreSQL project with an approved retention, backup and recovery plan.
2. Create a database owner/migration principal and a separate runtime principal with only required DML on the GenomeGuard schemas. The runtime principal must not have BYPASSRLS, superuser, schema CREATE or ownership privileges.
3. Configure the two URLs as separate server-side secrets.
4. Deploy to isolated synthetic staging. Verify migrations, RLS, cross-tenant denial, concurrent writes, audit ordering, consent-ledger immutability, restart persistence and API/UI behavior against the exact deployed SHA.
5. Keep readiness fail-closed until identity, consent, audit anchoring, recovery and other production gates are independently verified.

The numbered migrations are applied once and recorded in `schema_migrations`. The migration runner executes complete SQL scripts with PostgreSQL's simple-query protocol so dollar-quoted trigger/function bodies are not corrupted by semicolon splitting.

## Tenant RLS

Migrations 003 and 005 add OIDC identity bindings, organization IDs and forced RLS on requests, decisions, epsilon-ledger and alerts. The API sets transaction-local organization scope only after verifying an OIDC token and resolving the exact active binding. Admin routes use a separate context after authenticating a reviewer/steward. A missing context sees no tenant rows. The synthetic demo compatibility scope is permitted only when demo mode is enabled.

The Render staging service has **not yet been switched** to the new credentials. The intended provider-managed principals are `genomeguard_app_runtime` for application traffic and `genomeguard_owner` for migrations. Migration 007 transfers schema and application-object ownership to the migration principal, verifies the application role is not privileged or a member of the owner role, grants only required DML/sequence access, and revokes schema CREATE and TRUNCATE. Migration 009 removes audit-log mutation privileges. The application role must pass `PostgresStore.assert_least_privilege_runtime` before deployment is accepted.

## Migrating existing SQLite records

Use only for an offline migration to a dedicated empty PostgreSQL database. Stop the app, make a consistent copy of SQLite, preserve the exact existing `GG_MASTER_KEY`, and verify the audit chain before cutover.

```bash
PYTHONPATH=backend python scripts/migrate_sqlite_to_postgres.py \
  --sqlite /path/to/stopped-service-snapshot.sqlite3
```

The script refuses an invalid source audit chain or a non-empty target. This is a one-time copy, not ongoing replication or zero-downtime migration.

## Backups, PITR and recovery

Recommended production baseline, subject to institutional retention policy:
- Daily encrypted logical backup to separately controlled storage.
- 35-day daily and 12-month monthly recovery points, unless the approved retention schedule requires otherwise.
- Provider PITR with a documented retention window and RPO/RTO targets, verified by recurring restore drills.
- Backup encryption keys and deletion permissions held separately from application credentials.
- Recovery drills on isolated databases with authorized synthetic/test fixtures only.

A provider restore drill was completed on the synthetic staging project: a manual snapshot was restored into a separate Neon branch; donor, variant, genotype, audit-row counts and hash-link continuity were checked. The restore branch is retained as evidence. This is not a production recovery drill.

The staging Neon project is on Free v3: history retention is 6 hours and no scheduled snapshot policy is configured. Neon documents that Free projects default to 6-hour history and scheduled snapshots require an eligible paid plan. Do not claim a 30-day PITR window or automated snapshots for this project. Production needs an approved plan and configured recovery policy.

The CI backup/restore test uses a disposable PostgreSQL database and encrypted temporary dump; it does not prove provider-level backups, offsite retention, key custody, PITR or production RPO/RTO.

## Manual encrypted logical backup verification

Set `GG_DATABASE_URL`, `GG_RESTORE_TEST_URL`, `GG_BACKUP_AGE_RECIPIENT`, and `GG_BACKUP_AGE_IDENTITY_FILE` in a trusted operator shell, then run:

```bash
bash scripts/postgres_backup_restore_check.sh
```

The script refuses a non-empty restore target, verifies server/database identity, checks the `genomeguard_runtime` schema and verifies the restored audit chain.

## Verifying the backend before you trust it

The PostgreSQL path has its own test suite -- schema migrations, append-only audit storage, tenant
row-level security, backup and restore -- and it **skips** unless `GG_TEST_DATABASE_URL` points at
a real PostgreSQL. For a disposable local cluster and a full run:

```bash
eval "$(scripts/pg_test_db.sh)"
make test-postgres
```

`make test-postgres` fails rather than skipping when no database is configured. That is deliberate.
These tests cover the production persistence layer and skipped so quietly that nothing in the
repository explained how to run them, with two consequences that only surfaced when they were
finally run end to end:

- Two tests asserted a hardcoded list of applied migrations, `[1 ... 12]`. Migrations 013 and 014
  were added some commits later and nothing went red, because the assertions were never evaluated.
  They now derive the expected set from the migration directory using the same glob
  `postgres_store` uses, so the question asked is "every migration on disk has been applied"
  rather than "exactly these twelve", and it cannot go stale again.
- The tenant-RLS test created a database role and dropped it in a `finally` block **without
  committing**, so the drop was rolled back and the role survived. The test therefore passed once
  against a virgin database and failed on every subsequent run with `role already exists`. Its
  sibling cohort-RLS test had always committed; this one had not. It now commits, and clears any
  role left behind by a killed run before creating its own.

Neither was a defect in the product. Both were defects in the evidence, which is worse in the sense
that matters: a test that cannot fail is not protecting anything, and a suite that only passes
against a fresh database will not survive contact with CI.

**Why CI did not catch the first one.** It would have. `ci.yml` runs this suite against a
`postgres:16` service, and the stale migration list would have failed there the moment 013 landed.
But that workflow triggered only on `main` and two named feature branches, so fourteen commits of
work on a `claude/**` branch were checked by the Beacon, FHIR, deployment-config and security
workflows -- all of which do run on any branch -- and not by the only workflow covering the
production persistence layer. The defect would have surfaced on reaching `main`, which is the
worst place to find it. `claude/**` is now in that workflow's push branches.

The second one CI could not have caught at all: its service container is a fresh database every
run, so a role that leaks between runs is invisible there by construction. Only running the suite
twice against the same database exposes it, which is what `scripts/pg_test_db.sh` makes easy.

## The two-principal migration bug

Rehearsing the deployment above -- two roles, migrations as owner, application as runtime -- found
a third and more serious defect, in the product rather than in the evidence.

`PostgresStore(runtime_url, migration_database_url=owner_url, run_migrations=True)` **constructed
successfully, created no schema, applied no migrations, and raised nothing.** A deployment
following this page would have run its migration step, been told it succeeded, and had an empty
database.

The cause is a transaction boundary. The constructor checks that the two URLs authenticate as
different roles, and does so with a plain `execute` on the owner connection. On a non-autocommit
psycopg connection that opens an implicit transaction, so every `transaction()` block afterwards --
the one creating the schema, and each one applying a migration -- is a SAVEPOINT inside it rather
than a transaction of its own. Releasing a savepoint commits nothing. The constructor's `finally`
then closes the owner connection, and closing rolls back, discarding the schema and all fourteen
migrations.

Why it survived: every test constructed `PostgresStore(url)` with a single URL, where the
migration connection *is* the runtime connection and the constructor's closing
`self.connection.commit()` commits the schema. The configuration the tests exercised worked; the
configuration this page documents did not, and nothing compared them. CI ran the suite faithfully
against a real PostgreSQL and could not have found it either.

The fix commits the owner connection before the `finally` closes it.
`test_two_principal_migration_actually_persists` now covers the two-principal path and reads the
result back on a fresh connection, where anything left in an uncommitted transaction is invisible.
It was confirmed to fail with the fix reverted and pass with it restored.

The blunt lesson: the deployment configuration had never been run, only its components. Tests
passing against the convenient configuration said nothing about the documented one.

## What the rehearsal established

Running the documented deployment end to end -- `genomeguard_owner` applying migrations,
`genomeguard_runtime` serving requests, neither superuser nor `BYPASSRLS` -- confirmed the
following, each by observation rather than by reading the code:

- **The app boots and serves on PostgreSQL.** `/health`, `/health/live`, `/anomalies`, `/requests`
  and `/audit` all answer 200 as the least-privilege runtime role.
- **`scripts/demo.py` passes against it**, including the cumulative-disclosure decisions, the
  copilot tool calls and the audit chain, which verified over 73 entries.
- **Two startup guards fail closed, as intended.** Pointed at an unmigrated database the app
  refuses to start (`PostgreSQL schema is not migrated`) rather than creating tables; pointed at a
  superuser it refuses to run at all (`runtime principal is over-privileged`).
- **The audit log is immutable at the database level.** The runtime role holds exactly `INSERT`
  and `SELECT` on `audit_log` -- no `UPDATE`, no `DELETE`.

That last one has a consequence worth stating plainly: **the tamper demonstration cannot work
against a correctly privileged PostgreSQL.** With `GG_ALLOW_TAMPER_DEMO=true` the endpoint is
refused by PostgreSQL with `permission denied for table audit_log`, because the runtime principal
has no privilege to rewrite history. The demo's tamper step is a development-store affordance, and
its failure here is the append-only guarantee being enforced by the database rather than merely
asserted by the application. Do not "fix" it by granting `UPDATE`.
