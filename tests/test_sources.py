"""PostgreSQL-backed API integration checks; no SQLite substitution."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from dockflow.api import create_app
from dockflow.client import SourceClient
from dockflow.database import connect, migrate
from dockflow.domain import Eligible, Escalated
from dockflow.eligibility import evaluate_release
from dockflow.seed import seed_demo

pytestmark = pytest.mark.integration
ANCHOR = datetime(2026, 12, 13, 17, tzinfo=timezone.utc)
KEYS = {"test-demo": "tenant-demo", "test-other": "tenant-other"}
PATHS = [
    "/oms/orders/order-ready",
    "/wms/orders/order-ready/inventory",
    "/wms/orders/order-ready/events",
    "/carrier/orders/order-ready/pickup",
]


@pytest.fixture
def database_url():
    url = os.environ.get("DOCKFLOW_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set DOCKFLOW_TEST_DATABASE_URL to run real PostgreSQL integration tests")
    schema = f"dockflow_test_{uuid4().hex}"
    with connect(url) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    isolated = make_conninfo(url, options=f"-csearch_path={schema}")
    try:
        yield isolated
    finally:
        # Only the uniquely generated schema owned by this test is removed.
        with connect(url) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def seeded_url(database_url):
    migrate(database_url)
    assert seed_demo(database_url, anchor=ANCHOR)
    return database_url


@pytest.fixture
def http(seeded_url):
    app = create_app(seeded_url, KEYS, clock=lambda: ANCHOR)
    with TestClient(app, headers={"Authorization": "Bearer test-demo"}) as client:
        yield client


@pytest.mark.parametrize("order_id,expected", [
    ("order-ready", set()),
    ("order-conflict", {"conflicting_inventory"}),
    ("order-missed", {"pickup_cutoff_passed"}),
    ("order-protected", {"protected_hold"}),
])
def test_seeded_cases_through_typed_http_tools(http, order_id, expected):
    source = SourceClient(http)
    snapshot = source.get_snapshot(order_id)
    result = evaluate_release(snapshot, now=ANCHOR)
    if expected:
        assert isinstance(result, Escalated)
        assert {reason.code for reason in result.reasons} == expected
    else:
        assert isinstance(result, Eligible)
        assert len(result.proposal.expected_versions) == 5
    warehouse = source.get_warehouse_events(order_id)
    assert len(warehouse.holds) == len(warehouse.events) == 1
    assert warehouse.events[0].event_type == "hold_applied"


@pytest.mark.parametrize("path", PATHS)
def test_missing_and_other_tenant_records_are_indistinguishable(http, seeded_url, path):
    # Make an order exist only for the other tenant.
    with connect(seeded_url) as conn:
        conn.execute("""
            INSERT INTO orders (tenant_id, id, facility_id, source, status, ship_by, updated_at)
            VALUES ('tenant-other', 'private-order', 'denver', 'oms', 'blocked', %s, %s)
        """, (ANCHOR + timedelta(hours=3), ANCHOR))
    private = http.get(path.replace("order-ready", "private-order"))
    absent = http.get(path.replace("order-ready", "absent-order"))
    assert private.status_code == absent.status_code == 404
    assert private.json() == absent.json()


def test_token_controls_tenant_not_query_or_header(http):
    response = http.get(PATHS[0], params={"tenant_id": "tenant-other"}, headers={"X-Tenant-ID": "tenant-other"})
    assert response.status_code == 200
    assert response.json()["tenant_id"] == "tenant-demo"
    response = http.get(PATHS[0], headers={"Authorization": "Bearer test-other"})
    assert response.json()["tenant_id"] == "tenant-other"


def test_read_confirms_observation_without_mutating_versions(seeded_url):
    later = ANCHOR + timedelta(minutes=10)
    app = create_app(seeded_url, KEYS, clock=lambda: later)
    with TestClient(app, headers={"Authorization": "Bearer test-demo"}) as client:
        snapshot = SourceClient(client).get_snapshot("order-ready")
    assert all(record.observed_at == later for _, record in snapshot.records())
    assert all(record.version == 1 for _, record in snapshot.records())
    with connect(seeded_url) as conn:
        assert conn.execute("SELECT DISTINCT updated_at FROM orders").fetchall() == [{"updated_at": ANCHOR}]


def test_new_app_reads_persisted_changes(seeded_url):
    with connect(seeded_url) as conn:
        conn.execute("""
            UPDATE inventory_evidence SET available_to_order = 1, version = version + 1
            WHERE tenant_id = 'tenant-demo' AND order_id = 'order-ready'
        """)
    with TestClient(create_app(seeded_url, KEYS, clock=lambda: ANCHOR),
                    headers={"Authorization": "Bearer test-demo"}) as client:
        snapshot = SourceClient(client).get_snapshot("order-ready")
        assert {row.version for row in snapshot.inventory} == {2}
        result = evaluate_release(snapshot, now=ANCHOR)
        assert isinstance(result, Escalated)
        assert {reason.code for reason in result.reasons} == {"insufficient_inventory"}


def test_migration_is_repeatable_and_concurrency_safe(database_url):
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(migrate, [database_url, database_url]))
    seed_demo(database_url, anchor=ANCHOR)
    migrate(database_url)
    with connect(database_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM schema_migrations").fetchone()["n"] == 1
        assert conn.execute("SELECT count(*) AS n FROM orders").fetchone()["n"] == 8


def test_failed_migration_rolls_back_schema(database_url):
    with connect(database_url) as conn:
        conn.execute("CREATE TABLE orders (marker text)")
    with pytest.raises(psycopg.errors.DuplicateTable):
        migrate(database_url)
    with connect(database_url) as conn:
        assert conn.execute("SELECT to_regclass('tenants') AS t").fetchone()["t"] is None
        assert conn.execute("SELECT to_regclass('schema_migrations') AS t").fetchone()["t"] is None


@pytest.mark.parametrize("change", [
    "UPDATE schema_migrations SET checksum = 'tampered'",
    "INSERT INTO schema_migrations (name, checksum) VALUES ('999_future.sql', 'unknown')",
])
def test_incompatible_migrations_are_rejected(seeded_url, change):
    with connect(seeded_url) as conn:
        conn.execute(change)
    with pytest.raises(RuntimeError):
        migrate(seeded_url)


def test_reseed_does_not_reset_source_state(seeded_url):
    with connect(seeded_url) as conn:
        conn.execute("UPDATE holds SET active = false, version = 2")
    assert not seed_demo(seeded_url, anchor=ANCHOR + timedelta(days=1))
    with connect(seeded_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM holds WHERE active").fetchone()["n"] == 0
        assert conn.execute("SELECT anchor_at FROM demo_seeds").fetchone()["anchor_at"] == ANCHOR


def test_concurrent_seed_is_atomic(database_url):
    migrate(database_url)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: seed_demo(database_url, anchor=ANCHOR), range(2)))
    assert sorted(results) == [False, True]
    with connect(database_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM orders").fetchone()["n"] == 8


def test_complete_hold_and_event_history_is_returned(http, seeded_url):
    with connect(seeded_url) as conn:
        conn.execute("""
            INSERT INTO holds (tenant_id, order_id, id, source, kind, active, releasable, updated_at)
            SELECT 'tenant-demo', 'order-ready', 'history-' || n, 'wms', 'administrative', false, true, %s
            FROM generate_series(1, 125) n
        """, (ANCHOR,))
        conn.execute("""
            INSERT INTO warehouse_events
                (tenant_id, order_id, id, source, event_type, detail, occurred_at, updated_at)
            SELECT 'tenant-demo', 'order-ready', 'history-' || n, 'wms', 'note', 'Historical note', %s, %s
            FROM generate_series(1, 125) n
        """, (ANCHOR, ANCHOR))
    response = SourceClient(http).get_warehouse_events("order-ready")
    assert len(response.holds) == len(response.events) == 126
    assert sum(hold.active for hold in response.holds) == 1


def test_missing_inventory_escalates_and_missing_pickup_fails(http, seeded_url):
    with connect(seeded_url) as conn:
        conn.execute("DELETE FROM inventory_evidence WHERE tenant_id = 'tenant-demo' AND order_id = 'order-ready'")
    snapshot = SourceClient(http).get_snapshot("order-ready")
    result = evaluate_release(snapshot, now=ANCHOR)
    assert isinstance(result, Escalated)
    assert {reason.code for reason in result.reasons} == {"missing_inventory"}
    with connect(seeded_url) as conn:
        conn.execute("DELETE FROM carrier_pickups WHERE tenant_id = 'tenant-demo' AND order_id = 'order-ready'")
    assert http.get(PATHS[-1]).status_code == 404


@pytest.mark.parametrize("statement", [
    "UPDATE inventory_evidence SET available_to_order = -1",
    "UPDATE order_items SET quantity = 0",
    "UPDATE orders SET status = 'invented'",
    "UPDATE holds SET version = 0",
    "UPDATE carrier_pickups SET cutoff_at = pickup_at + interval '1 hour'",
])
def test_database_rejects_invalid_operational_state(seeded_url, statement):
    with pytest.raises(psycopg.errors.CheckViolation):
        with connect(seeded_url) as conn:
            conn.execute(statement)


def test_database_rejects_cross_scope_relationship(seeded_url):
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with connect(seeded_url) as conn:
            conn.execute("UPDATE holds SET tenant_id = 'unknown-tenant' WHERE tenant_id = 'tenant-demo'")
    with connect(seeded_url) as conn:
        conn.execute("INSERT INTO facilities VALUES ('tenant-demo', 'remote', 'UTC')")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with connect(seeded_url) as conn:
            conn.execute("UPDATE carrier_pickups SET facility_id = 'remote' WHERE tenant_id = 'tenant-demo'")


def test_no_public_mutation_endpoints(http):
    for path in PATHS:
        assert http.post(path, json={"status": "released"}).status_code == 405


def test_invalid_persisted_record_fails_closed(http, seeded_url):
    with connect(seeded_url) as conn:
        conn.execute("UPDATE facilities SET warehouse_timezone = 'Invalid/Zone'")
    response = http.get(PATHS[-1])
    assert response.status_code == 502
    assert response.json() == {"detail": "Source record failed validation"}
