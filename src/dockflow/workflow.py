"""Deterministic investigate → approve → execute → verify orchestration."""

from datetime import timedelta
from uuid import uuid4

from psycopg.types.json import Jsonb

from dockflow.cases import WorkflowError, invalidate, lock_case, proposal_hash, read_case, record_event
from dockflow.client import SourceClient
from dockflow.database import connect
from dockflow.domain import Eligible, ReleaseProposal
from dockflow.eligibility import evaluate_release
from dockflow.workflow_models import ApprovalDecision, CaseView, Principal, ReleaseRequest


class Workflow:
    def __init__(self, database_url: str, sources: SourceClient | None, clock):
        self.database_url = database_url
        self.sources = sources
        self.clock = clock

    def get(self, principal: Principal, case_id: str) -> CaseView:
        with connect(self.database_url) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            return read_case(conn, principal.tenant_id, case_id)

    def investigate(self, principal: Principal, order_id: str) -> CaseView:
        snapshot = self.sources.get_snapshot(order_id)
        if snapshot.order.tenant_id != principal.tenant_id:
            raise WorkflowError("source_scope_mismatch", 502)
        now = self.clock()
        decision = evaluate_release(snapshot, now=now)
        eligible = isinstance(decision, Eligible)
        case_id = str(uuid4())
        with connect(self.database_url) as conn:
            conn.execute("""
                INSERT INTO cases (tenant_id, id, order_id, status, snapshot, proposal, reasons, created_by, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (principal.tenant_id, case_id, order_id, "awaiting_approval" if eligible else "escalated",
                  Jsonb(snapshot.model_dump(mode="json")),
                  Jsonb(decision.proposal.model_dump(mode="json")) if eligible else None,
                  Jsonb([] if eligible else [reason.model_dump(mode="json") for reason in decision.reasons]),
                  principal.actor_id, now, now))
            if eligible:
                conn.execute("""
                    INSERT INTO approvals (tenant_id, id, case_id, proposal_hash, status, expires_at)
                    VALUES (%s, %s, %s, %s, 'pending', %s)
                """, (principal.tenant_id, str(uuid4()), case_id, proposal_hash(decision.proposal), now + timedelta(minutes=10)))
            record_event(conn, principal, case_id, "investigated", now, {"decision": decision.decision})
            return read_case(conn, principal.tenant_id, case_id)

    def decide(self, principal: Principal, case_id: str, request: ApprovalDecision) -> CaseView:
        if principal.role != "operator":
            raise WorkflowError("operator_permission_required", 403)
        error = None
        with connect(self.database_url) as conn:
            case = lock_case(conn, principal.tenant_id, case_id)
            approval = conn.execute("SELECT * FROM approvals WHERE tenant_id = %s AND case_id = %s FOR UPDATE",
                                    (principal.tenant_id, case_id)).fetchone()
            if approval is None or case["proposal"] is None:
                raise WorkflowError("no_approvable_proposal")
            if request.proposal_hash != approval["proposal_hash"]:
                raise WorkflowError("proposal_hash_mismatch")
            if proposal_hash(ReleaseProposal.model_validate(case["proposal"])) != approval["proposal_hash"]:
                raise WorkflowError("proposal_changed")
            target = "approved" if request.decision == "approve" else "rejected"
            if approval["status"] != "pending":
                if approval["status"] == target and approval["decided_by"] == principal.actor_id:
                    return read_case(conn, principal.tenant_id, case_id)
                raise WorkflowError("approval_already_decided")
            if case["status"] != "awaiting_approval":
                raise WorkflowError("invalid_case_state")
            now = self.clock()
            if now >= approval["expires_at"]:
                invalidate(conn, principal, case_id, now, "approval_expired", "expired")
                error = WorkflowError("approval_expired")
            else:
                conn.execute("""
                    UPDATE approvals SET status = %s, decided_by = %s, decided_at = %s
                    WHERE tenant_id = %s AND case_id = %s
                """, (target, principal.actor_id, now, principal.tenant_id, case_id))
                conn.execute("""
                    UPDATE cases SET status = %s, updated_at = %s WHERE tenant_id = %s AND id = %s
                """, ("rejected" if target == "rejected" else "awaiting_approval", now, principal.tenant_id, case_id))
                record_event(conn, principal, case_id, f"approval_{target}", now)
            result = read_case(conn, principal.tenant_id, case_id)
        if error:
            raise error
        return result

    def execute(self, principal: Principal, case_id: str) -> CaseView:
        if principal.role != "operator":
            raise WorkflowError("operator_permission_required", 403)
        with connect(self.database_url) as conn:
            case = lock_case(conn, principal.tenant_id, case_id)
            view = read_case(conn, principal.tenant_id, case_id)
            if view.action:
                return view
            if case["status"] != "awaiting_approval" or view.approval is None or view.approval.status != "approved":
                raise WorkflowError("approved_proposal_required")
            record_event(conn, principal, case_id, "execution_requested", self.clock())
        # Commit the attempt before crossing the HTTP mutation boundary. Never
        # hold a case lock while the source service needs that same lock.
        self.sources.release_order(view.order_id, ReleaseRequest(
            case_id=case_id, approval_id=view.approval.id, idempotency_key=f"release:{case_id}",
        ))
        return self.get(principal, case_id)

    def verify(self, principal: Principal, case_id: str) -> CaseView:
        initial = self.get(principal, case_id)
        if initial.status == "resolved":
            return initial
        if initial.status != "verifying" or initial.action is None:
            raise WorkflowError("successful_action_required")
        snapshot = self.sources.get_snapshot(initial.order_id)
        receipt = initial.action
        matches = (
            snapshot.order.tenant_id == principal.tenant_id and snapshot.order.status == "released"
            and snapshot.order.version == receipt.order_version
            and all(record.tenant_id == principal.tenant_id
                    and getattr(record, "order_id", initial.order_id) == initial.order_id
                    and getattr(record, "facility_id", snapshot.order.facility_id) == snapshot.order.facility_id
                    for _, record in snapshot.records())
            and not any(hold.active for hold in snapshot.holds)
            and any(hold.id == receipt.hold_id and hold.source == receipt.hold_source
                    and hold.version == receipt.hold_version and not hold.active for hold in snapshot.holds)
        )
        with connect(self.database_url) as conn:
            case = lock_case(conn, principal.tenant_id, case_id)
            if case["status"] == "resolved":
                return read_case(conn, principal.tenant_id, case_id)
            if case["status"] != "verifying":
                raise WorkflowError("invalid_case_state")
            current = conn.execute("SELECT version FROM orders WHERE tenant_id = %s AND id = %s FOR UPDATE",
                                   (principal.tenant_id, initial.order_id)).fetchone()
            matches = matches and current["version"] == receipt.order_version
            now = self.clock()
            matches = matches and all(timedelta(0) <= now - record.observed_at <= timedelta(minutes=5)
                                      for _, record in snapshot.records())
            conn.execute("""
                UPDATE cases SET status = %s, verification = %s, verified_by = %s, verified_at = %s,
                    failure = %s, updated_at = %s WHERE tenant_id = %s AND id = %s
            """, ("resolved" if matches else "escalated", Jsonb(snapshot.model_dump(mode="json")),
                  principal.actor_id if matches else None, now if matches else None,
                  None if matches else "verification_failed", now, principal.tenant_id, case_id))
            record_event(conn, principal, case_id, "verification_succeeded" if matches else "verification_failed", now)
            return read_case(conn, principal.tenant_id, case_id)
