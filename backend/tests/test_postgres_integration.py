"""Real PostgreSQL integration tests. CI provides an isolated disposable PostgreSQL service."""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest
from psycopg import sql as pg_sql

from app.core.audit_chain import AuditChain
from app.postgres_store import (
    PostgresStore,
    _ensure_migration_schema_access,
    _ensure_runtime_schema_exists,
)
from app.store import AuditStore


@pytest.fixture
def pg_store():
    url = os.environ.get("GG_TEST_DATABASE_URL")
    if not url:
        pytest.skip("GG_TEST_DATABASE_URL is not configured")
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(
            "DO $role$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles "
            "WHERE rolname='genomeguard_owner') THEN "
            "CREATE ROLE genomeguard_owner NOLOGIN NOSUPERUSER NOBYPASSRLS "
            "NOCREATEDB NOCREATEROLE; END IF; END $role$"
        )
        admin.execute(
            "DO $role$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles "
            "WHERE rolname='genomeguard_app_runtime') THEN "
            "CREATE ROLE genomeguard_app_runtime NOLOGIN NOSUPERUSER NOBYPASSRLS "
            "NOCREATEDB NOCREATEROLE; END IF; END $role$"
        )
        admin.execute(
            "DO $role$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles "
            "WHERE rolname='genomeguard_runtime') THEN "
            "CREATE ROLE genomeguard_runtime NOLOGIN NOSUPERUSER NOBYPASSRLS "
            "NOCREATEDB NOCREATEROLE; END IF; END $role$"
        )
        admin.execute("CREATE SCHEMA IF NOT EXISTS genomeguard_runtime")
        admin.execute("GRANT USAGE ON SCHEMA genomeguard_runtime TO genomeguard_runtime")
        admin.execute(
            "ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA genomeguard_runtime "
            "GRANT ALL ON TABLES TO genomeguard_runtime"
        )
        admin.execute(
            "ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA genomeguard_runtime "
            "GRANT ALL ON SEQUENCES TO genomeguard_runtime"
        )
    store = PostgresStore(url)
    # This fixture must only ever point to a disposable test database.
    with store.lock, store.connection.transaction():
        store.connection.execute(
            "TRUNCATE audit_log, donor_access, consent_events, identity_bindings, "
            "epsilon_ledger, decisions, requests, requesters, alerts, genotypes, donors, "
            "variants, relationships, cohort_metadata "
            "RESTART IDENTITY CASCADE"
        )
    try:
        yield store
    finally:
        store.close()



def test_postgres_runtime_startup_skips_schema_migrations(pg_store, monkeypatch):
    url = os.environ["GG_TEST_DATABASE_URL"]

    def fail_if_called(self):
        raise AssertionError("web runtime must not apply schema migrations")

    monkeypatch.setattr(PostgresStore, "_migrate", fail_if_called)
    runtime_store = PostgresStore(url, run_migrations=False)
    try:
        runtime_store.connection.execute("SET ROLE genomeguard_runtime")
        runtime_store.connection.commit()
        assert runtime_store.one(
            "SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1"
        ) is not None
        runtime_store.assert_least_privilege_runtime()
    finally:
        runtime_store.close()



def test_postgres_store_uses_schema_separate_from_normalized_supabase_tables(pg_store):
    assert pg_store.one("SELECT current_schema() AS schema")["schema"] == "genomeguard_runtime"


def test_postgres_runtime_schema_is_reestablished_after_session_reset(pg_store):
    # Simulate a transaction-pooler reset: the connection returns to the provider's
    # default pg_catalog,public search path between transactions.
    pg_store.connection.execute("RESET search_path")
    pg_store.connection.commit()
    assert pg_store.one("SELECT current_schema() AS schema")["schema"] == "genomeguard_runtime"

    pg_store.connection.execute("RESET search_path")
    pg_store.connection.commit()
    requester_id = pg_store.add_requester(
        "Pooler Researcher", "researcher", "standard", "test-institution", "pooler-test-key"
    )
    assert pg_store.requester(requester_id)["name"] == "Pooler Researcher"

    pg_store.connection.execute("RESET search_path")
    pg_store.connection.commit()
    audit = AuditChain(AuditStore(pg_store))
    audit.append("integration-test", "pooler.audit", {"synthetic": True})
    assert audit.verify()["ok"] is True


def test_postgres_persists_request_decision_budget_and_audit(pg_store):
    requester_id = pg_store.add_requester(
        "Integration Researcher", "researcher", "standard", "test-institution", "hash-test-key"
    )
    request_id = pg_store.add_request(
        requester_id, "2026-10-25T00:00:00+00:00",
        {"purpose": "research", "disease": None, "is_commercial": False,
         "data_level": "frequency", "cohort_filter": {}, "variant_filter": {}},
    )
    pg_store.save_decision(request_id, {
        "outcome": "release", "reasons": ["test-policy"], "risk": {"level": "low"},
        "transform": {"method": "aggregate"}, "explanation": "integration-test decision",
        "needs_human": False, "private": {"internal": True},
        "release": {"count": 3},
    })
    pg_store.set_eps_spent(requester_id, "test-dataset", 0.25)

    audit = AuditChain(AuditStore(pg_store))
    audit.append("integration-test", "request.created", {"request_id": request_id})
    audit.append("integration-test", "decision.recorded", {"request_id": request_id})

    pg_store.set_request_status(request_id, "released")
    decision = pg_store.decision(request_id)
    assert decision is not None
    assert decision["requester_id"] == requester_id
    assert decision["outcome"] == "release"
    assert decision["release"] == {"count": 3}
    assert pg_store.eps_spent(requester_id, "test-dataset") == pytest.approx(0.25)
    assert audit.verify()["ok"] is True
    assert audit.verify()["length"] == 2


def test_postgres_concurrent_audit_appends_have_unique_contiguous_sequence(pg_store):
    audit = AuditChain(AuditStore(pg_store))
    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(lambda i: audit.append("worker", "concurrent.test", {"i": i}), range(100)))
    result = audit.verify()
    assert result["ok"] is True
    assert result["length"] == 100
    assert [entry["idx"] for entry in audit.entries()] == list(range(1, 101))



