# dockflow
An AI agent that investigates and resolves warehouse shipping exceptions.

## Documentation

- [Project brief and implementation plan](docs/PROJECT.md)
- [Conversation record](docs/CONVERSATION.md) — user requests and condensed assistant responses

Status: step 1 implemented — typed domain models, deterministic release
eligibility, and ten synthetic scenarios with boundary and validation tests.
There is no service, database, agent, or operator UI yet.

## Local setup

Requires Python 3.11 or newer. No credentials or external services are needed.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt -e '.[dev]'
python -m pytest -q
```

`requirements-dev.txt` pins the tested development environment; `pyproject.toml`
declares supported dependency ranges.

## Current behavior

`dockflow.eligibility.evaluate_release(snapshot, now=...)` returns an evidence-bound
release proposal or structured escalation reasons. It does not approve or execute
an action. The caller supplies an explicit timezone-aware clock, making decisions
repeatable.

- [Release rules and simulation assumptions](docs/RELEASE_RULES.md)
- Implementation: `src/dockflow/domain.py` and `src/dockflow/eligibility.py`
- Ten authored cases: `tests/test_scenarios.py`
- Additional validation and boundary checks: `tests/test_eligibility.py`

Next: persistence and simulated operational APIs, followed by the approved release
workflow without an LLM.
