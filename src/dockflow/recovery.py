"""Leased, bounded workflow execution with persisted backoff and reconciliation."""

from datetime import timedelta
from uuid import uuid4

import httpx
import psycopg

from dockflow.cases import WorkflowError, lock_case, read_case, record_event
from dockflow.database import connect


class RecoveryRunner:
    LEASE_DURATION = timedelta(seconds=30)

    def __init__(self, workflow):
        self.workflow = workflow
        self.url = workflow.database_url
        self.clock = workflow.clock

    def claim(self, principal, case_id, requested=None):
        with connect(self.url) as conn:
            lock_case(conn, principal.tenant_id, case_id)
            view = read_case(conn, principal.tenant_id, case_id)
            stage = view.checkpoint.stage
            if requested == "execute" and principal.role != "operator":
                raise WorkflowError("operator_permission_required", 403)
            if requested == "execute" and view.action:
                return view, None
            if requested == "verify" and view.status == "resolved":
                return view, None
            if requested and requested != stage:
                raise WorkflowError("invalid_case_state")
            if stage == "execute" and principal.role != "operator":
                raise WorkflowError("operator_permission_required", 403)
            if stage == "execute" and (view.approval is None or view.approval.status != "approved"):
                raise WorkflowError("approved_proposal_required")
            row = conn.execute("SELECT * FROM workflow_checkpoints WHERE tenant_id = %s AND case_id = %s FOR UPDATE",
                               (principal.tenant_id, case_id)).fetchone()
            now = self.clock()
            if row["status"] in ("blocked", "complete", "failed"):
                if requested:
                    raise WorkflowError("checkpoint_not_runnable")
                return view, None
            if row["status"] == "running" and now < row["lease_expires_at"]:
                raise WorkflowError("case_busy")
            if row["status"] == "retry_wait" and now < row["next_attempt_at"]:
                return view, None
            if row["attempts"] >= row["max_attempts"]:
                self._stop(conn, principal, case_id, now, "retry_exhausted")
                return read_case(conn, principal.tenant_id, case_id), None
            token = str(uuid4())
            if row["status"] == "running":
                record_event(conn, principal, case_id, "expired_lease_reclaimed", now, {"stage": stage})
            conn.execute("""
                UPDATE workflow_checkpoints SET status = 'running', attempts = attempts + 1,
                    next_attempt_at = NULL, lease_token = %s, lease_expires_at = %s, updated_at = %s
                WHERE tenant_id = %s AND case_id = %s
            """, (token, now + self.LEASE_DURATION, now, principal.tenant_id, case_id))
            if stage == "execute":
                conn.execute("UPDATE cases SET status = 'executing', updated_at = %s WHERE tenant_id = %s AND id = %s",
                             (now, principal.tenant_id, case_id))
            return read_case(conn, principal.tenant_id, case_id), token

    def _stop(self, conn, principal, case_id, now, error):
        conn.execute("""
            UPDATE workflow_checkpoints SET status = 'failed', last_error = %s, next_attempt_at = NULL,
                lease_token = NULL, lease_expires_at = NULL, updated_at = %s WHERE tenant_id = %s AND case_id = %s
        """, (error, now, principal.tenant_id, case_id))
        conn.execute("UPDATE cases SET status = 'escalated', failure = %s, updated_at = %s WHERE tenant_id = %s AND id = %s",
                     (error, now, principal.tenant_id, case_id))
        conn.execute("""
            UPDATE approvals SET status = 'invalidated'
            WHERE tenant_id = %s AND case_id = %s AND status IN ('pending', 'approved')
        """, (principal.tenant_id, case_id))
        record_event(conn, principal, case_id, "recovery_stopped", now, {"reason": error})

    def failed(self, principal, case_id, token, code, retryable):
        with connect(self.url) as conn:
            lock_case(conn, principal.tenant_id, case_id)
            row = conn.execute("SELECT * FROM workflow_checkpoints WHERE tenant_id = %s AND case_id = %s FOR UPDATE",
                               (principal.tenant_id, case_id)).fetchone()
            # The source may already have committed and advanced the stage, or
            # another worker may hold a newer lease. Never overwrite that work.
            if row["lease_token"] != token:
                return read_case(conn, principal.tenant_id, case_id)
            now = self.clock()
            if retryable and row["attempts"] < row["max_attempts"]:
                delay = timedelta(seconds=min(30, 2 ** (row["attempts"] - 1)))
                conn.execute("""
                    UPDATE workflow_checkpoints SET status = 'retry_wait', last_error = %s,
                        next_attempt_at = %s, lease_token = NULL, lease_expires_at = NULL, updated_at = %s
                    WHERE tenant_id = %s AND case_id = %s
                """, (code, now + delay, now, principal.tenant_id, case_id))
                record_event(conn, principal, case_id, "retry_scheduled", now, {"stage": row["stage"], "error": code})
            else:
                self._stop(conn, principal, case_id, now, "retry_exhausted" if retryable else code)
            return read_case(conn, principal.tenant_id, case_id)

    @staticmethod
    def classify(exc):
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            return f"source_http_{status}", status in (408, 429, 500, 502, 503, 504)
        if isinstance(exc, httpx.TimeoutException):
            return "source_timeout", True
        if isinstance(exc, httpx.TransportError):
            return "source_transport_error", True
        if isinstance(exc, httpx.HTTPError):
            return "invalid_source_response", False
        if isinstance(exc, WorkflowError):
            return exc.code, exc.code == "workflow_lease_lost"
        if isinstance(exc, ValueError):
            return "invalid_source_response", False
        return "database_transient_error", exc.sqlstate is None or exc.sqlstate[:2] in ("08", "40") or exc.sqlstate == "55P03"

    def run(self, principal, case_id, requested=None):
        view, token = self.claim(principal, case_id, requested)
        if token is None:
            return view
        stage = view.checkpoint.stage
        try:
            if stage == "investigate":
                return self.workflow.investigate(principal, case_id, token)
            if stage == "verify":
                return self.workflow.verify(principal, case_id, token)
            if stage == "execute":
                # Query authoritative source receipts before EVERY dispatch,
                # including after a process restart or an ambiguous timeout.
                receipt = self.workflow.sources.get_release_receipt(view.order_id, case_id)
                if receipt:
                    return self.workflow.reconcile(principal, case_id, receipt)
                return self.workflow.execute(principal, case_id, token)
            raise WorkflowError("invalid_checkpoint_stage")
        except (httpx.HTTPError, WorkflowError, ValueError, psycopg.Error) as exc:
            if stage == "execute" and isinstance(exc, httpx.HTTPError):
                try:
                    receipt = self.workflow.sources.get_release_receipt(view.order_id, case_id)
                    if receipt:
                        return self.workflow.reconcile(principal, case_id, receipt, reason=self.classify(exc)[0])
                except (httpx.HTTPError, WorkflowError, ValueError):
                    # Failed reconciliation never authorizes another mutation.
                    pass
            code, retryable = self.classify(exc)
            result = self.failed(principal, case_id, token, code, retryable)
            if isinstance(exc, WorkflowError) and not retryable:
                raise
            if isinstance(exc, httpx.HTTPStatusError) and not retryable:
                raise WorkflowError(code, 409 if exc.response.status_code == 409 else 502) from None
            return result

    def recover_due(self, principal, limit=10):
        if principal.role != "operator":
            raise WorkflowError("operator_permission_required", 403)
        now = self.clock()
        with connect(self.url) as conn:
            rows = conn.execute("""
                SELECT case_id FROM workflow_checkpoints WHERE tenant_id = %s AND (
                    status = 'ready' OR (status = 'retry_wait' AND next_attempt_at <= %s)
                    OR (status = 'running' AND lease_expires_at <= %s))
                ORDER BY updated_at, case_id LIMIT %s
            """, (principal.tenant_id, now, now, limit)).fetchall()
        results = []
        for row in rows:
            try:
                results.append(self.run(principal, row["case_id"]))
            except WorkflowError as exc:
                if exc.code == "case_busy":
                    continue
                # A terminal error for one case must not prevent recovery of
                # other due cases in this tenant. Its durable state is returned.
                results.append(self.workflow.get(principal, row["case_id"]))
        return results
