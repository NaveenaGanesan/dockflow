# Approved release workflow

Step 3 implements a deterministic operator workflow without an LLM. It persists
the investigation, exact proposal, approval decision, execution attempt, source
action receipt, and independent verification evidence.

## Run the demonstration

Follow the [simulator setup](SIMULATOR.md), including `dockflow migrate` on an
existing database. Replace the new operator-token placeholders in `.env`, source
the environment in each shell, and restart the API to load identity changes.
No source data is reset by applying migration 002.

```sh
# In the API shell, after loading .env:
dockflow serve

# In another configured shell:
export DOCKFLOW_API_KEY=replace-with-operator-token
dockflow case-open order-ready
```

Review the returned snapshot, proposed hold, source versions, approval expiry,
and `approval.proposal_hash`. Copy the case ID and hash into these commands:

```sh
dockflow case-show CASE_ID
dockflow approve CASE_ID --proposal-hash REVIEWED_HASH
dockflow execute CASE_ID
dockflow verify CASE_ID
```

After execute, the source order is released but the case is `verifying`, with an
action receipt and no verification result. Verify reads the source APIs again;
only matching evidence moves the case to `resolved`. To decline a proposal, use
`dockflow reject CASE_ID --proposal-hash REVIEWED_HASH`. Rejection ends that
proposal; a new investigation may create a different case later.

Step 4 adds [recovery checkpoints](RECOVERY.md). Retryable failures return a case
with saved retry state; use `resume` or `recover` to run the next due step.

Use `order-conflict`, `order-missed`, or `order-protected` to demonstrate an
escalation without approval or source mutation. Demo data is synthetic, and the
ready case's cutoff is one hour after seeding. Seeding again does not reset it.

## API and permissions

Workflow API documentation is at `/docs`. All endpoints require a bearer token.
`DOCKFLOW_OPERATOR_KEYS` maps tokens to a trusted `tenant_id`, `actor_id`, and
role. The `investigator` role can open/read cases and trigger read-based
verification. Only `operator` can approve, reject, or execute a release. Operators
may approve their own investigations; separation of duties is not implemented.
Legacy `DOCKFLOW_API_KEYS` tokens can read source APIs but have no workflow or
release permission. Tokens in the two mappings must be distinct.

| Method | Endpoint | Operation |
| --- | --- | --- |
| POST | `/cases` | Investigate `{"order_id":"order-ready"}`; persist proposal or escalation |
| GET | `/cases/{id}` | Read case, approval, source action, verification, and audit events |
| POST | `/cases/{id}/decision` | Submit `decision` (`approve`/`reject`) and reviewed `proposal_hash` |
| POST | `/cases/{id}/execute` | Request the source mutation for this approved case |
| POST | `/cases/{id}/verify` | Independently read and check source state |
| POST | `/wms/orders/{order_id}/release` | Approval-enforcing simulated source mutation |

Execution and verification endpoints take no action parameters: the server loads
them from the persisted case. The source release contract takes `case_id`,
`approval_id`, and a backend-derived `idempotency_key` of `release:<case_id>`.
Worker requests also carry an internal lease token to fence expired workers.
Calling the source endpoint directly enforces the same tenant, operator,
approval, target, expiry, version, and business-rule checks.

When the workflow uses HTTP internally, it forwards the authenticated bearer
token to the trusted configured source base URL. `dockflow serve --port N`
defaults that URL to its own localhost port. `DOCKFLOW_SOURCE_BASE_URL` can
override it for a separately configured simulator. This is a local integration
arrangement; it is not a distributed identity/credential delegation design.

## Approval and concurrency guarantees

A pending approval is created only for an eligible investigation. It expires
after ten minutes, with exact-boundary expiry. Its SHA-256 digest binds the full
proposal, including the tenant, order, hold, evaluation time, and expected source
versions. Unknown request fields cannot override identity or action parameters.
Expiry is evaluated when deciding or executing; there is no background expiry job.

The mutation service locks the case, approval, and parent order; checks the
approved digest; compares source versions and content; and reevaluates release
eligibility using fresh source reads and the execution-time clock. Changed source
state invalidates approval and escalates the case. It requires a new investigation
and approval. Rejected and unapproved proposals cannot mutate source state.

Migration 002 installs database version triggers. Updates to orders, holds,
inventory, pickups, and warehouse events increment their versions regardless of
caller-supplied versions. Item/hold/inventory/pickup/event inserts, updates, and
deletions also lock and increment the parent order. Facility updates increment
affected orders. This aggregate order revision detects additions and deletions,
including new holds absent from the original snapshot. Conservative changes such
as adding a warehouse note also invalidate old approval.

Hold removal, order release, source event, consumed approval, action receipt, and
the transition to `verifying` commit in one PostgreSQL transaction. An error rolls
back all these changes. Uniqueness constraints prevent an approval, case, or
idempotency key from producing multiple action receipts. A replay returns the
original receipt and performs no mutation; it does not represent a new action.
Database lock waits at the execution boundary are bounded to five seconds;
the recovery runner schedules bounded retry/backoff separately.

Verification reads the HTTP source APIs separately and checks released status,
the receipt's order/hold versions, removal of the exact hold, absence of active
holds, and fresh evidence. A final locked order-version check rejects changes
during those reads. A mismatch stores the evidence and escalates the case with
`verification_failed`; a read failure leaves it `verifying`. A resolved case
records historical verification evidence, not a promise that source state will
never change afterward.

## Persisted state and remaining work

Cases use `investigating`, `awaiting_approval`, `executing`, `verifying`, `resolved`,
`escalated`, and `rejected`. Approval status distinguishes pending, approved,
rejected, expired, invalidated, and consumed. An approved case remains
`awaiting_approval` until a worker claims execution, then becomes `executing`.

Audit events distinguish investigation, approval, execution request, source
mutation success, and verification. The execution request commits before HTTP
dispatch. The workflow does not infer success or failure from an ambiguous HTTP
error. Inspecting the persisted case can show a source receipt even if the caller
did not receive the execution response. Step 4 implements receipt reconciliation,
persisted retry policy and leases, opt-in fault injection, investigation checkpoints,
and optional request IDs for case-creation deduplication. See the recovery guide
for their guarantees and the explicit runner-invocation requirement.

All source and workflow tables currently share one PostgreSQL database. That lets
the simulator atomically bind approvals and mutations; a real external WMS would
need its own enforcement/idempotency contract and a different transaction design.
No production-readiness or agent-performance claim is made.

## Validation

Run the full suite with `DOCKFLOW_TEST_DATABASE_URL` configured as described in
the simulator guide. `tests/test_workflow.py` covers successful verified release,
rejection, expiry, changed and deleted source records, newly added holds,
cross-tenant access, roles, proposal tampering, app restart, idempotent/concurrent
execution, competing cases, phantom-hold locking, mid-mutation rollback,
verification mismatch, and verification-read failure. Live CLI checks exercise
the same flow over actual localhost HTTP.
