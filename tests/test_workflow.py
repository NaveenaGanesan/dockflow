"""Approval and execution safety through HTTP boundaries and real PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from dockflow.api import create_app, get_source_client
from dockflow.cases import WorkflowError
from dockflow.client import SourceClient
from dockflow.database import connect
from dockflow.domain import OperationalSnapshot
from dockflow.release import ReleaseService
from dockflow.workflow_models import Principal, ReleaseRequest

pytestmark = pytest.mark.integration
NOW = datetime(2026, 12, 13, 17, tzinfo=timezone.utc)
OPERATORS = {
    "op-demo": {"tenant_id": "tenant-demo", "actor_id": "alice", "role": "operator"},
    "op-other": {"tenant_id": "tenant-other", "actor_id": "bob", "role": "operator"},
    "investigator": {"tenant_id": "tenant-demo", "actor_id": "scout", "role": "investigator"},
}


def make_app(url, clock, *, enable_faults=False):
    app = create_app(url, {"source-only": "tenant-demo"}, operator_keys=OPERATORS, clock=lambda: clock["now"],
                     enable_faults=enable_faults, fault_delay_seconds=0)

    def sources(request: Request):
        # Real HTTP serialization/auth/routes via ASGI, without a network server.
        with TestClient(app, headers={"Authorization": request.headers["Authorization"]}) as source_http:
            yield SourceClient(source_http)

    app.dependency_overrides[get_source_client] = sources
    return app


@pytest.fixture
def clock():
    return {"now": NOW}


@pytest.fixture
def app(seeded_url, clock):
    return make_app(seeded_url, clock)


@pytest.fixture
def http(app):
    with TestClient(app, headers={"Authorization": "Bearer op-demo"}) as client:
        yield client


def open_case(http, order_id="order-ready"):
    response = http.post("/cases", json={"order_id": order_id})
    assert response.status_code == 201, response.text
    return response.json()


def decide(http, case, decision="approve"):
    return http.post(f"/cases/{case['id']}/decision", json={
        "decision": decision, "proposal_hash": case["approval"]["proposal_hash"],
    })


def approved_case(http):
    case = open_case(http)
    response = decide(http, case)
    assert response.status_code == 200, response.text
    return response.json()


def release_request(case):
    return ReleaseRequest(case_id=case["id"], approval_id=case["approval"]["id"], idempotency_key=f"release:{case['id']}")


def assert_not_released(url):
    with connect(url) as conn:
        order = conn.execute("SELECT status FROM orders WHERE tenant_id = 'tenant-demo' AND id = 'order-ready'").fetchone()
        assert order["status"] == "blocked"
        assert conn.execute("SELECT count(*) AS n FROM action_logs").fetchone()["n"] == 0
        assert conn.execute("SELECT active FROM holds WHERE tenant_id = 'tenant-demo' AND order_id = 'order-ready'").fetchone()["active"]


def test_complete_release_requires_separate_verification(http, seeded_url):
    case = open_case(http)
    assert case["status"] == "awaiting_approval"
    assert case["approval"]["status"] == "pending"
    assert case["action"] is case["verification"] is None
    assert_not_released(seeded_url)
    assert decide(http, case).status_code == 200
    executed = http.post(f"/cases/{case['id']}/execute")
    assert executed.status_code == 200, executed.text
    verifying = executed.json()
    assert verifying["status"] == "verifying"
    assert verifying["verified_at"] is verifying["verification"] is None
    assert verifying["approval"]["status"] == "consumed"
    assert verifying["action"]["executed_by"] == "alice"
    response = http.post(f"/cases/{case['id']}/verify")
    assert response.status_code == 200, response.text
    resolved = response.json()
    assert resolved["status"] == "resolved"
    assert resolved["verified_by"] == "alice"
    assert resolved["verification"]["order"]["status"] == "released"
    assert not any(hold["active"] for hold in resolved["verification"]["holds"])
    assert [event["kind"] for event in resolved["events"]] == [
        "investigated", "approval_approved", "execution_requested", "mutation_succeeded", "verification_succeeded",
    ]
    with connect(seeded_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM action_logs").fetchone()["n"] == 1
        assert conn.execute("SELECT count(*) AS n FROM warehouse_events WHERE event_type = 'hold_released'").fetchone()["n"] == 1


@pytest.mark.parametrize("order_id,reason", [
    ("order-conflict", "conflicting_inventory"),
    ("order-missed", "pickup_cutoff_passed"),
    ("order-protected", "protected_hold"),
])
def test_ineligible_cases_cannot_be_approved_or_executed(http, order_id, reason):
    case = open_case(http, order_id)
    assert case["status"] == "escalated" and case["approval"] is None
    assert {item["code"] for item in case["reasons"]} == {reason}
    assert http.post(f"/cases/{case['id']}/decision", json={"decision": "approve", "proposal_hash": "0" * 64}).status_code == 409
    assert http.post(f"/cases/{case['id']}/execute").status_code == 409


def test_unapproved_and_rejected_proposals_never_mutate(http, seeded_url):
    case = open_case(http)
    assert http.post(f"/cases/{case['id']}/execute").status_code == 409
    assert http.post("/wms/orders/order-ready/release", json=release_request(case).model_dump()).status_code == 409
    assert decide(http, case, "reject").json()["status"] == "rejected"
    assert http.post(f"/cases/{case['id']}/execute").status_code == 409
    assert decide(http, case).status_code == 409
    assert_not_released(seeded_url)


@pytest.mark.parametrize("stage", ["decision", "execution"])
def test_approval_expiry_is_persisted(http, seeded_url, clock, stage):
    case = approved_case(http) if stage == "execution" else open_case(http)
    clock["now"] = NOW + timedelta(minutes=10)
    response = http.post(f"/cases/{case['id']}/execute") if stage == "execution" else decide(http, case)
    assert response.status_code == 409
    view = http.get(f"/cases/{case['id']}").json()
    assert view["status"] == "escalated"
    assert view["failure"] == "approval_expired"
    assert view["approval"]["status"] == "expired"
    assert_not_released(seeded_url)


def test_approval_hash_and_actor_are_backend_enforced(http, seeded_url):
    case = open_case(http)
    response = http.post(f"/cases/{case['id']}/decision", json={"decision": "approve", "proposal_hash": "0" * 64})
    assert response.status_code == 409
    response = http.post(f"/cases/{case['id']}/decision", json={
        "decision": "approve", "proposal_hash": case["approval"]["proposal_hash"], "actor_id": "forged",
    })
    assert response.status_code == 422
    assert decide(http, case).json()["approval"]["decided_by"] == "alice"
    assert_not_released(seeded_url)


@pytest.mark.parametrize("statement", [
    "UPDATE order_items SET quantity = 3 WHERE tenant_id = 'tenant-demo' AND order_id = 'order-ready'",
    "UPDATE holds SET releasable = false WHERE tenant_id = 'tenant-demo' AND order_id = 'order-ready'",
    "UPDATE inventory_evidence SET available_to_order = 5 WHERE tenant_id = 'tenant-demo' AND order_id = 'order-ready'",
    "UPDATE carrier_pickups SET cutoff_at = cutoff_at - interval '10 minutes' WHERE tenant_id = 'tenant-demo' AND order_id = 'order-ready'",
    "DELETE FROM carrier_pickups WHERE tenant_id = 'tenant-demo' AND order_id = 'order-ready'",
    "INSERT INTO holds (tenant_id, order_id, id, source, kind, active, releasable, updated_at) VALUES ('tenant-demo', 'order-ready', 'new-hold', 'wms', 'administrative', true, true, now())",
    "UPDATE facilities SET warehouse_timezone = 'UTC' WHERE tenant_id = 'tenant-demo'",
])
def test_changed_source_state_invalidates_approval(http, seeded_url, statement):
    case = approved_case(http)
    with connect(seeded_url) as conn:
        conn.execute(statement)
    response = http.post(f"/cases/{case['id']}/execute")
    assert response.status_code == 409, response.text
    case = http.get(f"/cases/{case['id']}").json()
    assert case["status"] == "escalated" and case["failure"] == "approved_state_changed"
    assert case["approval"]["status"] == "invalidated"
    with connect(seeded_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM action_logs").fetchone()["n"] == 0


def test_cutoff_passes_without_source_edits(http, seeded_url, clock):
    case = approved_case(http)
    # Keep the approval unexpired to independently exercise pickup validation.
    with connect(seeded_url) as conn:
        conn.execute("UPDATE approvals SET expires_at = %s", (NOW + timedelta(hours=2),))
    clock["now"] = NOW + timedelta(hours=1)
    assert http.post(f"/cases/{case['id']}/execute").status_code == 409
    assert http.get(f"/cases/{case['id']}").json()["failure"] == "approved_state_changed"
    assert_not_released(seeded_url)


def test_expiry_during_revalidation_prevents_mutation(http, seeded_url):
    case = approved_case(http)
    times = iter((NOW, NOW + timedelta(minutes=10)))
    service = ReleaseService(seeded_url, lambda: next(times))
    with pytest.raises(WorkflowError, match="approval_expired"):
        service.release(Principal.model_validate(OPERATORS["op-demo"]), "order-ready", release_request(case))
    assert http.get(f"/cases/{case['id']}").json()["approval"]["status"] == "expired"
    assert_not_released(seeded_url)


def test_direct_mutation_cannot_substitute_approval_target_or_key(http, seeded_url):
    case = approved_case(http)
    request = release_request(case).model_dump()
    for field, value in (("approval_id", "invented"), ("idempotency_key", "another-key")):
        assert http.post("/wms/orders/order-ready/release", json={**request, field: value}).status_code == 409
    assert http.post("/wms/orders/order-protected/release", json=request).status_code == 409
    assert_not_released(seeded_url)


def test_proposal_tampering_is_detected_at_source(http, seeded_url):
    case = approved_case(http)
    proposal = case["proposal"]
    proposal["hold_id"] = "different-hold"
    with connect(seeded_url) as conn:
        conn.execute("UPDATE cases SET proposal = %s WHERE tenant_id = 'tenant-demo' AND id = %s", (Jsonb(proposal), case["id"]))
    response = http.post("/wms/orders/order-ready/release", json=release_request(case).model_dump())
    assert response.status_code == 409
    assert response.json()["detail"] == "proposal_changed"
    assert_not_released(seeded_url)


def test_approval_survives_a_new_app_instance(http, seeded_url, clock):
    case = approved_case(http)
    with TestClient(make_app(seeded_url, clock), headers={"Authorization": "Bearer op-demo"}) as restarted:
        assert restarted.get(f"/cases/{case['id']}").json()["approval"]["status"] == "approved"
        assert restarted.post(f"/cases/{case['id']}/execute").json()["status"] == "verifying"
        assert restarted.post(f"/cases/{case['id']}/verify").json()["status"] == "resolved"


def test_repeated_execution_and_verification_are_idempotent(http, seeded_url):
    case = approved_case(http)
    first = http.post(f"/cases/{case['id']}/execute").json()
    second = http.post(f"/cases/{case['id']}/execute").json()
    assert second["action"] == first["action"]
    # A source-level replay returns the original receipt even after expiry.
    response = http.post("/wms/orders/order-ready/release", json=release_request(case).model_dump())
    assert response.json() == first["action"]
    resolved = http.post(f"/cases/{case['id']}/verify").json()
    assert http.post(f"/cases/{case['id']}/verify").json() == resolved
    with connect(seeded_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM action_logs").fetchone()["n"] == 1


def test_concurrent_source_requests_execute_once(http, seeded_url):
    case = approved_case(http)
    actor = Principal.model_validate(OPERATORS["op-demo"])
    service = ReleaseService(seeded_url, lambda: NOW)
    with ThreadPoolExecutor(max_workers=2) as executor:
        receipts = list(executor.map(lambda _: service.release(actor, "order-ready", release_request(case)), range(2)))
    assert receipts[0] == receipts[1]
    with connect(seeded_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM action_logs").fetchone()["n"] == 1
        assert conn.execute("SELECT count(*) AS n FROM warehouse_events WHERE event_type = 'hold_released'").fetchone()["n"] == 1


def test_competing_cases_cannot_release_the_same_order_twice(http, seeded_url):
    cases = [approved_case(http), approved_case(http)]
    actor = Principal.model_validate(OPERATORS["op-demo"])
    service = ReleaseService(seeded_url, lambda: NOW)

    def execute(case):
        try:
            return service.release(actor, "order-ready", release_request(case))
        except WorkflowError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(execute, cases))
    errors = [result for result in results if isinstance(result, WorkflowError)]
    assert len(errors) == 1 and errors[0].code == "approved_state_changed"
    with connect(seeded_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM action_logs").fetchone()["n"] == 1


def test_order_lock_prevents_phantom_hold_insertion(seeded_url):
    def insert_hold():
        with connect(seeded_url) as conn:
            conn.execute("SET LOCAL lock_timeout = '100ms'")
            conn.execute("""
                INSERT INTO holds (tenant_id, order_id, id, source, kind, active, releasable, updated_at)
                VALUES ('tenant-demo', 'order-ready', 'racing-hold', 'wms', 'quality_control', true, false, now())
            """)

    with connect(seeded_url) as conn:
        conn.execute("SELECT id FROM orders WHERE tenant_id = 'tenant-demo' AND id = 'order-ready' FOR UPDATE")
        with ThreadPoolExecutor(max_workers=1) as executor:
            with pytest.raises(psycopg.errors.LockNotAvailable):
                executor.submit(insert_hold).result(timeout=3)


def test_mid_mutation_error_rolls_back_all_side_effects(http, seeded_url, clock):
    case = approved_case(http)
    with connect(seeded_url) as conn:
        conn.execute("""
            CREATE FUNCTION reject_action_log() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'Injected action-log failure' USING ERRCODE = '23514'; END;
            $$;
            CREATE TRIGGER injected_failure BEFORE INSERT ON action_logs
            FOR EACH ROW EXECUTE FUNCTION reject_action_log();
        """)
    response = http.post(f"/cases/{case['id']}/execute")
    assert response.status_code == 200
    assert response.json()["checkpoint"]["status"] == "retry_wait"
    assert_not_released(seeded_url)
    view = http.get(f"/cases/{case['id']}").json()
    assert view["status"] == "executing" and view["approval"]["status"] == "approved"
    assert [event["kind"] for event in view["events"]] == ["investigated", "approval_approved", "execution_requested", "retry_scheduled"]
    with connect(seeded_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM warehouse_events WHERE event_type = 'hold_released'").fetchone()["n"] == 0
        conn.execute("DROP TRIGGER injected_failure ON action_logs")
    clock["now"] += timedelta(seconds=1)
    assert http.post(f"/cases/{case['id']}/execute").json()["status"] == "verifying"


def test_verification_detects_post_action_changes(http, seeded_url):
    case = approved_case(http)
    assert http.post(f"/cases/{case['id']}/execute").status_code == 200
    with connect(seeded_url) as conn:
        conn.execute("UPDATE orders SET status = 'blocked' WHERE tenant_id = 'tenant-demo' AND id = 'order-ready'")
    response = http.post(f"/cases/{case['id']}/verify")
    assert response.status_code == 200
    view = response.json()
    assert view["status"] == "escalated" and view["failure"] == "verification_failed"
    assert view["verified_at"] is None
    assert view["verification"]["order"]["status"] == "blocked"


def test_failed_verification_read_cannot_resolve_case(http, app):
    case = approved_case(http)
    assert http.post(f"/cases/{case['id']}/execute").status_code == 200

    def unavailable():
        def fail(request):
            raise httpx.ReadTimeout("Injected read timeout", request=request)
        with httpx.Client(transport=httpx.MockTransport(fail), base_url="http://source") as client:
            yield SourceClient(client)
    app.dependency_overrides[get_source_client] = unavailable
    response = http.post(f"/cases/{case['id']}/verify")
    assert response.status_code == 200
    assert response.json()["checkpoint"]["status"] == "retry_wait"
    assert http.get(f"/cases/{case['id']}").json()["status"] == "verifying"


@pytest.mark.parametrize("fault", ["foreign_hold", "stale_observation"])
def test_verification_rejects_untrustworthy_evidence(http, app, fault):
    case = approved_case(http)
    assert http.post(f"/cases/{case['id']}/execute").status_code == 200
    data = SourceClient(http).get_snapshot("order-ready").model_dump(mode="json")
    if fault == "foreign_hold":
        data["holds"][0]["tenant_id"] = "tenant-other"
    else:
        data["order"]["observed_at"] = (NOW - timedelta(minutes=6)).isoformat()

    class UntrustworthySource:
        def get_snapshot(self, order_id):
            return OperationalSnapshot.model_validate(data)

    app.dependency_overrides[get_source_client] = lambda: UntrustworthySource()
    response = http.post(f"/cases/{case['id']}/verify")
    assert response.json()["status"] == "escalated"
    assert response.json()["verified_at"] is None


def test_roles_and_tenants_cannot_be_supplied_by_callers(http, seeded_url):
    case = approved_case(http)
    other = {"Authorization": "Bearer op-other"}
    for suffix in ("", "/execute", "/verify"):
        response = http.get(f"/cases/{case['id']}", headers=other) if not suffix else http.post(f"/cases/{case['id']}{suffix}", headers=other)
        assert response.status_code == 404
    assert http.post(f"/cases/{case['id']}/decision", headers=other, json={"decision": "approve", "proposal_hash": case["approval"]["proposal_hash"]}).status_code == 404
    assert http.post("/wms/orders/order-ready/release", headers=other, json=release_request(case).model_dump()).status_code == 404
    for token in ("source-only", "investigator"):
        headers = {"Authorization": f"Bearer {token}"}
        assert http.post(f"/cases/{case['id']}/execute", headers=headers).status_code == 403
        assert http.post("/wms/orders/order-ready/release", headers=headers, json=release_request(case).model_dump()).status_code == 403
        assert http.post(f"/cases/{case['id']}/decision", headers=headers, json={"decision": "approve", "proposal_hash": case["approval"]["proposal_hash"]}).status_code == 403
    assert http.post("/cases", json={"order_id": "order-ready", "tenant_id": "tenant-other"}).status_code == 422
    assert_not_released(seeded_url)


def test_investigator_can_investigate_but_not_approve(http):
    response = http.post("/cases", headers={"Authorization": "Bearer investigator"}, json={"order_id": "order-ready"})
    assert response.status_code == 201
    assert response.json()["created_by"] == "scout"


def test_versions_cannot_be_reset_and_collection_changes_are_recorded(seeded_url):
    with connect(seeded_url) as conn:
        before = conn.execute("SELECT version FROM orders WHERE tenant_id = 'tenant-demo' AND id = 'order-ready'").fetchone()["version"]
        hold = conn.execute("UPDATE holds SET version = 0 WHERE tenant_id = 'tenant-demo' AND order_id = 'order-ready' RETURNING version").fetchone()
        assert hold["version"] == 2
        after = conn.execute("SELECT version FROM orders WHERE tenant_id = 'tenant-demo' AND id = 'order-ready'").fetchone()["version"]
        assert after == before + 1
