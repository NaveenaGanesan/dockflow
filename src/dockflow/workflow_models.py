"""Approval, action receipt, and persisted case contracts."""

from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, NonNegativeInt, PositiveInt, model_validator

from dockflow.domain import EscalationReason, Identifier, Model, OperationalSnapshot, ReleaseProposal


class Principal(Model):
    tenant_id: Identifier
    actor_id: Identifier
    role: Literal["investigator", "operator"]


class OpenCase(Model):
    order_id: Identifier
    request_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None


class ApprovalDecision(Model):
    decision: Literal["approve", "reject"]
    proposal_hash: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class ApprovalView(Model):
    id: Identifier
    proposal_hash: str
    status: Literal["pending", "approved", "rejected", "expired", "invalidated", "consumed"]
    expires_at: AwareDatetime
    decided_by: str | None
    decided_at: AwareDatetime | None


class ReleaseRequest(Model):
    case_id: Identifier
    approval_id: Identifier
    idempotency_key: Annotated[str, Field(min_length=1, max_length=128)]
    lease_token: Identifier | None = None


class ActionReceipt(Model):
    id: Identifier
    tenant_id: Identifier
    case_id: Identifier
    order_id: Identifier
    approval_id: Identifier
    idempotency_key: Identifier
    executed_by: Identifier
    executed_at: AwareDatetime
    order_version: PositiveInt
    hold_id: Identifier
    hold_source: Identifier
    hold_version: PositiveInt


class CaseEvent(Model):
    sequence: PositiveInt
    actor_id: Identifier
    kind: str
    occurred_at: AwareDatetime
    detail: dict


class Checkpoint(Model):
    stage: Literal["investigate", "approval", "execute", "verify", "done"]
    status: Literal["ready", "running", "retry_wait", "blocked", "complete", "failed"]
    attempts: NonNegativeInt
    max_attempts: PositiveInt
    next_attempt_at: AwareDatetime | None
    lease_expires_at: AwareDatetime | None
    last_error: str | None
    updated_at: AwareDatetime


class CaseView(Model):
    id: Identifier
    tenant_id: Identifier
    order_id: Identifier
    status: Literal["investigating", "awaiting_approval", "executing", "verifying", "resolved", "escalated", "rejected"]
    snapshot: OperationalSnapshot | None
    request_id: Identifier
    proposal: ReleaseProposal | None
    reasons: tuple[EscalationReason, ...]
    failure: str | None
    verification: OperationalSnapshot | None
    verified_by: str | None
    verified_at: AwareDatetime | None
    created_by: Identifier
    created_at: AwareDatetime
    updated_at: AwareDatetime
    approval: ApprovalView | None
    action: ActionReceipt | None
    events: tuple[CaseEvent, ...]
    checkpoint: Checkpoint


class RecoveryBatch(Model):
    limit: Annotated[int, Field(ge=1, le=25)] = 10


class FaultRequest(Model):
    order_id: Identifier
    operation: Literal["order", "inventory", "warehouse", "pickup", "release", "receipt"]
    mode: Literal["unavailable", "timeout_before", "timeout_after_commit"]
    count: Annotated[int, Field(ge=1, le=3)] = 1

    @model_validator(mode="after")
    def only_release_can_timeout_after_commit(self):
        if self.mode == "timeout_after_commit" and self.operation != "release":
            raise ValueError("Only release supports timeout_after_commit")
        return self
