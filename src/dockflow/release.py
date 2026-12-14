"""The simulated source system's atomic, approval-enforcing mutation boundary."""

from uuid import uuid4

from psycopg.types.json import Jsonb

from dockflow.cases import WorkflowError, advance_checkpoint, invalidate, lock_case, proposal_hash, record_event, snapshot_fingerprint
from dockflow.database import connect
from dockflow.domain import Eligible, OperationalSnapshot, ReleaseProposal
from dockflow.eligibility import evaluate_release
from dockflow.sources import SourceReader
from dockflow.workflow_models import ActionReceipt, Principal, ReleaseRequest


class ReleaseService:
    def __init__(self, database_url: str, clock):
        self.database_url = database_url
        self.clock = clock
        self.reader = SourceReader(database_url)

    def release(self, principal: Principal, order_id: str, request: ReleaseRequest) -> ActionReceipt:
        if principal.role != "operator":
            raise WorkflowError("operator_permission_required", 403)
        tenant = principal.tenant_id
        error = None
        receipt = None
        with connect(self.database_url) as conn:
            conn.execute("SET LOCAL lock_timeout = '5s'")
            case = lock_case(conn, tenant, request.case_id)
            if case["order_id"] != order_id:
                raise WorkflowError("action_target_mismatch")
            if request.idempotency_key != f"release:{case['id']}":
                raise WorkflowError("idempotency_key_mismatch")
            approval = conn.execute("SELECT * FROM approvals WHERE tenant_id = %s AND case_id = %s FOR UPDATE",
                                    (tenant, case["id"])).fetchone()
            if approval is None or approval["id"] != request.approval_id:
                raise WorkflowError("approval_mismatch")
            existing = conn.execute("SELECT receipt FROM action_logs WHERE tenant_id = %s AND idempotency_key = %s",
                                    (tenant, request.idempotency_key)).fetchone()
            if existing:
                return ActionReceipt.model_validate(existing["receipt"])
            if case["status"] not in ("awaiting_approval", "executing") or approval["status"] != "approved":
                raise WorkflowError("approved_proposal_required")
            if request.lease_token:
                self.check_lease(conn, tenant, case["id"], request.lease_token)
            # All source child writes also acquire this parent lock via triggers.
            locked_order = conn.execute("SELECT version FROM orders WHERE tenant_id = %s AND id = %s FOR UPDATE", (tenant, order_id)).fetchone()
            now = self.clock()
            proposal = ReleaseProposal.model_validate(case["proposal"])
            original = OperationalSnapshot.model_validate(case["snapshot"])
            if now >= approval["expires_at"]:
                invalidate(conn, principal, case["id"], now, "approval_expired", "expired")
                error = WorkflowError("approval_expired")
            elif proposal_hash(proposal) != approval["proposal_hash"]:
                invalidate(conn, principal, case["id"], now, "proposal_changed")
                error = WorkflowError("proposal_changed")
            elif locked_order["version"] != original.order.version:
                invalidate(conn, principal, case["id"], now, "approved_state_changed")
                error = WorkflowError("approved_state_changed")
            else:
                warehouse = self.reader.read_in_transaction(conn, "warehouse", tenant, order_id, now)
                current = OperationalSnapshot(
                    order=self.reader.read_in_transaction(conn, "order", tenant, order_id, now),
                    holds=warehouse.holds,
                    inventory=self.reader.read_in_transaction(conn, "inventory", tenant, order_id, now).inventory,
                    pickup=self.reader.read_in_transaction(conn, "pickup", tenant, order_id, now),
                )
                # Revalidation itself may take time. Check expiry and deadlines
                # again immediately before committing to the mutation.
                now = self.clock()
                decision = evaluate_release(current, now=now)
                if now >= approval["expires_at"]:
                    invalidate(conn, principal, case["id"], now, "approval_expired", "expired")
                    error = WorkflowError("approval_expired")
                elif (not isinstance(decision, Eligible)
                        or snapshot_fingerprint(current) != snapshot_fingerprint(original)
                        or proposal.tenant_id != tenant or proposal.order_id != order_id
                        or proposal.hold_id != decision.proposal.hold_id
                        or proposal.expected_versions != decision.proposal.expected_versions):
                    invalidate(conn, principal, case["id"], now, "approved_state_changed")
                    error = WorkflowError("approved_state_changed")
                else:
                    if request.lease_token:
                        self.check_lease(conn, tenant, case["id"], request.lease_token)
                    hold = next(hold for hold in current.holds if hold.active)
                    changed = conn.execute("""
                        UPDATE holds SET active = false
                        WHERE tenant_id = %s AND order_id = %s AND source = %s AND id = %s AND version = %s
                        RETURNING version
                    """, (tenant, order_id, hold.source, hold.id, hold.version)).fetchone()
                    if changed is None:
                        raise WorkflowError("approved_state_changed")
                    action_id = str(uuid4())
                    conn.execute("""
                        INSERT INTO warehouse_events
                            (tenant_id, order_id, id, source, event_type, detail, occurred_at, updated_at)
                        VALUES (%s, %s, %s, 'wms', 'hold_released', %s, %s, %s)
                    """, (tenant, order_id, action_id, f"Approved administrative release: {hold.id}", now, now))
                    order = conn.execute("""
                        UPDATE orders SET status = 'released' WHERE tenant_id = %s AND id = %s RETURNING version
                    """, (tenant, order_id)).fetchone()
                    receipt = ActionReceipt(
                        id=action_id, tenant_id=tenant, case_id=case["id"], order_id=order_id,
                        approval_id=approval["id"], idempotency_key=request.idempotency_key,
                        executed_by=principal.actor_id, executed_at=now, order_version=order["version"],
                        hold_id=hold.id, hold_source=hold.source, hold_version=changed["version"],
                    )
                    conn.execute("""
                        INSERT INTO action_logs (tenant_id, id, case_id, order_id, approval_id, idempotency_key, receipt)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """, (tenant, action_id, case["id"], order_id, approval["id"], request.idempotency_key,
                          Jsonb(receipt.model_dump(mode="json"))))
                    conn.execute("UPDATE approvals SET status = 'consumed' WHERE tenant_id = %s AND id = %s", (tenant, approval["id"]))
                    conn.execute("UPDATE cases SET status = 'verifying', updated_at = %s WHERE tenant_id = %s AND id = %s", (now, tenant, case["id"]))
                    record_event(conn, principal, case["id"], "mutation_succeeded", now, {"action_id": action_id})
                    advance_checkpoint(conn, tenant, case["id"], "verify", "ready", now)
        # Invalidation is committed before reporting failure to the caller.
        if error:
            raise error
        assert receipt is not None
        return receipt

    def check_lease(self, conn, tenant, case_id, token):
        row = conn.execute("SELECT * FROM workflow_checkpoints WHERE tenant_id = %s AND case_id = %s FOR UPDATE", (tenant, case_id)).fetchone()
        if (row["stage"] != "execute" or row["status"] != "running" or row["lease_token"] != token
                or self.clock() >= row["lease_expires_at"]):
            raise WorkflowError("workflow_lease_lost")

    def receipt(self, principal, order_id, case_id):
        if principal.role != "operator":
            raise WorkflowError("operator_permission_required", 403)
        with connect(self.database_url) as conn:
            row = conn.execute("SELECT receipt FROM action_logs WHERE tenant_id = %s AND order_id = %s AND case_id = %s",
                               (principal.tenant_id, order_id, case_id)).fetchone()
        return ActionReceipt.model_validate(row["receipt"]) if row else None
