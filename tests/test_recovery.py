"""Recovery uses durable checkpoints, real PostgreSQL, and HTTP source tools."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from dockflow.api import get_source_client
from dockflow.cases import WorkflowError
from dockflow.client import SourceClient
from dockflow.database import connect
from dockflow.recovery import RecoveryRunner
from dockflow.workflow import Workflow
from dockflow.workflow_models import Principal, ReleaseRequest
from test_workflow import OPERATORS, approved_case, clock, decide, http, make_app, open_case

pytestmark = pytest.mark.integration


@pytest.fixture
def app(seeded_url, clock):
    return make_app(seeded_url, clock, enable_faults=True)


def fault(http, operation, mode="unavailable", count=1, **kwargs):
    response = http.post("/simulator/faults", json={"order_id": "order-ready", "operation": operation, "mode": mode, "count": count}, **kwargs)
    assert response.status_code == 201, response.text
    return response.json()


def action_count(url):
    with connect(url) as conn:
        return conn.execute("SELECT count(*) AS n FROM action_logs").fetchone()["n"]


def test_timeout_after_commit_reconciles_without_duplicate_mutation(http, seeded_url):
    case = approved_case(http)
    fault(http, "release", "timeout_after_commit")
    response = http.post(f"/cases/{case['id']}/execute")
    assert response.status_code == 200, response.text
    view = response.json()
    assert view["status"] == "verifying" and view["checkpoint"]["stage"] == "verify"
    assert "execution_reconciled" in [event["kind"] for event in view["events"]]
    assert next(event for event in view["events"] if event["kind"] == "execution_reconciled")["detail"]["reason"] == "source_http_504"
    assert view["verified_at"] is None and action_count(seeded_url) == 1
    assert http.post(f"/cases/{case['id']}/resume").json()["status"] == "resolved"
    assert http.post(f"/cases/{case['id']}/execute").json()["status"] == "resolved"
    assert action_count(seeded_url) == 1


def test_timeout_before_mutation_waits_then_retries(http, seeded_url, clock):
    case = approved_case(http)
    fault(http, "release", "timeout_before")
    view = http.post(f"/cases/{case['id']}/execute").json()
    assert view["status"] == "executing" and view["checkpoint"]["status"] == "retry_wait"
    assert view["checkpoint"]["attempts"] == 1 and view["checkpoint"]["last_error"] == "source_http_504"
    assert action_count(seeded_url) == 0
    early = http.post(f"/cases/{case['id']}/resume").json()
    assert early["checkpoint"]["attempts"] == 1 and action_count(seeded_url) == 0
    clock["now"] += timedelta(seconds=1)
    assert http.post(f"/cases/{case['id']}/resume").json()["status"] == "verifying"
    assert http.post(f"/cases/{case['id']}/resume").json()["status"] == "resolved"
    assert action_count(seeded_url) == 1


def test_investigation_checkpoint_survives_failed_read_and_restart(http, seeded_url, clock):
    fault(http, "inventory")
    body = {"order_id": "order-ready", "request_id": "event-101"}
    initial = http.post("/cases", json=body).json()
    assert initial["status"] == "investigating" and initial["snapshot"] is None
    assert initial["checkpoint"]["status"] == "retry_wait"
    assert http.post("/cases", json=body).json()["id"] == initial["id"]
    clock["now"] += timedelta(seconds=1)
    with TestClient(make_app(seeded_url, clock, enable_faults=True), headers={"Authorization": "Bearer op-demo"}) as restarted:
        resumed = restarted.post("/cases", json=body).json()
        assert resumed["id"] == initial["id"] and resumed["status"] == "awaiting_approval"
        assert resumed["approval"]["status"] == "pending"
        assert restarted.post(f"/cases/{initial['id']}/resume").json()["approval"]["status"] == "pending"
    assert action_count(seeded_url) == 0


def test_duplicate_creation_never_advances_approved_execution(http, seeded_url):
    body = {"order_id": "order-ready", "request_id": "event-once"}
    first = http.post("/cases", json=body).json()
    assert decide(http, first).status_code == 200
    repeated = http.post("/cases", json=body).json()
    assert repeated["id"] == first["id"] and repeated["action"] is None
    assert action_count(seeded_url) == 0
    assert http.post("/cases", json={**body, "order_id": "order-conflict"}).status_code == 409
    with connect(seeded_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM cases").fetchone()["n"] == 1


def test_retries_are_bounded_and_backoff_is_persisted(http, seeded_url, clock):
    fault(http, "order", count=3)
    case = open_case(http)
    assert case["checkpoint"]["attempts"] == 1
    clock["now"] += timedelta(seconds=1)
    second = http.post(f"/cases/{case['id']}/resume").json()
    assert second["checkpoint"]["attempts"] == 2 and second["checkpoint"]["status"] == "retry_wait"
    clock["now"] += timedelta(seconds=1)
    assert http.post(f"/cases/{case['id']}/resume").json()["checkpoint"]["attempts"] == 2
    clock["now"] += timedelta(seconds=1)
    final = http.post(f"/cases/{case['id']}/resume").json()
    assert final["status"] == "escalated" and final["failure"] == "retry_exhausted"
    assert final["checkpoint"]["attempts"] == 3 and final["checkpoint"]["status"] == "failed"
    assert http.post(f"/cases/{case['id']}/resume").json() == final
    assert http.post("/recovery/run", json={}).json() == []
    assert action_count(seeded_url) == 0


def test_verification_retry_never_repeats_execution(http, seeded_url, clock):
    case = approved_case(http)
    assert http.post(f"/cases/{case['id']}/execute").json()["status"] == "verifying"
    fault(http, "order")
    view = http.post(f"/cases/{case['id']}/verify").json()
    assert view["checkpoint"]["stage"] == "verify" and view["checkpoint"]["status"] == "retry_wait"
    clock["now"] += timedelta(seconds=1)
    with TestClient(make_app(seeded_url, clock, enable_faults=True), headers={"Authorization": "Bearer op-demo"}) as restarted:
        assert restarted.post(f"/cases/{case['id']}/resume").json()["status"] == "resolved"
    assert action_count(seeded_url) == 1


def test_unavailable_receipt_lookup_blocks_mutation(http, seeded_url, clock):
    case = approved_case(http)
    fault(http, "receipt", count=2)
    view = http.post(f"/cases/{case['id']}/execute").json()
    assert view["checkpoint"]["status"] == "retry_wait"
    assert not any(event["kind"] == "execution_requested" for event in view["events"])
    assert action_count(seeded_url) == 0
    clock["now"] += timedelta(seconds=1)
    assert http.post(f"/cases/{case['id']}/resume").json()["status"] == "verifying"
    assert action_count(seeded_url) == 1


def test_failed_reconciliation_cannot_overwrite_committed_progress(http, seeded_url, app):
    case = approved_case(http)
    fault(http, "release", "timeout_after_commit")

    class UnavailableReceipt(SourceClient):
        calls = 0

        def get_release_receipt(self, order_id, case_id):
            self.calls += 1
            if self.calls > 1:
                raise httpx.ReadTimeout("Receipt lookup unavailable")
            return super().get_release_receipt(order_id, case_id)

    def sources():
        with TestClient(app, headers={"Authorization": "Bearer op-demo"}) as source_http:
            yield UnavailableReceipt(source_http)

    original = app.dependency_overrides[get_source_client]
    app.dependency_overrides[get_source_client] = sources
    view = http.post(f"/cases/{case['id']}/execute").json()
    assert view["status"] == "verifying" and view["checkpoint"]["stage"] == "verify"
    assert view["checkpoint"]["status"] == "ready" and action_count(seeded_url) == 1
    app.dependency_overrides[get_source_client] = original
    assert http.post(f"/cases/{case['id']}/resume").json()["status"] == "resolved"


def test_restart_reclaims_expired_lease_and_fences_old_worker(http, seeded_url, clock):
    case = approved_case(http)
    actor = Principal.model_validate(OPERATORS["op-demo"])
    workflow = Workflow(seeded_url, SourceClient(http), lambda: clock["now"])
    runner = RecoveryRunner(workflow)
    _, old_token = runner.claim(actor, case["id"], "execute")
    assert http.post(f"/cases/{case['id']}/resume").status_code == 409
    clock["now"] += timedelta(seconds=31)
    _, token = runner.claim(actor, case["id"], "execute")
    old_request = ReleaseRequest(case_id=case["id"], approval_id=case["approval"]["id"],
                                 idempotency_key=f"release:{case['id']}", lease_token=old_token)
    response = http.post("/wms/orders/order-ready/release", json=old_request.model_dump())
    assert response.status_code == 409 and response.json()["detail"] == "workflow_lease_lost"
    # A late failure from the old worker must not release the new lease.
    runner.failed(actor, case["id"], old_token, "source_timeout", True)
    with connect(seeded_url) as conn:
        row = conn.execute("SELECT lease_token, attempts FROM workflow_checkpoints WHERE case_id = %s", (case["id"],)).fetchone()
        assert row == {"lease_token": token, "attempts": 2}
    with pytest.raises(WorkflowError, match="workflow_lease_lost"):
        workflow.execute(actor, case["id"], old_token)
    assert workflow.execute(actor, case["id"], token).status == "verifying"
    assert http.post(f"/cases/{case['id']}/resume").json()["status"] == "resolved"
    assert action_count(seeded_url) == 1


def test_concurrent_workers_cannot_claim_the_same_stage(http, seeded_url, clock):
    case = approved_case(http)
    actor = Principal.model_validate(OPERATORS["op-demo"])
    runner = RecoveryRunner(Workflow(seeded_url, SourceClient(http), lambda: clock["now"]))

    def claim(_):
        try:
            return runner.claim(actor, case["id"], "execute")[1]
        except WorkflowError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(claim, range(2)))
    assert results.count("case_busy") == 1
    assert action_count(seeded_url) == 0


def test_expired_crashes_still_obey_retry_limit(http, seeded_url, clock):
    case = approved_case(http)
    actor = Principal.model_validate(OPERATORS["op-demo"])
    runner = RecoveryRunner(Workflow(seeded_url, SourceClient(http), lambda: clock["now"]))
    for _ in range(3):
        assert runner.claim(actor, case["id"], "execute")[1]
        clock["now"] += timedelta(seconds=31)
    view, token = runner.claim(actor, case["id"], "execute")
    assert token is None and view.status == "escalated" and view.failure == "retry_exhausted"
    assert action_count(seeded_url) == 0


def test_recovery_batch_runs_due_work_without_approving_pending_cases(http, seeded_url):
    pending = open_case(http)
    approved = approved_case(http)
    response = http.post("/recovery/run", json={"limit": 10})
    assert response.status_code == 200
    assert [case["id"] for case in response.json()] == [approved["id"]]
    assert response.json()[0]["status"] == "verifying"
    second = http.post("/recovery/run", json={}).json()
    assert second[0]["status"] == "resolved"
    assert http.get(f"/cases/{pending['id']}").json()["approval"]["status"] == "pending"
    assert action_count(seeded_url) == 1


def test_batch_continues_after_expired_approval(http, seeded_url, clock):
    expired = approved_case(http)
    valid = approved_case(http)
    with connect(seeded_url) as conn:
        conn.execute("UPDATE approvals SET expires_at = %s WHERE case_id = %s", (clock["now"], expired["id"]))
    response = http.post("/recovery/run", json={}).json()
    assert {case["status"] for case in response} == {"escalated", "verifying"}
    assert http.get(f"/cases/{valid['id']}").json()["action"] is not None
    assert action_count(seeded_url) == 1


def test_concurrent_duplicate_event_creates_one_case(http, seeded_url):
    body = {"order_id": "order-ready", "request_id": "concurrent-event"}
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda _: http.post("/cases", json=body), range(2)))
    assert all(response.status_code == 201 for response in responses)
    assert len({response.json()["id"] for response in responses}) == 1
    with connect(seeded_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM cases").fetchone()["n"] == 1
        assert conn.execute("SELECT count(*) AS n FROM approvals").fetchone()["n"] == 1


def test_duplicate_delivery_racing_with_finished_investigation(http, seeded_url, monkeypatch):
    original = RecoveryRunner.claim
    finished = False

    def finish_in_another_worker(runner, principal, case_id, requested=None):
        nonlocal finished
        if requested == "investigate" and not finished:
            finished = True
            RecoveryRunner(runner.workflow).run(principal, case_id, "investigate")
        return original(runner, principal, case_id, requested)

    monkeypatch.setattr(RecoveryRunner, "claim", finish_in_another_worker)
    response = http.post("/cases", json={"order_id": "order-ready", "request_id": "finishing-event"})
    assert response.status_code == 201
    assert response.json()["status"] == "awaiting_approval"
    with connect(seeded_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM approvals").fetchone()["n"] == 1


def test_crash_mid_investigation_can_resume_after_lease_expiry(http, seeded_url, clock):
    class ProcessExit(BaseException):
        pass

    class CrashedSource:
        def get_snapshot(self, order_id):
            raise ProcessExit()

    actor = Principal.model_validate(OPERATORS["op-demo"])
    workflow = Workflow(seeded_url, CrashedSource(), lambda: clock["now"])
    case_id = workflow.start(actor, "order-ready", "crash-during-read")
    with pytest.raises(ProcessExit):
        RecoveryRunner(workflow).run(actor, case_id)
    view = http.get(f"/cases/{case_id}").json()
    assert view["status"] == "investigating" and view["snapshot"] is None
    assert view["checkpoint"]["status"] == "running"
    assert "lease_token" not in view["checkpoint"]
    clock["now"] += timedelta(seconds=31)
    resumed = http.post(f"/cases/{case_id}/resume").json()
    assert resumed["status"] == "awaiting_approval" and resumed["approval"]["status"] == "pending"
    assert action_count(seeded_url) == 0


def test_recovery_and_faults_are_tenant_scoped_and_authorized(http, seeded_url, clock):
    case = approved_case(http)
    other = {"Authorization": "Bearer op-other"}
    assert http.post(f"/cases/{case['id']}/resume", headers=other).status_code == 404
    assert http.post("/recovery/run", json={}, headers=other).json() == []
    for token in ("investigator", "source-only"):
        headers = {"Authorization": f"Bearer {token}"}
        assert http.post("/recovery/run", json={}, headers=headers).status_code == 403
        assert http.post("/simulator/faults", headers=headers, json={"order_id": "order-ready", "operation": "release", "mode": "unavailable"}).status_code == 403
    # An identical order ID in the other tenant cannot affect this tenant.
    fault(http, "release", headers=other)
    assert http.post(f"/cases/{case['id']}/execute").json()["status"] == "verifying"
    with TestClient(make_app(seeded_url, clock), headers={"Authorization": "Bearer op-demo"}) as disabled:
        assert disabled.post("/simulator/faults", json={"order_id": "order-ready", "operation": "release", "mode": "unavailable"}).status_code == 404


@pytest.mark.parametrize("body", [
    {"order_id": "order-ready", "operation": "order", "mode": "timeout_after_commit"},
    {"order_id": "order-ready", "operation": "release", "mode": "unavailable", "count": 4},
    {"order_id": "order-ready", "operation": "release", "mode": "unavailable", "tenant_id": "tenant-other"},
])
def test_invalid_fault_plans_are_rejected(http, body):
    assert http.post("/simulator/faults", json=body).status_code == 422


def test_transport_timeout_retains_investigation_for_retry(http, app, clock):
    original = app.dependency_overrides[get_source_client]

    def offline():
        def fail(request):
            raise httpx.ReadTimeout("Synthetic timeout", request=request)
        with httpx.Client(transport=httpx.MockTransport(fail), base_url="http://source") as client:
            yield SourceClient(client)

    app.dependency_overrides[get_source_client] = offline
    case = open_case(http)
    assert case["status"] == "investigating" and case["checkpoint"]["last_error"] == "source_timeout"
    app.dependency_overrides[get_source_client] = original
    clock["now"] += timedelta(seconds=1)
    assert http.post(f"/cases/{case['id']}/resume").json()["status"] == "awaiting_approval"
