"""Typed tools over HTTP, independent of PostgreSQL implementation details."""

from urllib.parse import quote

import httpx

from dockflow.domain import CarrierPickup, OperationalSnapshot, Order
from dockflow.source_models import InventoryResponse, WarehouseResponse
from dockflow.workflow_models import ActionReceipt, ReleaseRequest


class SourceClient:
    def __init__(self, http: httpx.Client):
        """The caller owns a client configured with base URL, auth, and timeouts."""
        self.http = http

    def _get(self, path: str, model):
        response = self.http.get(path)
        response.raise_for_status()
        return model.model_validate(response.json())

    def get_order(self, order_id: str) -> Order:
        return self._get(f"/oms/orders/{quote(order_id, safe='')}", Order)

    def get_inventory(self, order_id: str) -> InventoryResponse:
        return self._get(f"/wms/orders/{quote(order_id, safe='')}/inventory", InventoryResponse)

    def get_warehouse_events(self, order_id: str) -> WarehouseResponse:
        return self._get(f"/wms/orders/{quote(order_id, safe='')}/events", WarehouseResponse)

    def get_pickup_schedule(self, order_id: str) -> CarrierPickup:
        return self._get(f"/carrier/orders/{quote(order_id, safe='')}/pickup", CarrierPickup)

    def release_order(self, order_id: str, request: ReleaseRequest) -> ActionReceipt:
        response = self.http.post(f"/wms/orders/{quote(order_id, safe='')}/release", json=request.model_dump(mode="json"))
        response.raise_for_status()
        return ActionReceipt.model_validate(response.json())

    def get_release_receipt(self, order_id: str, case_id: str) -> ActionReceipt | None:
        response = self.http.get(f"/wms/orders/{quote(order_id, safe='')}/releases/{quote(case_id, safe='')}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return ActionReceipt.model_validate(response.json())

    def get_snapshot(self, order_id: str) -> OperationalSnapshot:
        order = self.get_order(order_id)
        inventory = self.get_inventory(order_id)
        warehouse = self.get_warehouse_events(order_id)
        pickup = self.get_pickup_schedule(order_id)
        # Envelope scope must also agree, even when an API returns empty lists.
        for response in (inventory, warehouse):
            if response.tenant_id != order.tenant_id or response.order_id != order.id:
                raise ValueError("Source response scope does not match the order")
        if order.id != order_id:
            raise ValueError("Source returned a different order")
        return OperationalSnapshot(order=order, inventory=inventory.inventory,
                                   holds=warehouse.holds, pickup=pickup)
