from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from dockflow.domain import Eligible, Escalated, OperationalSnapshot
from dockflow.eligibility import evaluate_release

NOW = datetime.fromisoformat("2026-12-13T17:00:00+00:00")


def codes(snapshot):
    result = evaluate_release(snapshot, now=NOW)
    assert isinstance(result, Escalated)
    return {reason.code for reason in result.reasons}


@pytest.mark.parametrize("record,field,value", [
    ("inventory", "tenant_id", "other-tenant"),
    ("inventory", "facility_id", "other-facility"),
    ("inventory", "order_id", "other-order"),
    ("holds", "order_id", "other-order"),
    ("pickup", "tenant_id", "other-tenant"),
    ("pickup", "facility_id", "other-facility"),
    ("pickup", "order_id", "other-order"),
])
def test_rejects_mixed_scope(make_snapshot, record, field, value):
    def change(data):
        target = data[record][0] if record in {"inventory", "holds"} else data[record]
        target[field] = value
    assert codes(make_snapshot(change)) == {"record_scope_mismatch"}


@pytest.mark.parametrize("change,expected", [
    (lambda d: d.update(inventory=[]), "missing_inventory"),
    (lambda d: d.update(holds=[]), "no_active_hold"),
    (lambda d: d["holds"][0].update(active=False), "no_active_hold"),
    (lambda d: d["holds"][0].update(releasable=False), "protected_hold"),
    (lambda d: d["inventory"][0].update(observed_at="2026-12-13T17:00:01Z"), "future_evidence"),
    (lambda d: d["inventory"].append(dict(d["inventory"][0])), "duplicate_evidence"),
    (lambda d: d["order"].update(ship_by="2026-12-13T18:59:00Z"), "pickup_after_deadline"),
])
def test_fail_closed_on_incomplete_or_invalid_evidence(make_snapshot, change, expected):
    assert codes(make_snapshot(change)) == {expected}


def test_repeated_sku_lines_are_summed(make_snapshot):
    def change(data):
        data["order"]["items"].append({"sku": "widget", "quantity": 1})
    assert codes(make_snapshot(change)) == {"insufficient_inventory"}


def test_inventory_is_required_for_every_sku(make_snapshot):
    def change(data):
        data["order"]["items"].append({"sku": "gadget", "quantity": 1})
    assert codes(make_snapshot(change)) == {"missing_inventory"}


def test_agreeing_inventory_is_not_added_together(make_snapshot):
    def change(data):
        data["inventory"][0]["available_to_order"] = 2
        data["inventory"].append({**data["inventory"][0], "source": "erp"})
    assert codes(make_snapshot(change)) == {"insufficient_inventory"}


def test_inactive_protected_hold_does_not_block(make_snapshot):
    def change(data):
        data["holds"].append({**data["holds"][0], "id": "old-hold", "kind": "quality_control", "active": False})
    assert isinstance(evaluate_release(make_snapshot(change), now=NOW), Eligible)


def test_freshness_boundary_and_custom_policy(make_snapshot):
    snapshot = make_snapshot(lambda d: d["inventory"][0].update(observed_at="2026-12-13T16:55:00Z"))
    assert isinstance(evaluate_release(snapshot, now=NOW), Eligible)
    result = evaluate_release(snapshot, now=NOW, max_evidence_age=timedelta(minutes=4))
    assert isinstance(result, Escalated)
    assert {reason.code for reason in result.reasons} == {"stale_evidence"}


def test_shipping_deadline_boundary(make_snapshot):
    snapshot = make_snapshot(lambda d: d["order"].update(ship_by=NOW.isoformat()))
    assert codes(snapshot) == {"shipping_deadline_passed", "pickup_after_deadline"}


def test_proposal_binds_changed_record_versions(make_snapshot):
    first = evaluate_release(make_snapshot(), now=NOW)
    second = evaluate_release(make_snapshot(lambda d: d["inventory"][0].update(version=2)), now=NOW)
    assert isinstance(first, Eligible) and isinstance(second, Eligible)
    assert first.proposal != second.proposal
    assert second.proposal.expected_versions[2].version == 2


def test_dst_fallback_uses_instants_for_pickup_ordering(make_snapshot):
    zone = ZoneInfo("America/Denver")

    def change(data):
        # 01:15 in the second occurrence is later than 01:30 in the first.
        data["pickup"]["cutoff_at"] = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=0)
        data["pickup"]["pickup_at"] = datetime(2026, 11, 1, 1, 15, tzinfo=zone, fold=1)
        data["order"]["ship_by"] = "2026-11-01T09:00:00Z"
        for record in [data["order"], *data["holds"], *data["inventory"], data["pickup"]]:
            record["observed_at"] = "2026-11-01T07:00:00Z"

    result = evaluate_release(make_snapshot(change), now=datetime.fromisoformat("2026-11-01T07:00:00Z"))
    assert isinstance(result, Eligible)


def test_requires_explicit_aware_clock(make_snapshot):
    with pytest.raises(ValueError, match="timezone-aware"):
        evaluate_release(make_snapshot(), now=datetime(2026, 12, 13))


@pytest.mark.parametrize("seconds", [0, -1])
def test_requires_positive_freshness_policy(make_snapshot, seconds):
    with pytest.raises(ValueError, match="positive"):
        evaluate_release(make_snapshot(), now=NOW, max_evidence_age=timedelta(seconds=seconds))


@pytest.mark.parametrize("change", [
    lambda d: d["order"].update(ship_by="2026-12-13T20:00:00"),
    lambda d: d["inventory"][0].update(observed_at="2026-12-13T16:59:00"),
    lambda d: d["order"]["items"][0].update(quantity=0),
    lambda d: d["inventory"][0].update(available_to_order=-1),
    lambda d: d["order"].update(version=0),
    lambda d: d["pickup"].update(warehouse_timezone="Unknown/Warehouse"),
    lambda d: d["pickup"].update(cutoff_at="2026-12-13T20:00:00Z"),
    lambda d: d["holds"][0].update(kind="unknown"),
    lambda d: d["order"].update(unrecognized_field=True),
])
def test_rejects_malformed_source_records(snapshot_data, change):
    change(snapshot_data)
    with pytest.raises(ValidationError):
        OperationalSnapshot.model_validate(snapshot_data)