def test_postgres_synthetic_cohort_seed_round_trips_with_tenant_columns(pg_store):
    from app.data.synth import generate

    master = b"g" * 32
    cohort = generate(
        n_donors=12, n_variants=24, n_populations=2, n_families=3,
        seed=17, n_planted=2, rare_maf=0.01,
    )
    # Simulate the default search_path returned by a transaction pooler.
    pg_store.connection.execute("RESET search_path")
    pg_store.connection.commit()
    pg_store.save_cohort(
        cohort, master, "integration-synthetic",
        metadata={"source": "integration test synthetic generator",
                  "genotypes_real": False, "consent_simulated": True},
    )
    loaded = pg_store.load_dataset(master, "integration-synthetic")
    assert loaded.genotypes.shape == (12, 24)
    assert len(loaded.donors) == 12
    assert loaded.n_variants == 24
    assert pg_store.one(
        "SELECT organization_id FROM donors ORDER BY id LIMIT 1"
    )["organization_id"] is None
    assert pg_store.one(
        "SELECT organization_id FROM genotypes LIMIT 1"
    )["organization_id"] is None
    assert pg_store.one(
        "SELECT dataset_id FROM cohort_metadata WHERE id=1"
    )["dataset_id"] == "integration-synthetic"



def test_postgres_store_survives_connection_reopen(pg_store):
    url = os.environ["GG_TEST_DATABASE_URL"]
    requester_id = pg_store.add_requester(
        "Persistence Researcher", "researcher", "standard", "test-institution", "persist-test-key"
    )
    pg_store.close()
    reopened = PostgresStore(url)
    try:
        assert reopened.requester(requester_id)["name"] == "Persistence Researcher"
    finally:
        reopened.close()


def test_postgres_unit_of_work_rolls_back_all_store_writes(pg_store):
    with pytest.raises(RuntimeError, match="injected failure"):
        with pg_store.transaction():
            pg_store.add_requester(
                "Rollback Researcher", "researcher", "standard", "test-institution", "rollback-test-key"
            )
            raise RuntimeError("injected failure")
    assert pg_store.one("SELECT id FROM requesters WHERE name=?", ("Rollback Researcher",)) is None


def test_postgres_mutation_lock_prevents_concurrent_budget_lost_updates(pg_store):
    url = os.environ["GG_TEST_DATABASE_URL"]
    requester_id = pg_store.add_requester(
        "Budget Researcher", "researcher", "standard", "test-institution", "budget-test-key"
    )
    stores = [pg_store] + [PostgresStore(url) for _ in range(3)]
    try:
        def charge(i):
            store = stores[i % len(stores)]
            with store.transaction():
                spent = store.eps_spent(requester_id, "budget-dataset")
                store.set_eps_spent(requester_id, "budget-dataset", spent + 0.1)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(charge, range(20)))
        assert pg_store.eps_spent(requester_id, "budget-dataset") == pytest.approx(2.0)
    finally:
        for store in stores[1:]:
            store.close()


def _expected_migration_versions() -> list[int]:
    """Every migration on disk, discovered the way `postgres_store` discovers them.

    This was a hardcoded `[1, ..., 12]` in both callers. Because these tests only run when
    GG_TEST_DATABASE_URL points at a real PostgreSQL, and they skip otherwise, that list went stale
    the moment migrations 013 and 014 were added and nothing failed for several sessions. Deriving
    it from the same glob the loader uses turns "exactly these twelve" into the question actually
    worth asking -- every migration in the directory has been applied, whatever has been added
    since -- and it cannot rot again.
    """
    directory = Path(__file__).resolve().parents[1] / "migrations"
    return sorted(int(path.name[:3]) for path in directory.glob("[0-9][0-9][0-9]_*.sql"))


def test_postgres_bootstrap_installs_standalone_reference_schema(pg_store):
    versions = [row["version"] for row in pg_store.q(
        "SELECT version FROM schema_migrations ORDER BY version"
    )]
    assert versions == _expected_migration_versions()
    tables = {
        row["table_name"] for row in pg_store.q(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='genomeguard' AND table_type='BASE TABLE'"
        )
    }
    assert {
        "variant_dataset_manifest", "dataset_samples", "dataset_variants",
        "dataset_genotype_calls", "population_reference_manifest",
        "population_variant_frequency",
    } <= tables


def test_postgres_audit_log_is_append_only(pg_store):
    audit = AuditChain(AuditStore(pg_store))
    audit.append("integration-test", "audit.appended", {"synthetic": True})
    with pytest.raises(psycopg.Error, match="append-only"):
        with pg_store.transaction():
            pg_store.x("UPDATE audit_log SET action='rewritten' WHERE idx=1")
    with pytest.raises(psycopg.Error, match="append-only"):
        with pg_store.transaction():
            pg_store.x("DELETE FROM audit_log WHERE idx=1")




def test_postgres_provisioned_schema_does_not_require_database_create(pg_store):
    connection = pg_store.connection
    with pg_store.transaction():
        connection.execute("SET ROLE genomeguard_runtime")
        can_create_database = connection.execute(
            "SELECT has_database_privilege(current_user,current_database(),'CREATE') AS allowed"
        ).fetchone()["allowed"]
        assert can_create_database is False
        _ensure_runtime_schema_exists(connection)
        assert connection.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_namespace "
            "WHERE nspname='genomeguard_runtime') AS present"
        ).fetchone()["present"] is True
        connection.execute("RESET ROLE")



