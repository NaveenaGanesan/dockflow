"""Tenant-scoped source reads, each using a consistent PostgreSQL transaction."""

from datetime import datetime

from dockflow.database import connect
from dockflow.domain import CarrierPickup, Hold, InventoryEvidence, Order
from dockflow.source_models import InventoryResponse, WarehouseEvent, WarehouseResponse


class SourceNotFound(Exception):
    pass


def observed(row: dict, now: datetime) -> dict:
    # A source read confirms its current state. updated_at is the mutation time,
    # not the observation time, and must not make unchanged records appear stale.
    return {**{key: value for key, value in row.items() if key != "updated_at"}, "observed_at": now}


class SourceReader:
    def __init__(self, database_url: str):
        self.database_url = database_url

    def read(self, service: str, tenant_id: str, order_id: str, now: datetime):
        with connect(self.database_url) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            return self.read_in_transaction(conn, service, tenant_id, order_id, now)

    def read_in_transaction(self, conn, service: str, tenant_id: str, order_id: str, now: datetime):
        params = (tenant_id, order_id)
        order = conn.execute("SELECT * FROM orders WHERE tenant_id = %s AND id = %s", params).fetchone()
        if order is None:
            # Deliberately indistinguishable from another tenant's order.
            raise SourceNotFound()
        if service == "order":
            items = conn.execute("""
                SELECT sku, quantity FROM order_items
                WHERE tenant_id = %s AND order_id = %s ORDER BY line_number
            """, params).fetchall()
            return Order.model_validate({**observed(order, now), "items": items})
        if service == "inventory":
            rows = conn.execute("""
                SELECT * FROM inventory_evidence WHERE tenant_id = %s AND order_id = %s
                ORDER BY source, id
            """, params).fetchall()
            return InventoryResponse(tenant_id=tenant_id, order_id=order_id,
                inventory=tuple(InventoryEvidence.model_validate(observed(row, now)) for row in rows))
        if service == "warehouse":
            holds = conn.execute("""
                SELECT * FROM holds WHERE tenant_id = %s AND order_id = %s ORDER BY source, id
            """, params).fetchall()
            events = conn.execute("""
                SELECT * FROM warehouse_events WHERE tenant_id = %s AND order_id = %s
                ORDER BY occurred_at, source, id
            """, params).fetchall()
            return WarehouseResponse(tenant_id=tenant_id, order_id=order_id,
                holds=tuple(Hold.model_validate(observed(row, now)) for row in holds),
                events=tuple(WarehouseEvent.model_validate(observed(row, now)) for row in events))
        if service == "pickup":
            row = conn.execute("""
                SELECT p.*, f.warehouse_timezone FROM carrier_pickups p
                JOIN facilities f ON f.tenant_id = p.tenant_id AND f.id = p.facility_id
                WHERE p.tenant_id = %s AND p.order_id = %s
            """, params).fetchone()
            if row is None:
                raise SourceNotFound()
            return CarrierPickup.model_validate(observed(row, now))
        raise ValueError(f"Unknown source service: {service}")
