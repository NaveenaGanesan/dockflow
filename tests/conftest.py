import os
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from dockflow.database import connect, migrate
from dockflow.domain import OperationalSnapshot
from dockflow.seed import seed_demo

ANCHOR = datetime(2026, 12, 13, 17, tzinfo=timezone.utc)


@pytest.fixture
def snapshot_data():
    common = {
        "tenant_id": "tenant-1", "version": 1,
        "observed_at": "2026-12-13T16:59:00Z",
    }
    return {
        "order": {
            **common, "id": "order-101", "source": "oms",
            "facility_id": "denver", "status": "blocked",
            "ship_by": "2026-12-13T20:00:00Z",
            "items": [{"sku": "widget", "quantity": 4}],
        },
        "holds": [{
            **common, "id": "hold-101", "source": "wms",
            "order_id": "order-101", "kind": "administrative",
            "active": True, "releasable": True,
        }],
        "inventory": [{
            **common, "id": "stock-101", "source": "wms",
            "facility_id": "denver", "order_id": "order-101",
            "sku": "widget", "available_to_order": 4,
        }],
        "pickup": {
            **common, "id": "pickup-101", "source": "carrier",
            "facility_id": "denver", "order_id": "order-101",
            "warehouse_timezone": "America/Denver",
            "cutoff_at": "2026-12-13T11:00:00-07:00",
            "pickup_at": "2026-12-13T12:00:00-07:00",
        },
    }


@pytest.fixture
def make_snapshot(snapshot_data):
    def build(change=None):
        data = deepcopy(snapshot_data)
        if change:
            change(data)
        return OperationalSnapshot.model_validate(data)
    return build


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