def test_postgres_migration_bootstrap_handles_runtime_owned_legacy_schema(pg_store):
    connection = pg_store.connection
    owner_exists = connection.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='genomeguard_owner') AS present"
    ).fetchone()["present"]
    owner_was_runtime_member = connection.execute(
        "SELECT pg_has_role('genomeguard_owner','genomeguard_runtime','SET') AS present"
    ).fetchone()["present"]
    original_schema_owner = connection.execute(
        "SELECT nspowner::regrole::text AS owner FROM pg_namespace "
        "WHERE nspname='genomeguard_runtime'"
    ).fetchone()["owner"]
    if not owner_exists:
        connection.execute(
            "CREATE ROLE genomeguard_owner NOLOGIN NOSUPERUSER NOBYPASSRLS "
            "NOCREATEDB NOCREATEROLE"
        )
    if not owner_was_runtime_member:
        connection.execute(
            "GRANT genomeguard_runtime TO genomeguard_owner WITH INHERIT FALSE, SET TRUE"
        )
    connection.execute("ALTER SCHEMA genomeguard_runtime OWNER TO genomeguard_runtime")
    connection.execute("REVOKE CREATE ON SCHEMA genomeguard_runtime FROM genomeguard_owner")
    connection.commit()
    try:
        connection.execute("SET ROLE genomeguard_owner")
        connection.commit()
        _ensure_migration_schema_access(connection)
        assert connection.execute(
            "SELECT has_schema_privilege('genomeguard_owner',"
            "'genomeguard_runtime','CREATE') AS can_create"
        ).fetchone()["can_create"] is True
    finally:
        connection.execute("RESET ROLE")
        connection.execute(
            pg_sql.SQL("ALTER SCHEMA genomeguard_runtime OWNER TO {}").format(
                pg_sql.Identifier(original_schema_owner)
            )
        )
        connection.execute("REVOKE CREATE ON SCHEMA genomeguard_runtime FROM genomeguard_owner")
        if not owner_was_runtime_member:
            connection.execute("REVOKE genomeguard_runtime FROM genomeguard_owner")
        if not owner_exists:
            connection.execute("DROP ROLE genomeguard_owner")
        connection.commit()



def test_postgres_runtime_role_cannot_mutate_audit_or_migration_ledgers(pg_store):
    with pg_store.transaction():
        pg_store.connection.execute("SET ROLE genomeguard_runtime")
        pg_store.assert_least_privilege_runtime()
        privileges = pg_store.q(
            "SELECT "
            "has_table_privilege(current_user,'genomeguard_runtime.audit_log','INSERT') AS audit_insert, "
            "has_table_privilege(current_user,'genomeguard_runtime.audit_log','UPDATE') AS audit_update, "
            "has_table_privilege(current_user,'genomeguard_runtime.audit_log','DELETE') AS audit_delete, "
            "has_table_privilege(current_user,'genomeguard_runtime.audit_log','TRUNCATE') AS audit_truncate, "
            "has_table_privilege(current_user,'genomeguard_runtime.schema_migrations','SELECT') AS migrations_select, "
            "has_table_privilege(current_user,'genomeguard_runtime.schema_migrations','INSERT') AS migrations_insert, "
            "has_table_privilege(current_user,'genomeguard_runtime.consent_events','SELECT') AS consent_select, "
            "has_table_privilege(current_user,'genomeguard_runtime.consent_events','INSERT') AS consent_insert, "
            "has_table_privilege(current_user,'genomeguard_runtime.consent_events','UPDATE') AS consent_update, "
            "has_table_privilege(current_user,'genomeguard_runtime.consent_events','DELETE') AS consent_delete, "
            "has_table_privilege(current_user,'genomeguard_runtime.consent_events','TRUNCATE') AS consent_truncate, "
            "has_table_privilege(current_user,'genomeguard_runtime.donors','SELECT') AS donors_select, "
            "has_table_privilege(current_user,'genomeguard_runtime.donors','INSERT') AS donors_insert, "
            "has_table_privilege(current_user,'genomeguard_runtime.donors','UPDATE') AS donors_update, "
            "has_table_privilege(current_user,'genomeguard_runtime.donors','DELETE') AS donors_delete, "
            "has_table_privilege(current_user,'genomeguard_runtime.variants','INSERT') AS variants_insert, "
            "has_table_privilege(current_user,'genomeguard_runtime.variants','UPDATE') AS variants_update, "
            "has_table_privilege(current_user,'genomeguard_runtime.variants','DELETE') AS variants_delete, "
            "has_table_privilege(current_user,'genomeguard_runtime.genotypes','INSERT') AS genotypes_insert, "
            "has_table_privilege(current_user,'genomeguard_runtime.genotypes','UPDATE') AS genotypes_update, "
            "has_table_privilege(current_user,'genomeguard_runtime.genotypes','DELETE') AS genotypes_delete, "
            "has_table_privilege(current_user,'genomeguard_runtime.relationships','INSERT') AS relationships_insert, "
            "has_table_privilege(current_user,'genomeguard_runtime.relationships','UPDATE') AS relationships_update, "
            "has_table_privilege(current_user,'genomeguard_runtime.relationships','DELETE') AS relationships_delete, "
            "has_table_privilege(current_user,'genomeguard_runtime.cohort_metadata','INSERT') AS metadata_insert, "
            "has_table_privilege(current_user,'genomeguard_runtime.cohort_metadata','UPDATE') AS metadata_update, "
            "has_table_privilege(current_user,'genomeguard_runtime.cohort_metadata','DELETE') AS metadata_delete, "
            "has_table_privilege(current_user,'genomeguard_runtime.donor_access','INSERT') AS donor_access_insert, "
            "has_table_privilege(current_user,'genomeguard_runtime.donor_access','UPDATE') AS donor_access_update, "
            "has_table_privilege(current_user,'genomeguard_runtime.donor_access','DELETE') AS donor_access_delete, "
            "has_table_privilege(current_user,'genomeguard_runtime.alerts','INSERT') AS alerts_insert, "
            "has_table_privilege(current_user,'genomeguard_runtime.alerts','UPDATE') AS alerts_update, "
            "has_table_privilege(current_user,'genomeguard_runtime.alerts','DELETE') AS alerts_delete"
        )[0]
        assert privileges == {
            "audit_insert": True, "audit_update": False, "audit_delete": False,
            "audit_truncate": False, "migrations_select": True, "migrations_insert": False,
            "consent_select": True, "consent_insert": True, "consent_update": False,
            "consent_delete": False, "consent_truncate": False,
            "donors_select": True, "donors_insert": False, "donors_update": True, "donors_delete": False,
            "variants_insert": False, "variants_update": False, "variants_delete": False,
            "genotypes_insert": False, "genotypes_update": False, "genotypes_delete": False,
            "relationships_insert": False, "relationships_update": False, "relationships_delete": False,
            "metadata_insert": False, "metadata_update": False, "metadata_delete": False,
            "donor_access_insert": True, "donor_access_update": False, "donor_access_delete": False,
            "alerts_insert": True, "alerts_update": False, "alerts_delete": False,
        }
        pg_store.connection.execute("RESET ROLE")




