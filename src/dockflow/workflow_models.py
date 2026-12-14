"""Approval, action receipt, and persisted case contracts."""

from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, PositiveInt

from dockflow.domain import EscalationReason, Identifier, Model, OperationalSnapshot, ReleaseProposal


class Principal(Model):
    tenant_id: Identifier
    actor_id: Identifier
    role: Literal["investigator", "operator"]


class OpenCase(Model):
    order_id: Identifier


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


class CaseView(Model):
    id: Identifier
    tenant_id: Identifier
    order_id: Identifier
    status: Literal["awaiting_approval", "verifying", "resolved", "escalated", "rejected"]
    snapshot: OperationalSnapshot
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
