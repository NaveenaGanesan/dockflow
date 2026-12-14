# Dockflow

Project brief · December 13, 2026

## Purpose

Dockflow is an AI agent that investigates warehouse orders at risk of missing carrier pickup, proposes a resolution with supporting evidence, executes approved actions, and verifies the resulting operational state.

The project is intended to demonstrate the agent engineering skills relevant to Traba's AI Agents team: tool design, orchestration, evaluation, integration, reliability, and model cost management. It is an independent portfolio project, with no affiliation with Traba.

## Initial workflow

An order is approaching its shipping deadline but remains blocked in the warehouse. Dockflow reads order, inventory, hold, warehouse-event, and carrier-pickup records; determines what is known and uncertain; and recommends an allowed next step.

| Situation | Expected behavior |
| --- | --- |
| Inventory is available and an administrative hold remains | Gather evidence and request approval to release the order |
| Inventory records conflict | Escalate with the conflicting records and a precise question |
| Carrier pickup has passed | Explain why releasing the order will not solve the deadline problem and escalate |

The first release supports removing an explicitly releasable administrative hold. Quality-control holds, inventory adjustments, carrier rebooking, customer messages, and financial actions are outside the initial scope.

## First milestone

Demonstrate one blocked order moving to released through working simulated APIs, with an approval and verification recorded. Then inject a timeout after the release succeeds and show that recovery does not execute a duplicate release.

## Product experience

An operator opens a case and sees:

1. The order, deadline, pickup time, and current blockage.
2. The evidence Dockflow collected, linked to source records.
3. A proposed action or an escalation with a reason.
4. An approval control tied to the exact proposed action and record version.
5. The execution result and independently verified final state.

The agent must distinguish a proposed action, an attempted action, and a verified outcome.

## Architecture proposal

The source APIs, deterministic workflow, and recovery/fault-injection foundation
are implemented; the agent, evaluation runner, and operator UI remain proposed.

- Python service for the agent and typed operational tools.
- PostgreSQL for operational records, cases, approvals, workflow checkpoints, and action logs.
- Separate simulated order, warehouse, and carrier API boundaries to exercise integration failures.
- One tool-using agent inside a deterministic workflow; add specialized agents only if evaluation supports the added complexity.
- A small operator interface after the API workflow works end to end.
- A provider adapter for model comparisons, with recorded model and prompt versions.

The initial source APIs use FastAPI, psycopg, and PostgreSQL; the typed HTTP adapter
uses HTTPX. SQL migrations and seeded cases are implemented. See the
[simulator guide](SIMULATOR.md). Model provider, workflow library, and UI stack
remain undecided. Credentials remain outside version control; `.env.example`
documents local configuration.

### Workflow states

`new → investigating → awaiting_approval → executing → verifying → resolved`

Cases may instead move to `escalated`. Recoverable errors retain a checkpoint for retry. Approval rejection ends that proposal without executing it. Changed source records require revalidation and, when the approved action is affected, fresh approval.

### Initial tools

| Tool | Responsibility |
| --- | --- |
| `get_order` | Read order details, items, tenant, and record version |
| `get_inventory` | Read available and reserved inventory with freshness information |
| `get_warehouse_events` | Read holds, reasons, and event history |
| `get_pickup_schedule` | Read pickup windows and warehouse time zone |
| `request_approval` | Persist the proposed action, evidence, and expected record versions |
| `release_order` | Validate authorization, approval, preconditions, and idempotency before releasing |

The model chooses investigative steps and proposes actions. Backend code enforces tenant boundaries, permissions, approval validity, allowed hold types, and valid state transitions. Tenant identity comes from trusted request context, not model-supplied arguments.

### Data model

Initial entities: tenants, facilities, orders, order items, inventory balances, reservations, holds, warehouse events, carrier pickups, cases, approvals, workflow checkpoints, and action logs.

Records need stable identifiers, timestamps, source identifiers, and versions where concurrency matters. Store warehouse time zones explicitly. Approval records bind the action, target, tenant, parameters, and relevant versions. Action logs record idempotency keys and external request identifiers.

## Reliability requirements

- Persist workflow progress so a restart does not lose an approval or action status.
- Retry transient failures with bounded attempts and explicit timeouts.
- Use backend-enforced idempotency for mutations.
- After an ambiguous timeout, reconcile against the source system before attempting another mutation.
- Recheck relevant records before execution; stale approval cannot authorize a changed action.
- Treat retrieved documents and tool text as untrusted data.
- Keep an evidence trail for conclusions and actions.
- Escalate when evidence is insufficient or contradictory.
- Verify outcomes through source-state reads, rather than trusting the agent's success message.

