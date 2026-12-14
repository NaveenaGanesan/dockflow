"""Pure release eligibility rules. No reads, mutations, approval, or clock IO."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from dockflow.domain import (
    Eligible, EligibilityDecision, Escalated, EscalationReason,
    OperationalSnapshot, ReasonCode, ReleaseProposal,
)


def evaluate_release(
    snapshot: OperationalSnapshot,
    *,
    now: datetime,
    max_evidence_age: timedelta = timedelta(minutes=5),
) -> EligibilityDecision:
    """Propose removal of exactly one allowed hold, or explain why to escalate.

    Eligible never means approved or released. Callers must obtain approval and
    revalidate current source records before any subsequent mutation.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    if max_evidence_age <= timedelta(0):
        raise ValueError("max_evidence_age must be positive")
    now = now.astimezone(timezone.utc)
    order = snapshot.order
    refs = snapshot.evidence()
    reasons: list[EscalationReason] = []

    def reject(code: ReasonCode, message: str, indices: list[int]) -> None:
        reasons.append(EscalationReason(
            code=code, message=message, evidence=tuple(refs[i] for i in indices),
        ))

    records = snapshot.records()
    for i, (_, record) in enumerate(records):
        wrong_scope = record.tenant_id != order.tenant_id
        if hasattr(record, "order_id"):
            wrong_scope |= record.order_id != order.id
        if hasattr(record, "facility_id"):
            wrong_scope |= record.facility_id != order.facility_id
        if wrong_scope:
            reject("record_scope_mismatch", "Record does not belong to this order's scope.", [0, i])

    identities = [(kind, record.source, record.id) for kind, record in records]
    if len(set(identities)) != len(identities):
        reject("duplicate_evidence", "Repeated source identities require reconciliation.", list(range(len(refs))))
    # Do not derive business conclusions from mixed-scope or ambiguous records.
    if reasons:
        return Escalated(reasons=tuple(reasons))

    for i, (_, record) in enumerate(records):
        observed_at = record.observed_at.astimezone(timezone.utc)
        if observed_at > now:
            reject("future_evidence", "Record observation is later than evaluation time.", [i])
        elif now - observed_at > max_evidence_age:
            reject("stale_evidence", "Refresh this record before proposing a release.", [i])

    if order.status != "blocked":
        reject("order_not_blocked", "Only a blocked order can receive a release proposal.", [0])

    active = [(i, hold) for i, hold in enumerate(snapshot.holds, start=1) if hold.active]
    if not active:
        reject("no_active_hold", "No active hold is available to release.", [0])
    if len(active) > 1:
        reject("multiple_active_holds", "The initial workflow supports exactly one active hold.", [i for i, _ in active])
    for i, hold in active:
        if hold.kind != "administrative" or not hold.releasable:
            reject("protected_hold", "Only an explicitly releasable administrative hold is allowed.", [i])

    required: Counter[str] = Counter()
    for item in order.items:
        required[item.sku] += item.quantity
    inventory_indices: dict[str, list[int]] = defaultdict(list)
    for i, item in enumerate(snapshot.inventory, start=1 + len(snapshot.holds)):
        inventory_indices[item.sku].append(i)
    for sku, quantity in sorted(required.items()):
        indices = inventory_indices[sku]
        amounts = {records[i][1].available_to_order for i in indices}
        if not amounts:
            reject("missing_inventory", f"No inventory evidence for SKU {sku}.", [0])
        elif len(amounts) > 1:
            reject("conflicting_inventory", f"Inventory sources disagree for SKU {sku}.", indices)
        elif next(iter(amounts)) < quantity:
            reject("insufficient_inventory", f"Inventory cannot cover {quantity} units of SKU {sku}.", [0, *indices])

    pickup = snapshot.pickup
    if now >= pickup.cutoff_at.astimezone(timezone.utc):
        reject("pickup_cutoff_passed", "The carrier acceptance cutoff has been reached.", [len(refs) - 1])
    if now >= order.ship_by.astimezone(timezone.utc):
        reject("shipping_deadline_passed", "The order's shipping deadline has been reached.", [0])
    if pickup.pickup_at.astimezone(timezone.utc) > order.ship_by.astimezone(timezone.utc):
        reject("pickup_after_deadline", "This pickup cannot meet the shipping deadline.", [0, len(refs) - 1])

    if reasons:
        return Escalated(reasons=tuple(reasons))
    return Eligible(proposal=ReleaseProposal(
        tenant_id=order.tenant_id, order_id=order.id, hold_id=active[0][1].id,
        evaluated_at=now, expected_versions=refs,
    ))
