from copy import deepcopy

import pytest

from dockflow.domain import OperationalSnapshot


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
