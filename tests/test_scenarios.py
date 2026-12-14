"""Ten authored eligibility cases; no LLM or mutable systems are involved."""

from copy import deepcopy
from datetime import datetime

import pytest

from dockflow.domain import Eligible, Escalated, OperationalSnapshot
from dockflow.eligibility import evaluate_release


SCENARIOS = [
    ("valid_release", set()),
    ("insufficient_inventory", {"insufficient_inventory"}),
    ("conflicting_inventory", {"conflicting_inventory"}),
    ("missed_pickup", {"pickup_cutoff_passed"}),
    ("cutoff_boundary", {"pickup_cutoff_passed"}),
    ("warehouse_local_timing", set()),
    ("quality_control_hold", {"protected_hold"}),
    ("multiple_blocking_holds", {"multiple_active_holds"}),
    ("stale_evidence", {"stale_evidence"}),
    ("already_released", {"order_not_blocked"}),
]


@pytest.mark.parametrize("name,expected_reasons", SCENARIOS, ids=[s[0] for s in SCENARIOS])
def test_authored_scenarios(snapshot_data, name, expected_reasons):
    data = deepcopy(snapshot_data)
    now = datetime.fromisoformat("2026-12-13T17:00:00+00:00")
    if name == "insufficient_inventory":
        data["inventory"][0]["available_to_order"] = 3
    elif name == "conflicting_inventory":
        other = {**data["inventory"][0], "id": "stock-202", "source": "erp", "available_to_order": 3}
        data["inventory"].append(other)
    elif name == "missed_pickup":
        data["pickup"]["cutoff_at"] = "2026-12-13T09:00:00-07:00"
        data["pickup"]["pickup_at"] = "2026-12-13T09:30:00-07:00"
    elif name == "cutoff_boundary":
        data["pickup"]["cutoff_at"] = "2026-12-13T10:00:00-07:00"
    elif name == "warehouse_local_timing":
        # The UTC calendar date is the next day. Compare instants, not local
        # clock numbers or dates. Both records are still fresh at evaluation.
        now = datetime.fromisoformat("2026-12-14T00:00:00+00:00")
        for record in [data["order"], *data["holds"], *data["inventory"], data["pickup"]]:
            record["observed_at"] = "2026-12-13T16:59:00-07:00"
        data["pickup"]["cutoff_at"] = "2026-12-13T17:30:00-07:00"
        data["pickup"]["pickup_at"] = "2026-12-13T18:00:00-07:00"
        data["order"]["ship_by"] = "2026-12-14T02:00:00Z"
    elif name == "quality_control_hold":
        # Even a source incorrectly marking a QC hold releasable cannot allow it.
        data["holds"][0]["kind"] = "quality_control"
    elif name == "multiple_blocking_holds":
        data["holds"].append({**data["holds"][0], "id": "hold-202"})
    elif name == "stale_evidence":
        data["inventory"][0]["observed_at"] = "2026-12-13T16:54:59Z"
    elif name == "already_released":
        data["order"]["status"] = "released"

    snapshot = OperationalSnapshot.model_validate(data)
    before = snapshot.model_dump(mode="json")
    result = evaluate_release(snapshot, now=now)
    assert snapshot.model_dump(mode="json") == before
    if expected_reasons:
        assert isinstance(result, Escalated)
        assert {reason.code for reason in result.reasons} == expected_reasons
        for reason in result.reasons:
            assert reason.message
            assert reason.evidence
            assert all(ref in snapshot.evidence() for ref in reason.evidence)
    else:
        assert isinstance(result, Eligible)
        proposal = result.proposal
        assert proposal.action == "release_administrative_hold"
        assert proposal.tenant_id == snapshot.order.tenant_id
        assert proposal.order_id == snapshot.order.id
        assert proposal.hold_id == snapshot.holds[0].id
        assert proposal.expected_versions == snapshot.evidence()
        assert proposal.evaluated_at == now
