# Recovery, checkpoints, and fault injection

Step 4 adds persisted investigation/execution/verification checkpoints, bounded
retry scheduling, worker leases, request deduplication, and source reconciliation.
The runner is deterministic and uses no LLM. All fault plans and integrations
are simulated.

## Upgrade and use

Run `dockflow migrate` and restart the API after updating. Migration 003 preserves
existing cases and approvals and creates a checkpoint matching each case's current
state. Existing case IDs become their request IDs. Normal setup remains in the
[simulator guide](SIMULATOR.md); operator permissions remain in the
[workflow guide](WORKFLOW.md).

```sh
# Each command executes at most one workflow stage per case.
dockflow resume CASE_ID
dockflow recover --limit 10
dockflow case-show CASE_ID
```

`resume` runs the case's next due step. `recover` runs one step for each due case
in the authenticated operator's tenant, up to the limit (1–25). It skips pending
approvals, completed/failed cases, unexpired leases, and retries not yet due.
Running recovery does not grant approval. An investigator can resume investigation
or verification; execution and batch recovery require an operator.

These are synchronous runner invocations, not a continuously hosted worker or
scheduler. A service or operator must invoke them again when work is due. Backoff
does not sleep inside a request. Calling `execute`, `verify`, or `resume` before
the retry due time simply returns the saved checkpoint without another attempt.
An active lease returns `409 case_busy` for individual resume/execute/verify.

To deduplicate case creation when an event is delivered more than once:

```sh
dockflow case-open order-ready --request-id shipping-event-101
```

Repeated deliveries with the same tenant/request ID return the same case. The
same ID cannot target another order. Repeating case creation can resume an
unfinished investigation when due, but never approves or executes the case.
Without a request ID, each call creates a new case.

## Checkpoint semantics

Every case exposes `checkpoint` with its stage, status, attempts, attempt limit,
next due time, lease expiry, last error code, and last update time. Lease tokens
are internal and are not returned in case views.

| Stage | Normal result |
| --- | --- |
| `investigate` | Evidence and proposal persisted, or case escalated |
| `approval` | Blocked until an explicit approval/rejection decision |
| `execute` | Source mutation receipt, then transition to verification |
| `verify` | Fresh matching source evidence resolves the case |
| `done` | No remaining automated work |

Checkpoint statuses are `ready`, `running`, `retry_wait`, `blocked`, `complete`,
and `failed`. Cases additionally use `investigating` and `executing` to distinguish
unfinished work from approval waits and verification. Initial case creation commits
before any HTTP investigation reads; a failed read no longer loses the case.
Snapshot/proposal may be null while investigation is incomplete.

Each runnable step is claimed under a row lock with a 30-second lease. Claiming
increments its persisted attempt count. A concurrent worker cannot claim the same
unexpired lease. An expired lease can be reclaimed after a process exit; an old
worker cannot save investigation/verification results or execute a newly dispatched
release using its stale lease token. Late errors also cannot overwrite newer work.

The default limit is three attempts per stage, including reclaimed crashed
attempts. Retryable errors include transport failures, timeouts, HTTP 408/429 and
selected 5xx responses, and transient PostgreSQL failures. Retry delays are
`min(30 seconds, 2^(attempt-1))`: with the default limit, one then two seconds.
There is no jitter in this deterministic local simulator. Attempt limits are
persisted policy, not caller-supplied mutation parameters.

Transient failures return a case view with a `retry_wait` checkpoint, often with
HTTP 200 (or 201 for a newly created case). That means work was saved, not that a
release succeeded. Check case state, action receipt, and verification separately.
After the limit, the case escalates with `retry_exhausted`; pending/approved
approval is invalidated, and automatic work stops. Business conflicts such as
stale approval remain terminal conflicts and require a new investigation.

## Ambiguous mutations

Before **every** release dispatch, the runner queries the tenant-scoped source
receipt endpoint:

`GET /wms/orders/{order_id}/releases/{case_id}`

A receipt proves the exact source action committed. It does not prove verified
resolution. A 404 means no receipt exists for that tenant/order/case. An unavailable
receipt lookup blocks dispatch; failed reconciliation cannot authorize a mutation.

After an ambiguous HTTP release failure, the runner immediately performs another
receipt lookup. If found, it records `execution_reconciled` and leaves the case
ready for independent verification. It does not issue another release. If no
receipt is found, a later bounded retry still queries receipts before dispatch and
uses the same backend idempotency key. Source checks also fence worker-dispatched
mutations using the active lease.

The shared-database simulator atomically commits source state, receipt, and the
verification checkpoint. A delayed error cannot roll that checkpoint backward.
If reconciliation itself is unavailable after commit, saved verification work can
still resume and read actual source state without redispatching the mutation.
This is a simulator guarantee, not a claim that independent enterprise systems
share these transactions. Direct authorized source calls retain the same approval
and idempotency enforcement; worker lease fencing applies when a lease is supplied.

## Reproduce timeout after success

Fault endpoints are absent by default. In the API shell, explicitly enable them
for this local demo and restart:

```sh
export DOCKFLOW_ENABLE_FAULTS=1
dockflow serve
```

Use fresh seeded data within its cutoff window, and load operator credentials in
the CLI shell. Open and approve an eligible case as in the workflow guide, then:

```sh
dockflow fault order-ready --operation release --mode timeout_after_commit
dockflow execute CASE_ID
dockflow case-show CASE_ID
dockflow resume CASE_ID
```

The fault commits the release first, then delays the source HTTP response for
three seconds. The workflow's source client times out after two seconds and reads
the source receipt. Execution returns `verifying` with one action and a
reconciliation audit event. Resume independently verifies and resolves it. Repeated
execution returns the original action; it does not release twice. Tests assert
both action count and source release-event count.

Other fault modes are `unavailable` (503 before work) and `timeout_before`
(delay then 504, without mutation). Plans can target `order`, `inventory`,
`warehouse`, `pickup`, `receipt`, or `release`; only release supports
`timeout_after_commit`. `--count` is 1–3. Plans persist and are consumed
transactionally within the authenticated tenant and order. The API is
`POST /simulator/faults`; it requires an operator and is registered only when
faults are enabled. Disabling faults stops applying saved plans.

`POST /cases/{id}/resume` and `POST /recovery/run` expose the runner. Batch requests
take `{"limit":10}`. The CLI allows a 30-second outer HTTP timeout; batches may
finish later if callers disconnect, so inspect checkpoints instead of inferring
outcome from a missing response. Source reads/mutations are never assumed to have
succeeded merely because they were attempted.

## Validation and limits

`tests/test_recovery.py` covers timeout before/after commit, reconciliation outage,
persisted backoff, exhausted retries, investigation/verification restart,
duplicate event delivery, concurrent claims, expired/stale leases, batch isolation,
permissions, and tenant-scoped faults. A live HTTP/CLI demonstration additionally
checks a real socket timeout after a successful mutation and one source action.

This increment does not include a daemon, distributed queue, provider agent,
adversarial agent evaluation, or general evaluation replay/reporting. The shared
database and local bearer-token identity remain simulation assumptions. No
production-readiness or performance claim is made.
