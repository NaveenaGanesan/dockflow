"""Typed transport contracts for the simulated source APIs."""

from typing import Literal

from pydantic import AwareDatetime

from dockflow.domain import Hold, Identifier, InventoryEvidence, Model, Record


class WarehouseEvent(Record):
    order_id: Identifier
    event_type: Literal["hold_applied", "hold_released", "note"]
    detail: str
    occurred_at: AwareDatetime


class InventoryResponse(Model):
    tenant_id: Identifier
    order_id: Identifier
    inventory: tuple[InventoryEvidence, ...]


class WarehouseResponse(Model):
    tenant_id: Identifier
    order_id: Identifier
    holds: tuple[Hold, ...]
    events: tuple[WarehouseEvent, ...]