def test_postgres_unscoped_demo_requester_requires_explicit_demo_context(pg_store):
    connection = pg_store.connection
    with pg_store.transaction():
        connection.execute("SET ROLE genomeguard_runtime")
        pg_store.set_allow_unscoped_demo()
        requester_id = pg_store.add_requester(
            "Synthetic Demo Researcher", "researcher", "standard",
            "GenomeGuard demo", "demo-bootstrap-key", organization_id=None,
        )
        assert pg_store.requester(requester_id)["name"] == "Synthetic Demo Researcher"
        connection.execute("RESET ROLE")
    with pg_store.transaction():
        connection.execute("SET ROLE genomeguard_runtime")
        assert pg_store.requesters() == []
        pg_store.set_allow_unscoped_demo()
        assert any(r["name"] == "Synthetic Demo Researcher" for r in pg_store.requesters())
        connection.execute("RESET ROLE")
    pg_store.x("DELETE FROM requesters WHERE name=?", ("Synthetic Demo Researcher",))
    connection.commit()



def test_postgres_donor_consent_updates_require_admin_scope(pg_store):
    connection = pg_store.connection
    donor_id = 999999
    connection.execute(
        "INSERT INTO donors(id,cohort_id,population,consent_json) VALUES (%s,%s,%s,%s)",
        (donor_id, "rls-test", "TST", "{}"),
    )
    connection.commit()
    try:
        with pg_store.transaction():
            connection.execute("SET ROLE genomeguard_runtime")
            blocked = connection.execute(
                "UPDATE donors SET withdrawn_at='2026-11-10T00:00:00Z' WHERE id=%s",
                (donor_id,),
            )
            assert blocked.rowcount == 0
            connection.execute("SELECT set_config('gg.admin_access','on',true)")
            allowed = connection.execute(
                "UPDATE donors SET withdrawn_at='2026-11-10T00:00:00Z' WHERE id=%s",
                (donor_id,),
            )
            assert allowed.rowcount == 1
            connection.execute("RESET ROLE")
    finally:
        connection.execute("DELETE FROM donors WHERE id=%s", (donor_id,))
        connection.commit()




