"""Local setup, source investigation, and explicit operator workflow commands."""

import argparse
import json
import os
from datetime import datetime

import httpx
import uvicorn

from dockflow.api import utc_now
from dockflow.client import SourceClient
from dockflow.database import migrate
from dockflow.eligibility import evaluate_release
from dockflow.seed import seed_demo
from dockflow.workflow_models import CaseView


def main() -> None:
    parser = argparse.ArgumentParser(prog="dockflow")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="Apply transactional PostgreSQL migrations")
    seed = commands.add_parser("seed", help="Insert synthetic demo records once")
    seed.add_argument("--at", type=datetime.fromisoformat, help="Aware ISO timestamp; defaults to current UTC time")
    serve = commands.add_parser("serve", help="Run local simulated source APIs")
    serve.add_argument("--port", type=int, default=8000)
    inspect = commands.add_parser("inspect", help="Read evidence through HTTP and evaluate eligibility")
    inspect.add_argument("order_id")
    inspect.add_argument("--base-url", default="http://127.0.0.1:8000")
    for name, help_text in (
        ("case-open", "Investigate an order and persist a proposal or escalation"),
        ("case-show", "Read a persisted case, approval, action, and audit trail"),
        ("approve", "Approve the exact reviewed proposal"),
        ("reject", "Reject the exact reviewed proposal"),
        ("execute", "Execute an approved release; leave the case verifying"),
        ("verify", "Independently read source state and verify the release"),
        ("resume", "Run one due workflow step from its persisted checkpoint"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("target", help="Order ID" if name == "case-open" else "Case ID")
        command.add_argument("--base-url", default="http://127.0.0.1:8000")
        if name in ("approve", "reject"):
            command.add_argument("--proposal-hash", required=True)
        if name == "case-open":
            command.add_argument("--request-id", help="Stable event/request ID to deduplicate case creation")
    recover = commands.add_parser("recover", help="Run one step for each due checkpoint in this tenant")
    recover.add_argument("--limit", type=int, choices=range(1, 26), default=10)
    recover.add_argument("--base-url", default="http://127.0.0.1:8000")
    fault = commands.add_parser("fault", help="Configure an opt-in simulator fault")
    fault.add_argument("target", help="Order ID")
    fault.add_argument("--operation", choices=["order", "inventory", "warehouse", "pickup", "release", "receipt"], default="release")
    fault.add_argument("--mode", choices=["unavailable", "timeout_before", "timeout_after_commit"], required=True)
    fault.add_argument("--count", type=int, choices=range(1, 4), default=1)
    fault.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    if args.command == "serve":
        os.environ.setdefault("DOCKFLOW_SOURCE_BASE_URL", f"http://127.0.0.1:{args.port}")
        uvicorn.run("dockflow.api:create_app", factory=True, host="127.0.0.1", port=args.port)
        return
    if args.command in {"inspect", "case-open", "case-show", "approve", "reject", "execute", "verify", "resume", "recover", "fault"}:
        token = os.environ.get("DOCKFLOW_API_KEY")
        if not token:
            parser.error("DOCKFLOW_API_KEY is required")
        with httpx.Client(base_url=args.base_url, headers={"Authorization": f"Bearer {token}"}, timeout=30) as http:
            if args.command == "inspect":
                result = evaluate_release(SourceClient(http).get_snapshot(args.order_id), now=utc_now())
            else:
                if args.command == "recover":
                    response = http.post("/recovery/run", json={"limit": args.limit})
                elif args.command == "fault":
                    response = http.post("/simulator/faults", json={"order_id": args.target, "operation": args.operation,
                                                                  "mode": args.mode, "count": args.count})
                elif args.command == "case-open":
                    response = http.post("/cases", json={"order_id": args.target, "request_id": args.request_id})
                elif args.command == "case-show":
                    response = http.get(f"/cases/{args.target}")
                elif args.command in ("approve", "reject"):
                    response = http.post(f"/cases/{args.target}/decision",
                                         json={"decision": args.command, "proposal_hash": args.proposal_hash})
                else:
                    response = http.post(f"/cases/{args.target}/{args.command}")
                response.raise_for_status()
                if args.command in ("recover", "fault"):
                    print(json.dumps(response.json(), indent=2))
                    return
                result = CaseView.model_validate(response.json())
            print(result.model_dump_json(indent=2))
        return
    url = os.environ.get("DOCKFLOW_DATABASE_URL")
    if not url:
        parser.error("DOCKFLOW_DATABASE_URL is required")
    if args.command == "migrate":
        migrate(url)
        print("Database migrations applied.")
    else:
        anchor = args.at or utc_now()
        if anchor.tzinfo is None or anchor.utcoffset() is None:
            parser.error("--at must include a UTC offset")
        created = seed_demo(url, anchor=anchor)
        print("Demo records created." if created else "Demo already seeded; existing records preserved.")
