# dockflow
An AI agent that investigates and resolves warehouse shipping exceptions.

## Documentation

- [Project brief and implementation plan](docs/PROJECT.md)
- [Conversation record](docs/CONVERSATION.md) — user requests and condensed assistant responses

Status: steps 1–3 implemented — typed release eligibility, PostgreSQL source
persistence, simulated APIs, and the approved release/verification workflow.
Automated recovery, the agent, and operator UI remain planned.

## Local setup

Requires Python 3.11 or newer. Domain and API-contract tests need no external
services. Database integration tests require PostgreSQL and explicit configuration.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt -e '.[dev]'
python -m pytest -q
```

For database setup, simulated APIs, and the CLI demonstration, follow the
[simulator guide](docs/SIMULATOR.md). Set `DOCKFLOW_TEST_DATABASE_URL` to include
real PostgreSQL integration tests; otherwise those tests are explicitly skipped.

`requirements-dev.txt` pins the tested development environment; `pyproject.toml`
declares supported dependency ranges.

## Current behavior

`dockflow.eligibility.evaluate_release(snapshot, now=...)` returns an evidence-bound
release proposal or structured escalation reasons. It does not approve or execute
an action. The caller supplies an explicit timezone-aware clock, making decisions
repeatable.

The [operator workflow](docs/WORKFLOW.md) persists cases and approvals, executes
an approved release through the simulated WMS, and verifies the result through
fresh source reads. CLI commands expose each step for review.

- [Release rules and simulation assumptions](docs/RELEASE_RULES.md)
- [PostgreSQL, simulated APIs, and integration testing](docs/SIMULATOR.md)
- [Approve, release, and independently verify](docs/WORKFLOW.md)
- Implementation: `src/dockflow/domain.py` and `src/dockflow/eligibility.py`
- Ten authored cases: `tests/test_scenarios.py`
- Additional validation and boundary checks: `tests/test_eligibility.py`

Next: automated recovery, timeout fault injection, and persistent retry checkpoints.