def test_postgres_cohort_rows_are_tenant_scoped_and_foreign_keys_prevent_cross_tenant_links(pg_store):
    connection = pg_store.connection
    connection.execute("CREATE ROLE gg_cohort_rls_test_role NOLOGIN")
    connection.execute(
        "GRANT USAGE ON SCHEMA genomeguard_runtime TO gg_cohort_rls_test_role"
    )
    connection.execute(
        "GRANT SELECT ON donors, genotypes, variants, relationships, cohort_metadata, donor_access TO gg_cohort_rls_test_role"
    )
    connection.execute(
        "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA genomeguard_runtime TO gg_cohort_rls_test_role"
    )
    connection.commit()

    try:
        with pg_store.transaction():
            pg_store.x(
                "INSERT INTO cohort_metadata(id,dataset_id,metadata_json) VALUES(1,?,?)",
                ("shared-synthetic", "{}"),
            )
            pg_store.x(
                "INSERT INTO donors(id,cohort_id,population,consent_json,organization_id) "
                "VALUES(?,?,?,?,?)",
                (990001, "tenant-a-cohort", "TST", "{}", "tenant-a"),
            )
            pg_store.x(
                "INSERT INTO donors(id,cohort_id,population,consent_json,organization_id) "
                "VALUES(?,?,?,?,?)",
                (990002, "tenant-b-cohort", "TST", "{}", "tenant-b"),
            )
            pg_store.x(
                "INSERT INTO donors(id,cohort_id,population,consent_json,organization_id) "
                "VALUES(?,?,?,?,?)",
                (990003, "public-synthetic", "TST", "{}", None),
            )
            pg_store.x(
                "INSERT INTO genotypes(donor_id,genotype_blob,organization_id) VALUES(?,?,?)",
                (990001, b"tenant-a-genotype", "tenant-a"),
            )
            pg_store.x(
                "INSERT INTO genotypes(donor_id,genotype_blob,organization_id) VALUES(?,?,?)",
                (990002, b"tenant-b-genotype", "tenant-b"),
            )
            pg_store.x(
                "INSERT INTO genotypes(donor_id,genotype_blob,organization_id) VALUES(?,?,?)",
                (990003, b"public-genotype", None),
            )
            pg_store.x(
                "INSERT INTO variants(id,chrom,pos,ref,alt,organization_id) VALUES(?,?,?,?,?,?)",
                (880001, "1", 100, "A", "T", "tenant-a"),
            )
            pg_store.x(
                "INSERT INTO variants(id,chrom,pos,ref,alt,organization_id) VALUES(?,?,?,?,?,?)",
                (880002, "1", 200, "C", "G", "tenant-b"),
            )
            pg_store.x(
                "INSERT INTO variants(id,chrom,pos,ref,alt,organization_id) VALUES(?,?,?,?,?,?)",
                (880003, "1", 300, "G", "A", None),
            )
            pg_store.x(
                "INSERT INTO relationships(donor_a,donor_b,relation,organization_id) "
                "VALUES(?,?,?,?)",
                (990001, 990001, "self", "tenant-a"),
            )
            pg_store.x(
                "INSERT INTO relationships(donor_a,donor_b,relation,organization_id) "
                "VALUES(?,?,?,?)",
                (990002, 990002, "self", "tenant-b"),
            )
            pg_store.x(
                "INSERT INTO donor_access(donor_id,purpose,organization_id) VALUES(?,?,?)",
                (990001, "tenant-a-access", "tenant-a"),
            )
            pg_store.x(
                "INSERT INTO donor_access(donor_id,purpose,organization_id) VALUES(?,?,?)",
                (990002, "tenant-b-access", "tenant-b"),
            )

        connection.execute("SET ROLE gg_cohort_rls_test_role")
        connection.commit()
        with pg_store.transaction():
            pg_store.set_tenant("tenant-a")
            assert {r["id"] for r in pg_store.q("SELECT id FROM donors")} == {990001, 990003}
            assert {r["donor_id"] for r in pg_store.q("SELECT donor_id FROM genotypes")} == {990001, 990003}
            assert {r["id"] for r in pg_store.q("SELECT id FROM variants")} == {880001, 880003}
            assert {r["donor_a"] for r in pg_store.q("SELECT donor_a FROM relationships")} == {990001}
            assert {r["id"] for r in pg_store.q("SELECT id FROM cohort_metadata")} == {1}
            assert {r["purpose"] for r in pg_store.q("SELECT purpose FROM donor_access")} == {"tenant-a-access"}

        with pg_store.transaction():
            pg_store.set_tenant("tenant-b")
            assert {r["id"] for r in pg_store.q("SELECT id FROM donors")} == {990002, 990003}
            assert {r["donor_id"] for r in pg_store.q("SELECT donor_id FROM genotypes")} == {990002, 990003}
            assert {r["id"] for r in pg_store.q("SELECT id FROM variants")} == {880002, 880003}
            assert {r["donor_a"] for r in pg_store.q("SELECT donor_a FROM relationships")} == {990002}
            assert {r["id"] for r in pg_store.q("SELECT id FROM cohort_metadata")} == {1}
            assert {r["purpose"] for r in pg_store.q("SELECT purpose FROM donor_access")} == {"tenant-b-access"}

        with pg_store.transaction():
            assert {r["id"] for r in pg_store.q("SELECT id FROM donors")} == {990003}
            assert {r["donor_id"] for r in pg_store.q("SELECT donor_id FROM genotypes")} == {990003}
            assert {r["id"] for r in pg_store.q("SELECT id FROM variants")} == {880003}
            assert pg_store.q("SELECT id FROM relationships") == []
            assert {r["id"] for r in pg_store.q("SELECT id FROM cohort_metadata")} == {1}
            assert pg_store.q("SELECT purpose FROM donor_access") == []

        connection.execute("RESET ROLE")
        connection.commit()
        with pytest.raises(psycopg.Error):
            with pg_store.transaction():
                pg_store.x(
                    "INSERT INTO relationships(donor_a,donor_b,relation,organization_id) "
                    "VALUES(?,?,?,?)",
                    (990001, 990002, "cross-tenant", "tenant-a"),
                )

        # The application role's default organization column binds donor-access events
        # to the active tenant, and the composite FK rejects another tenant's donor.
        with pg_store.transaction():
            connection.execute("SET ROLE genomeguard_runtime")
            pg_store.set_tenant("tenant-a")
            row = pg_store.connection.execute(
                "INSERT INTO donor_access(donor_id,purpose) VALUES(990001,'runtime-access') "
                "RETURNING organization_id"
            ).fetchone()
            assert row["organization_id"] == "tenant-a"
            public_row = pg_store.connection.execute(
                "INSERT INTO donor_access(donor_id,purpose) VALUES(990003,'public-donor-access') "
                "RETURNING organization_id"
            ).fetchone()
            assert public_row["organization_id"] == "tenant-a"
        with pytest.raises(psycopg.Error):
            with pg_store.transaction():
                connection.execute("SET ROLE genomeguard_runtime")
                pg_store.set_tenant("tenant-a")
                connection.execute(
                    "INSERT INTO donor_access(donor_id,purpose) VALUES(990002,'cross-tenant')"
                )
    finally:
        connection.execute("RESET ROLE")
        connection.commit()
        pg_store.x("DELETE FROM donor_access WHERE donor_id BETWEEN 990001 AND 990003")
        pg_store.x("DELETE FROM relationships WHERE donor_a BETWEEN 990001 AND 990003")
        pg_store.x("DELETE FROM genotypes WHERE donor_id BETWEEN 990001 AND 990003")
        pg_store.x("DELETE FROM variants WHERE id BETWEEN 880001 AND 880003")
        pg_store.x("DELETE FROM cohort_metadata WHERE id=1")
        pg_store.x("DELETE FROM donors WHERE id BETWEEN 990001 AND 990003")
        connection.execute("DROP OWNED BY gg_cohort_rls_test_role")
        connection.execute("DROP ROLE IF EXISTS gg_cohort_rls_test_role")
        connection.commit()



def test_postgres_empty_population_reference_lookup_is_truthful(pg_store):
    result = pg_store.lookup_population_frequencies("1", 12345, "A", "T", "GRCh38")
    assert result == {"status": "empty", "matches": [], "truncated": False}


def test_postgres_empty_public_chromosome_coverage_is_available(pg_store):
    assert pg_store.verified_public_chromosome_coverage("GRCh38") == []
    assert pg_store.verified_public_datasets() == []


def test_postgres_native_migrations_are_idempotent(pg_store):
    url = os.environ["GG_TEST_DATABASE_URL"]
    reopened = PostgresStore(url)
    try:
        versions = [row["version"] for row in reopened.q(
            "SELECT version FROM schema_migrations ORDER BY version"
        )]
        # Reopening must not reapply or duplicate anything: same set, still one row each.
        assert versions == _expected_migration_versions()
        assert len(versions) == len(set(versions))
    finally:
        reopened.close()



