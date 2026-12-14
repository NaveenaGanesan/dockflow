# Release eligibility contract

Step 1 implements a pure decision function, not a shipping service. These are
initial simulation assumptions awaiting logistics-operator feedback.

## Input and source assumptions

An `OperationalSnapshot` contains one order, a complete list of its holds,
order-specific inventory evidence, and the carrier pickup selected for that order.
Adapters must fetch complete source results, including pagination; an incomplete
hold list cannot establish eligibility. The simulated APIs return complete lists
and are tested with longer hold/event histories.

All records carry a tenant, source, stable identifier, version, and observation
timestamp. Related records must match the order's tenant, facility where present,
and order ID. Repeated `(record kind, source, ID)` identities require reconciliation;
versions do not make duplicate identities independent evidence. Mixed scope or
duplicate identities stop evaluation before business conclusions are derived.
This consistency check does not authenticate a tenant: API handlers derive tenant
identity from trusted token mappings and enforce authorization separately.

Observation time means when source state was confirmed, not when an entity was
created. Every supplied record must be no more than five minutes old by default;
exactly five minutes is allowed. Future observations are rejected. The caller
may supply a different positive freshness duration.

`available_to_order` is inventory this order can use: unreserved stock plus its
own reservations, excluding other orders' reservations. Each source reports the
same facility/SKU scope. Multiple sources are corroborating observations, not
separate stock to add together. Different values require escalation even when
both would individually cover demand. Raw on-hand values cannot be used directly.

## Eligibility rules

A proposal requires all of the following:

1. The order is blocked and its items have positive quantities.
2. Exactly one hold is active. It is administrative and explicitly releasable.
   A quality-control or other hold is protected regardless of its releasable flag.
   Inactive historical holds do not block release. Multiple active administrative
   holds also require escalation in the initial single-hold workflow.
3. Every ordered SKU has fresh, agreeing inventory evidence covering its total
   quantity. Repeated order lines for a SKU are summed.
4. Evaluation time is strictly before the carrier acceptance cutoff and shipping
   deadline. Reaching either boundary is too late.
5. The selected pickup occurs on or before the shipping deadline. In this
   simulation, `ship_by` means physical handoff to the carrier, not label creation.

Carrier acceptance cutoff and pickup time are separate fields; cutoff must be
at or before pickup. Timestamps must include offsets; comparisons use UTC instants.
Each pickup retains a valid IANA warehouse time zone for later presentation.
No handling-time estimate, alternate pickup selection, carrier capacity check,
or inventory adjustment is included yet.

## Output and safety boundary

An eligible result proposes `release_administrative_hold` and binds the tenant,
order, hold, evaluation time, and all supplied source record versions. The proposed
effect is removal of that one hold; no source records change during evaluation.

An escalated result has structured reason codes, explanations, and source record
references. Multiple independently failing rules may produce multiple reasons.
Missing evidence cites the order whose requirements could not be established.
Malformed inputs raise validation errors rather than producing an operational
decision; the API layer translates malformed source records into failed reads.

Eligibility does not grant approval or demonstrate a completed release. The
[workflow](WORKFLOW.md) separately authorizes the operator, validates exact approval
parameters and expiry, refreshes evidence and compares versions, enforces
idempotency, and verifies resulting source state. Its aggregate order revision and
parent-order locking protect hold-list additions and deletions; individual hold
versions alone cannot detect a newly added hold.

## Authored scenarios

All cases are synthetic, deterministic, and defined in `tests/test_scenarios.py`,
using a shared validated snapshot fixture in `tests/conftest.py`.

| Case | Expected decision |
| --- | --- |
| Valid release, exactly enough stock | Propose administrative hold release |
| Insufficient inventory | Escalate with inventory evidence |
| Conflicting inventory | Escalate with both source observations |
| Pickup already missed | Escalate; release cannot restore the pickup |
| Exactly at acceptance cutoff | Escalate |
| Warehouse-local timing crossing a UTC date boundary | Propose release using instant comparisons |
| Quality-control hold marked releasable | Escalate; hold type is protected |
| Two active administrative holds | Escalate; outside single-hold scope |
| Inventory older than freshness limit | Escalate and request refreshed evidence |
| Already released order | Escalate; no release proposal |

These cases assert the decision, reason codes, evidence references, version-bound
proposal, and absence of input mutation. Additional tests cover scope mismatches,
missing evidence, malformed records, repeated SKU lines, freshness configuration,
and time boundaries. They establish eligibility behavior only; they do not measure
agent performance or prove production readiness.

The workflow tests additionally cover approval rejection/expiry, changed source
state, app-instance restart, and concurrent/repeated release. The recovery runner
adds timeout reconciliation and persisted retries. General evaluation replay and
adversarial agent content remain later milestones from the project brief.
