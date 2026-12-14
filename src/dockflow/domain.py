"""Validated operational snapshots and evidence-bound proposals.

These models describe source data, not permissions. Trusted request context and
approval enforcement belong to the future execution boundary.
"""

from datetime import timezone
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field,
    NonNegativeInt, PositiveInt, model_validator,
)

Identifier = Annotated[str, Field(min_length=1, strict=True)]


def valid_timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("warehouse_timezone must be an IANA time zone") from exc
    return value


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Record(Model):
    id: Identifier
    tenant_id: Identifier
    source: Identifier
    version: PositiveInt
    observed_at: AwareDatetime


class OrderItem(Model):
    sku: Identifier
    quantity: PositiveInt


class Order(Record):
    facility_id: Identifier
    status: Literal["blocked", "released", "shipped", "cancelled"]
    ship_by: AwareDatetime
    items: Annotated[tuple[OrderItem, ...], Field(min_length=1)]


class Hold(Record):
    order_id: Identifier
    kind: Literal["administrative", "quality_control", "other"]
    active: bool
    releasable: bool


class InventoryEvidence(Record):
    facility_id: Identifier
    order_id: Identifier
    sku: Identifier
    # Source adapters must account for other orders' reservations. This amount
    # includes this order's reservations; it is not raw on-hand inventory.
    available_to_order: NonNegativeInt


class CarrierPickup(Record):
    facility_id: Identifier
    order_id: Identifier
    warehouse_timezone: Annotated[str, AfterValidator(valid_timezone)]
    cutoff_at: AwareDatetime
    pickup_at: AwareDatetime

    @model_validator(mode="after")
    def cutoff_precedes_pickup(self) -> "CarrierPickup":
        if self.cutoff_at.astimezone(timezone.utc) > self.pickup_at.astimezone(timezone.utc):
            raise ValueError("cutoff_at must be at or before pickup_at")
        return self


RecordKind = Literal["order", "hold", "inventory", "pickup"]


class EvidenceRef(Model):
    kind: RecordKind
    source: Identifier
    record_id: Identifier
    version: PositiveInt


class OperationalSnapshot(Model):
    order: Order
    holds: tuple[Hold, ...]
    inventory: tuple[InventoryEvidence, ...]
    pickup: CarrierPickup

    def records(self) -> tuple[tuple[RecordKind, Record], ...]:
        return (
            ("order", self.order),
            *(("hold", hold) for hold in self.holds),
            *(("inventory", item) for item in self.inventory),
            ("pickup", self.pickup),
        )

    def evidence(self) -> tuple[EvidenceRef, ...]:
        return tuple(
            EvidenceRef(kind=kind, source=record.source,
                        record_id=record.id, version=record.version)
            for kind, record in self.records()
        )


ReasonCode = Literal[
    "record_scope_mismatch", "duplicate_evidence", "stale_evidence",
    "future_evidence", "order_not_blocked", "no_active_hold",
    "protected_hold", "multiple_active_holds", "missing_inventory",
    "conflicting_inventory", "insufficient_inventory", "pickup_cutoff_passed",
    "shipping_deadline_passed", "pickup_after_deadline",
]


class EscalationReason(Model):
    code: ReasonCode
    message: str
    evidence: tuple[EvidenceRef, ...]


class ReleaseProposal(Model):
    action: Literal["release_administrative_hold"] = "release_administrative_hold"
    tenant_id: Identifier
    order_id: Identifier
    hold_id: Identifier
    evaluated_at: AwareDatetime
    expected_versions: tuple[EvidenceRef, ...]


class Eligible(Model):
    decision: Literal["eligible"] = "eligible"
    proposal: ReleaseProposal


class Escalated(Model):
    decision: Literal["escalated"] = "escalated"
    reasons: Annotated[tuple[EscalationReason, ...], Field(min_length=1)]


EligibilityDecision = Eligible | Escalated