def test_postgres_rls_isolates_tenants_and_requires_explicit_admin_context(pg_store):
    # A run killed between CREATE and the cleanup would otherwise wedge this test permanently
    # against that database, which is too sharp an edge for a role name only this test uses.
    # The role holds grants, so DROP ROLE needs DROP OWNED BY first -- and that errors when the
    # role is absent, hence the existence check rather than a plain IF EXISTS.
    pg_store.connection.execute(
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='gg_tenant_isolation_test_role') THEN "
        "EXECUTE 'DROP OWNED BY gg_tenant_isolation_test_role'; "
        "EXECUTE 'DROP ROLE gg_tenant_isolation_test_role'; "
        "END IF; END $$;")
    pg_store.connection.commit()
    pg_store.connection.execute("CREATE ROLE gg_tenant_isolation_test_role NOLOGIN")
    try:
        pg_store.connection.execute(
            "GRANT USAGE ON SCHEMA genomeguard_runtime TO gg_tenant_isolation_test_role"
        )
        pg_store.connection.execute(
            "GRANT SELECT, INSERT, UPDATE, DELETE ON requests, decisions, epsilon_ledger, alerts TO gg_tenant_isolation_test_role"
        )
        pg_store.connection.execute(
            "GRANT SELECT ON requesters, identity_bindings, consent_events TO gg_tenant_isolation_test_role"
        )
        pg_store.connection.execute(
            "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA genomeguard_runtime TO gg_tenant_isolation_test_role"
        )

        pg_store.x(
            "INSERT INTO donors(id,cohort_id,population,consent_json,family_id,withdrawn_at) "
            "VALUES(?,?,?,?,?,?)",
            (998, "test", "TEST", "{}", 998, None),
        )
        with pg_store.transaction():
            pg_store.set_admin_access()
            pg_store.record_consent_event(
                "00000000-0000-4000-8000-000000000002", 998, "test-dataset", "withdrawn",
                b"encrypted-consent-payload", "https://consent.example.edu", "b" * 64,
                "2026-11-10T00:00:00Z",
            )
        ids = {}
        with pg_store.transaction():
            pg_store.set_admin_access()
            for org in ("tenant-a", "tenant-b"):
                rid = pg_store.add_requester(
                    f"Researcher {org}", "researcher", "registered", org, f"hash-{org}",
                )
                pg_store.add_identity_binding(
                    rid, "https://id.example.edu", f"subject-{org}", org,
                )
                req_id = pg_store.add_request(
                    rid, "2026-11-10T00:00:00Z",
                    {"purpose": "research", "disease": None, "is_commercial": False,
                     "data_level": "frequency", "cohort_filter": {}, "variant_filter": {}},
                )
                pg_store.save_decision(req_id, {
                    "outcome": "deny", "reasons": ["test"], "risk": {}, "transform": {},
                    "explanation": "test", "needs_human": False, "private": {}, "release": None,
                })
                ids[org] = req_id

        pg_store.connection.execute("SET ROLE gg_tenant_isolation_test_role")
        pg_store.connection.commit()
        with pg_store.transaction():
            pg_store.set_tenant("tenant-a")
            visible = {row["id"] for row in pg_store.q("SELECT id FROM requests")}
            assert visible == {ids["tenant-a"]}
            decisions = {row["request_id"] for row in pg_store.q("SELECT request_id FROM decisions")}
            assert decisions == {ids["tenant-a"]}
            assert {row["organization_id"] for row in pg_store.q(
                "SELECT organization_id FROM requesters"
            )} == {"tenant-a"}
            assert {row["subject"] for row in pg_store.q(
                "SELECT subject FROM identity_bindings"
            )} == {"subject-tenant-a"}

        with pg_store.transaction():
            # No organization context is default-deny for tenant-owned rows.
            assert pg_store.q("SELECT id FROM requests") == []
            assert pg_store.q("SELECT id FROM requesters") == []
            assert pg_store.q("SELECT subject FROM identity_bindings") == []
            assert pg_store.q("SELECT event_id FROM consent_events") == []
            assert pg_store.q(
                "SELECT has_table_privilege(current_user,'requests','TRUNCATE') AS can_truncate"
            )[0]["can_truncate"] is False

        with pg_store.transaction():
            pg_store.set_admin_access()
            assert {row["id"] for row in pg_store.q("SELECT id FROM requests")} == set(ids.values())
            assert {row["organization_id"] for row in pg_store.q(
                "SELECT organization_id FROM requesters"
            )} == {"tenant-a", "tenant-b"}
            assert {row["subject"] for row in pg_store.q(
                "SELECT subject FROM identity_bindings"
            )} == {"subject-tenant-a", "subject-tenant-b"}
            assert pg_store.q("SELECT event_id FROM consent_events") == [
                {"event_id": "00000000-0000-4000-8000-000000000002"},
            ]

        with pytest.raises(psycopg.Error):
            with pg_store.transaction():
                pg_store.set_tenant("tenant-a")
                pg_store.x(
                    "INSERT INTO requests(requester_id,organization_id,ts,purpose,disease,"
                    "is_commercial,data_level,cohort_filter_json,variant_filter_json,status) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (1, "tenant-b", "2026-11-10T00:00:00Z", "research", None, 0,
                     "frequency", "{}", "{}", "pending"),
                )
        pg_store.connection.execute("RESET ROLE")
        pg_store.connection.commit()
    finally:
        pg_store.connection.execute("RESET ROLE")
        pg_store.connection.execute("DROP OWNED BY gg_tenant_isolation_test_role")
        pg_store.connection.execute("DROP ROLE IF EXISTS gg_tenant_isolation_test_role")
        # Without this the drop is rolled back and the role survives, so the next run fails at
        # CREATE ROLE with "already exists". The sibling cohort-RLS test below has always
        # committed here; this one did not, and because these tests skip unless
        # GG_TEST_DATABASE_URL is set, nothing ever ran twice to notice.
        pg_store.connection.commit()



