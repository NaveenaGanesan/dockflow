"""Small transaction helpers shared by the workflow and mutation boundary."""

import json
from datetime import datetime, timezone
from hashlib import sha256

from psycopg.types.json import Jsonb

from dockflow.domain import OperationalSnapshot, ReleaseProposal
from dockflow.workflow_models import CaseView, Principal


class WorkflowError(Exception):
    def __init__(self, code: str, status: int = 409):
        self.code = code
        self.status = status
        super().__init__(code)


def proposal_hash(proposal: ReleaseProposal) -> str:
    return sha256(json.dumps(proposal.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def snapshot_fingerprint(snapshot: OperationalSnapshot) -> str:
    def normalize(value):
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc).isoformat()
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items() if key != "observed_at"}
        if isinstance(value, (list, tuple)):
            return [normalize(item) for item in value]
        return value
    data = normalize(snapshot.model_dump())
    for key in ("holds", "inventory"):
        data[key].sort(key=lambda item: (item["source"], item["id"]))
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def lock_case(conn, tenant_id: str, case_id: str) -> dict:
    conn.execute("SET LOCAL lock_timeout = '5s'")
    row = conn.execute("SELECT * FROM cases WHERE tenant_id = %s AND id = %s FOR UPDATE", (tenant_id, case_id)).fetchone()
    if row is None:
        raise WorkflowError("case_not_found", 404)
    return row


def record_event(conn, principal: Principal, case_id: str, kind: str, now: datetime, detail: dict | None = None):
    conn.execute("""
        INSERT INTO case_events (tenant_id, case_id, actor_id, kind, occurred_at, detail)
        VALUES (%s, %s, %s, %s, %s, %s)
    """, (principal.tenant_id, case_id, principal.actor_id, kind, now, Jsonb(detail or {})))


def invalidate(conn, principal: Principal, case_id: str, now: datetime, code: str, approval_status="invalidated"):
    conn.execute("UPDATE cases SET status = 'escalated', failure = %s, updated_at = %s WHERE tenant_id = %s AND id = %s",
                 (code, now, principal.tenant_id, case_id))
    conn.execute("UPDATE approvals SET status = %s WHERE tenant_id = %s AND case_id = %s",
                 (approval_status, principal.tenant_id, case_id))
    record_event(conn, principal, case_id, "approval_invalidated", now, {"reason": code})
    advance_checkpoint(conn, principal.tenant_id, case_id, "done", "failed", now, code)


def advance_checkpoint(conn, tenant_id, case_id, stage, status, now, error=None):
    conn.execute("""
        UPDATE workflow_checkpoints SET stage = %s, status = %s, attempts = 0,
            next_attempt_at = NULL, lease_token = NULL, lease_expires_at = NULL,
            last_error = %s, updated_at = %s WHERE tenant_id = %s AND case_id = %s
    """, (stage, status, error, now, tenant_id, case_id))


def read_case(conn, tenant_id: str, case_id: str) -> CaseView:
    # Callers use a consistent transaction (or already hold this case's lock).
    case = conn.execute("SELECT * FROM cases WHERE tenant_id = %s AND id = %s", (tenant_id, case_id)).fetchone()
    if case is None:
        raise WorkflowError("case_not_found", 404)
    approval = conn.execute("""
        SELECT id, proposal_hash, status, expires_at, decided_by, decided_at
        FROM approvals WHERE tenant_id = %s AND case_id = %s
    """, (tenant_id, case_id)).fetchone()
    action = conn.execute("SELECT receipt FROM action_logs WHERE tenant_id = %s AND case_id = %s", (tenant_id, case_id)).fetchone()
    events = conn.execute("""
        SELECT sequence, actor_id, kind, occurred_at, detail FROM case_events
        WHERE tenant_id = %s AND case_id = %s ORDER BY sequence
    """, (tenant_id, case_id)).fetchall()
    checkpoint = conn.execute("""
        SELECT stage, status, attempts, max_attempts, next_attempt_at, lease_expires_at, last_error, updated_at
        FROM workflow_checkpoints WHERE tenant_id = %s AND case_id = %s
    """, (tenant_id, case_id)).fetchone()
    return CaseView.model_validate({**case, "approval": approval, "action": action["receipt"] if action else None,
                                    "events": events, "checkpoint": checkpoint})
