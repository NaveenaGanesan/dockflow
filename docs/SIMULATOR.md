# PostgreSQL and simulated source APIs

Step 2 provides persisted source state and three HTTP API boundaries in one local
FastAPI process. All integrations are synthetic. They share one PostgreSQL database
for local setup; this does not reproduce independent enterprise systems or their
failure modes. Step 3 adds the [approved release workflow](WORKFLOW.md), including
persisted cases, approvals, action receipts, and independent verification. Step 4
adds [resumable recovery and opt-in fault injection](RECOVERY.md).

## Start locally

Install the pinned development environment as described in the README, then:

```sh
cp .env.example .env
# Edit .env to replace the password and API-token placeholders.
# Keep the password in the database URL consistent with POSTGRES_PASSWORD.
set -a
source .env
set +a
docker compose up -d --wait
dockflow migrate
dockflow seed
dockflow serve
```

The database listens on localhost port 54329 and the API on localhost port 8000.
Environment files are not loaded automatically by the Python commands; source
the file in each shell. Docker Compose reads `.env` for its own configuration.
For an existing local PostgreSQL instance, set `DOCKFLOW_DATABASE_URL` instead of
starting Compose. PostgreSQL 14+ is supported; Compose specifies PostgreSQL 16.

In another configured shell:

```sh
dockflow inspect order-ready
dockflow inspect order-conflict
dockflow inspect order-missed
dockflow inspect order-protected
```

These commands read across all APIs and print a proposal or escalation. They do
not create cases, obtain approval, or release orders. Expected results immediately
after seeding are eligible, conflicting inventory, missed cutoff, and protected
hold, respectively. There is a one-hour window before the ready case's cutoff.

Stop the database with `docker compose stop`. Its named volume preserves state.
`dockflow seed` is intentionally non-destructive: repeated calls preserve all
existing records and original deadlines. It does not refresh an expired demo.
For a fresh demonstration, use a new empty database and run migrate/seed again.

## API contracts

Each request requires `Authorization: Bearer <token>`. The server maps tokens to
tenant IDs using `DOCKFLOW_API_KEYS`; clients supply no trusted tenant argument.
`DOCKFLOW_API_KEY` selects the token for the CLI client. Invalid/missing credentials
return 401. Unknown and inaccessible orders both return the same 404 response.
The environment mapping is a local demonstration mechanism, not a production
identity system. Use HTTPS and managed identity for any future remote deployment.

| Tool | GET endpoint | Response |
| --- | --- | --- |
| `get_order` | `/oms/orders/{order_id}` | Order with line items |
| `get_inventory` | `/wms/orders/{order_id}/inventory` | Complete inventory evidence list |
| `get_warehouse_events` | `/wms/orders/{order_id}/events` | Complete hold list and chronological events |
| `get_pickup_schedule` | `/carrier/orders/{order_id}/pickup` | Selected pickup and warehouse time zone |

Interactive API documentation is at `/oms/docs`, `/wms/docs`, and `/carrier/docs`.
The typed adapter is `dockflow.client.SourceClient`. Its caller owns an HTTP
client configured with a base URL, authorization header, and explicit timeout.
The workflow source client uses a two-second timeout and the CLI a 30-second outer
timeout. Source errors and timeouts cannot silently become eligibility results;
the recovery runner persists retryable failures as checkpoints.

The approved source mutation is documented in the workflow guide. Database errors
return a generic 503; invalid
source data returns a generic 502. Error bodies do not expose SQL or connection
details. Missing inventory produces an empty list, while a missing selected
pickup is 404. The eligibility evaluator escalates insufficient inventory
evidence; it is not invoked if a required source read fails.

## Persistence and consistency

The initial schema contains tenants, facilities, orders, order items, holds,
order-specific inventory evidence, warehouse events, selected carrier pickups,
and migration/demo-seed metadata. Composite foreign keys prevent records from
referencing another tenant's order or a different order facility. Database checks
enforce positive versions/quantities, allowed statuses/hold types, nonnegative
inventory, and cutoff ordering. Pydantic validates source responses as well.

Inventory is the precomputed `available_to_order` contract from the release rules;
raw stock balances and reservation ledgers are not yet modeled. Warehouse events
are narrative source data; eligibility relies on structured holds and inventory.

Each API read uses a read-only, repeatable-read transaction and returns all records
in its scope, with no hidden row limit. The simulator has no pagination. Every read
confirms the current source state and sets `observed_at` from the API's clock.
Persisted `updated_at` remains the last mutation time; observing unchanged records
does not change their versions or timestamps.

Separate HTTP calls do not constitute an atomic snapshot across services. Source
versions are retained for execution-time revalidation. The workflow's mutation
boundary enforces version checks, hold-collection concurrency protection, and an
atomic approved release. Migration 002 adds automatic version triggers, including
an aggregate order revision for related source changes. SQL edits are for
simulator development, not an approved action interface.

Migrations are bundled SQL files applied transactionally under an advisory lock.
Their checksums are stored; modified applied migrations and unknown future
migrations are rejected. Add new migration files instead of editing applied ones.
The seed inserts two tenants with identical case identifiers to exercise tenant
scoping. A transaction and advisory lock make seeding atomic and safe to repeat
or invoke concurrently. `dockflow seed --at <aware-ISO-timestamp>` gives fixed
synthetic deadlines; API read times still use the actual clock.

## Integration testing

```sh
export DOCKFLOW_TEST_DATABASE_URL="$DOCKFLOW_DATABASE_URL"
python -m pytest -q
```

The database user needs permission to create schemas. Each database test creates a
uniquely named schema and removes only that schema afterward; application tables
are not reset. Without this environment variable, PostgreSQL tests explicitly
skip; domain, HTTP-authentication, and adapter-contract tests still run.

Tests exercise real PostgreSQL constraints/transactions and ASGI HTTP boundaries,
including all four seeded decisions, tenant isolation, complete histories,
non-destructive/concurrent seeding, migration rollback/checksum checks, persistence
across app instances, and failure responses. A live-server CLI smoke test also
checks actual loopback HTTP. Docker Compose can be inspected without starting it
using `docker compose config --quiet` with the configured environment.