def test_postgres_consent_event_ledger_rejects_update_and_delete(pg_store):
    pg_store.x(
        "INSERT INTO donors(id,cohort_id,population,consent_json,family_id,withdrawn_at) "
        "VALUES(?,?,?,?,?,?)",
        (999, "test", "TEST", "{}", 999, None),
    )
    with pg_store.transaction():
        pg_store.set_admin_access()
        pg_store.record_consent_event(
            "00000000-0000-4000-8000-000000000001", 999, "test-dataset", "withdrawn",
            b"encrypted-consent-payload", "https://consent.example.edu", "a" * 64,
            "2026-11-10T00:00:00Z",
        )
    with pytest.raises(psycopg.Error, match="append-only"):
        with pg_store.transaction():
            pg_store.set_admin_access()
            pg_store.x(
                "UPDATE consent_events SET event_type='consent_updated' "
                "WHERE event_id=?",
                ("00000000-0000-4000-8000-000000000001",),
            )
    with pytest.raises(psycopg.Error, match="append-only"):
        with pg_store.transaction():
            pg_store.set_admin_access()
            pg_store.x(
                "DELETE FROM consent_events WHERE event_id=?",
                ("00000000-0000-4000-8000-000000000001",),
            )



def test_runtime_privilege_assertion_rejects_table_wide_truncate(pg_store):
    try:
        pg_store.connection.execute("SET ROLE genomeguard_runtime")
        pg_store.connection.commit()
        pg_store.assert_least_privilege_runtime()
        pg_store.connection.execute("RESET ROLE")
        pg_store.connection.commit()

        pg_store.connection.execute(
            "GRANT TRUNCATE ON TABLE genomeguard_runtime.requests TO genomeguard_runtime"
        )
        pg_store.connection.commit()
        pg_store.connection.execute("SET ROLE genomeguard_runtime")
        pg_store.connection.commit()
        with pytest.raises(RuntimeError, match="over-privileged"):
            pg_store.assert_least_privilege_runtime()
        pg_store.connection.execute("RESET ROLE")
        pg_store.connection.commit()
        pg_store.connection.execute(
            "REVOKE TRUNCATE ON TABLE genomeguard_runtime.requests FROM genomeguard_runtime"
        )
        pg_store.connection.execute(
            "GRANT UPDATE ON TABLE genomeguard_runtime.audit_log TO genomeguard_runtime"
        )
        pg_store.connection.commit()
        pg_store.connection.execute("SET ROLE genomeguard_runtime")
        pg_store.connection.commit()
        with pytest.raises(RuntimeError, match="over-privileged"):
            pg_store.assert_least_privilege_runtime()
        pg_store.connection.execute("RESET ROLE")
        pg_store.connection.commit()
    finally:
        pg_store.connection.execute("RESET ROLE")
        pg_store.connection.execute(
            "REVOKE TRUNCATE ON TABLE genomeguard_runtime.requests FROM genomeguard_runtime"
        )
        pg_store.connection.execute(
            "REVOKE UPDATE ON TABLE genomeguard_runtime.audit_log FROM genomeguard_runtime"
        )
        pg_store.connection.commit()



def test_postgres_rejects_distinct_urls_for_the_same_runtime_and_migration_role():
    url = os.environ.get("GG_TEST_DATABASE_URL")
    if not url:
        pytest.skip("GG_TEST_DATABASE_URL is not configured")
    with pytest.raises(ValueError, match="different PostgreSQL roles"):
        PostgresStore(
            url,
            migration_database_url=url + "?application_name=misleading-distinct-url",
        )