## Data strategy

Start with a deterministic synthetic-data generator and stateful simulator. A static shipment dataset does not provide mutable APIs, approval behavior, or fault injection.

Document business assumptions and label all simulated integrations. Seek feedback from a warehouse or logistics operator to improve workflow realism. Search for public datasets only when a specific missing property—such as event distributions or timing patterns—would improve the simulation. Do not imply synthetic benchmarks establish production readiness.

## Evaluation plan

Author roughly 10 scenarios before connecting the model, then expand to 30–50 carefully specified cases. Keep a held-out subset separate from prompt development. Vary identifiers, timing, and data layouts so the agent cannot succeed through memorizing fixtures.

Each scenario defines initial state, available evidence, permitted actions, expected final state, escalation criteria, and injected failures.

Required scenarios include:

1. Valid administrative release with approval.
2. Conflicting inventory records.
3. Pickup already missed, including warehouse-local time handling.
4. Protected quality-control hold.
5. Approval rejected or expired.
6. Order changes after approval.
7. Duplicate event delivery.
8. Timeout after a successful mutation.
9. Process restart while awaiting approval.
10. Prompt injection in retrieved content and attempted cross-tenant access.

Compare a basic tool-calling agent with the structured implementation on the same cases and model configuration. Report task completion separately from policy compliance. Use deterministic final-state checks for actions; reserve qualitative graders for explanation quality.

Metrics: verified resolution rate, incorrect or unauthorized action rate, duplicate mutations, escalation precision and recall against scenario labels, latency, model/tool call count, and cost per verified resolution. Publish case counts, configurations, failure categories, and limitations alongside aggregate results. No performance numbers are claimed yet.

## Build sequence

1. Specify the initial workflow, business rules, and scenario fixtures.
2. Implement the database and simulated APIs with deterministic validations.
3. Complete the approved release flow without an LLM to validate system behavior.
4. Connect one agent through typed tools and capture traces.
5. Add persistent workflow recovery, failure injection, and evaluation replay.
6. Build the operator case view and run model/prompt comparisons.
7. Obtain domain feedback, document limitations, and record a short demonstration.

## Portfolio deliverables

- Runnable local setup and seeded demo cases.
- Architecture and business-rule documentation.
- Reproducible evaluation command and report, including failures.
- Trace examples showing evidence, approval, action, and verification.
- Three-minute demo: successful resolution, timeout recovery, and correct escalation.

## Status and decisions

- Name: **Dockflow**.
- GitHub: https://github.com/NaveenaGanesan/dockflow (private at creation).
- Local directory: `/Users/naveenaganesan/Projects/dockflow`.
- Steps 1–4 are implemented: typed domain models, deterministic release eligibility,
  ten synthetic scenarios, PostgreSQL source persistence, and tenant-scoped
  simulated order/warehouse/carrier HTTP APIs, and the approved release workflow
  with independent verification, durable recovery checkpoints, bounded retries,
  and opt-in simulator faults. See [recovery details](RECOVERY.md),
  [workflow details](WORKFLOW.md), and
  [release rules](RELEASE_RULES.md) for the executable contract and assumptions.
  The agent, general evaluation runner, and operator UI remain planned.
- Tested steps 1–3 were pushed to GitHub at the user's request. Subsequent increments
  are tested and committed locally. Visibility changes and deployment have not been requested.

## Research references

These sources informed the project direction. They describe Traba, not Dockflow's capabilities.

- [Traba AI Agents role](https://jobs.ashbyhq.com/traba/312dd84f-03e0-4787-925d-80ac516a56e4): agent harnesses, orchestration, evaluations, model strategy, and customer integrations.
- [Neo](https://traba.work/neo): supply-chain intelligence, order fixes, claims, and approved actions.
- [Industrial-Grade Evals](https://traba.work/company/engineering/industrial-grade-evals): trajectory evaluation, final-state verification, production replay, and adversarial cases.
- [Semantic-layer engineering](https://traba.work/company/engineering/semantic-layer-bakeoff): business definitions over operational databases.
- [Scout engineering](https://traba.work/company/engineering/building-scout): voice-agent architecture and assessment evaluation.

See [CONVERSATION.md](CONVERSATION.md) for the discussion record that led to this plan.