def test_postgres_tenant_scoped_researcher_to_steward_workflow(pg_store, monkeypatch):
    """Exercise the authenticated workflow against real PostgreSQL RLS.

    The JWT verifier is stubbed at the trust boundary; identity binding lookup,
    request submission, steward review, release gating, and tenant isolation all
    execute against the disposable PostgreSQL integration database and its
    restricted runtime role.
    """
    import base64

    from starlette.testclient import TestClient

    from app.api import create_app
    from app.config import Settings
    from app.identity import OIDCIdentity
    from app.service import bootstrap, hash_key

    settings = Settings(
        demo_mode=True,
        dataset_id="pg-oidc-steward-workflow",
        master_key=base64.b64encode(b"g" * 32).decode("ascii"),
        oidc_issuer="https://id.example.edu",
        oidc_audience="genomeguard-api",
        oidc_client_id="genomeguard-browser",
        oidc_redirect_uri="https://app.example.edu/auth/callback",
        oidc_jwks_url="https://id.example.edu/.well-known/jwks.json",
        oidc_allowed_organizations=("org-a", "org-b"),
        oidc_required=True,
        oidc_admin_required=True,
        tenant_isolation_required=True,
        admin_api_key="integration-test-admin-key-" + ("x" * 32),
    )
    svc = bootstrap(settings, store=pg_store)
    # Exercise the closed gate independently of the synthetic demo's permitted
    # aggregate-only workflow. Missing verified import must never release data.
    svc.release_enabled = False

    identities = {
        "researcher-a": "org-a",
        "steward-a": "org-a",
        "researcher-b": "org-b",
        "steward-b": "org-b",
    }
    with pg_store.transaction():
        pg_store.set_admin_access()
        for token, role, organization in (
            ("researcher-a", "researcher", "org-a"),
            ("steward-a", "steward", "org-a"),
            ("researcher-b", "researcher", "org-b"),
            ("steward-b", "steward", "org-b"),
        ):
            requester_id = pg_store.add_requester(
                f"{role.title()} {organization}", role, "controlled",
                f"Institution {organization}", hash_key("key-" + token),
                organization_id=organization,
            )
            pg_store.add_identity_binding(
                requester_id, settings.oidc_issuer, token, organization,
            )

    # Use the same restricted PostgreSQL principal as the hosted application.
    pg_store.connection.execute("SET ROLE genomeguard_runtime")
    pg_store.connection.commit()
    pg_store.assert_least_privilege_runtime()

    def verify_test_token(token, **_kwargs):
        organization = identities.get(token)
        if organization is None:
            from app.identity import OIDCAuthenticationError
            raise OIDCAuthenticationError("unknown integration-test subject")
        return OIDCIdentity(settings.oidc_issuer, token, organization, {})

    monkeypatch.setattr("app.api.get_settings", lambda: settings)
    monkeypatch.setattr("app.identity.verify_access_token", verify_test_token)
    client = TestClient(create_app(svc))

    researcher_a = {"Authorization": "Bearer researcher-a"}
    steward_a = {"Authorization": "Bearer steward-a"}
    researcher_b = {"Authorization": "Bearer researcher-b"}
    steward_b = {"Authorization": "Bearer steward-b"}

    held_response = client.post(
        "/requests",
        headers=researcher_a,
        json={
            "purpose": "disease_research", "disease": "diabetes", "is_commercial": False,
            "data_level": "record", "cohort_filter": {},
            "variant_filter": {"min_maf": 0.1, "limit": 20, "include_planted": 2},
        },
    )
    assert held_response.status_code == 201, held_response.text
    held = held_response.json()
    assert held["outcome"] == "escalate"
    assert held["status"] == "held"
    assert held["needs_human"] is True
    request_path = f"/requests/{held['id']}"

    # A different organization's researcher and steward cannot discover the
    # request, even when they know its numeric identifier.
    assert client.get(request_path, headers=researcher_b).status_code == 404
    assert client.get(request_path, headers=steward_b).status_code == 404
    assert client.get(request_path, headers=steward_a).status_code == 200

    approved = client.post(
        f"{request_path}/review",
        headers=steward_a,
        json={"approve": True, "reviewer": "Org A Steward"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved_pending_release"
    assert approved.json().get("release") in (None, {})

    # Approval is not release: the second, separately authorized action must
    # re-evaluate the synthetic fixture and fail closed without returning rows.
    assert client.post(
        f"{request_path}/release",
        headers=researcher_a,
        json={"reviewer": "Unauthorized Researcher"},
    ).status_code == 403
    release_attempt = client.post(
        f"{request_path}/release",
        headers=steward_a,
        json={"reviewer": "Org A Steward"},
    )
    assert release_attempt.status_code == 503, release_attempt.text
    unavailable = release_attempt.json()
    assert unavailable["error"] == "governed_release_unavailable"
    pending = client.get(request_path, headers=researcher_a).json()
    assert pending["status"] == "approved_pending_release"
    assert pending.get("release") in (None, {})

    # Organization-scoped stewards cannot read the global audit ledger.
    assert client.get("/audit", headers=steward_a).status_code == 403
    assert client.get("/audit/verify").json()["ok"] is True

    pg_store.connection.execute("RESET ROLE")
    pg_store.connection.commit()


def test_two_principal_migration_actually_persists():
    """The production configuration: a separate owner URL for DDL and a runtime URL for queries.

    Every other test here constructs `PostgresStore(url)` with ONE url, where the migration
    connection and the runtime connection are the same object and the constructor's closing
    `self.connection.commit()` commits the schema. That hid a bug in the two-principal path for as
    long as the path has existed: the role-distinctness check issues a plain `execute` on the owner
    connection, which opens an implicit transaction, so the `transaction()` blocks that follow are
    savepoints inside it rather than transactions of their own. Releasing them committed nothing,
    and the constructor's `finally` closed the connection, rolling back the schema and all
    migrations -- while raising nothing and reporting success.

    A deployment following the documented two-principal setup would therefore have run its
    migration step, been told it succeeded, and had an empty database. It failed closed afterwards
    (`PostgreSQL schema is not migrated`), so it broke loudly rather than corrupting anything, but
    the migration step itself lied.

    The role names are not arbitrary: migration 007 does `ALTER SCHEMA ... OWNER TO
    genomeguard_owner` and `postgres_store` requires the migration principal to authenticate as
    that role, so the test borrows the real roles, gives them LOGIN for the duration, and puts
    their attributes back afterwards.
    """
    url = os.environ.get("GG_TEST_DATABASE_URL")
    if not url:
        pytest.skip("GG_TEST_DATABASE_URL is not configured")

    parsed = psycopg.conninfo.conninfo_to_dict(url)
    host, port = parsed.get("host", "127.0.0.1"), parsed.get("port", "5432")
    secret = "gg-two-principal-test"  # throwaway, on a disposable local/CI cluster only
    database = "gg_two_principal_probe"
    owner_role, runtime_role = "genomeguard_owner", "genomeguard_runtime"

    def admin(sql: str) -> None:
        with psycopg.connect(url, autocommit=True) as connection:
            connection.execute(sql)

    try:
        for role in (owner_role, runtime_role):
            admin(f"DO $r$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{role}') "
                  f"THEN CREATE ROLE {role} NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE; "
                  f"END IF; END $r$")
            admin(f"ALTER ROLE {role} LOGIN PASSWORD '{secret}'")
        admin(f"DROP DATABASE IF EXISTS {database}")
        admin(f"CREATE DATABASE {database} OWNER {owner_role}")
    except psycopg.errors.InsufficientPrivilege:
        pytest.skip("GG_TEST_DATABASE_URL cannot create roles or databases")

    def dsn(role: str) -> str:
        return f"postgresql://{role}:{secret}@{host}:{port}/{database}"

    try:
        store = PostgresStore(dsn(runtime_role), migration_database_url=dsn(owner_role),
                              run_migrations=True)
        store.close()
        # Read it back on a FRESH connection: anything still sitting in an uncommitted
        # transaction, which is exactly the bug, is invisible from here.
        with psycopg.connect(dsn(owner_role), autocommit=True) as check:
            versions = [row[0] for row in check.execute(
                "SELECT version FROM genomeguard_runtime.schema_migrations ORDER BY version"
            ).fetchall()]
        assert versions == _expected_migration_versions()
    finally:
        admin(f"DROP DATABASE IF EXISTS {database}")
        # Leave the shared roles as they were found, so later tests see NOLOGIN roles.
        for role in (owner_role, runtime_role):
            admin(f"ALTER ROLE {role} NOLOGIN PASSWORD NULL")
