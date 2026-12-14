"""Local database setup, simulator server, and read-only investigation commands."""

import argparse
import os
from datetime import datetime

import httpx
import uvicorn

from dockflow.api import utc_now
from dockflow.client import SourceClient
from dockflow.database import migrate
from dockflow.eligibility import evaluate_release
from dockflow.seed import seed_demo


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
    args = parser.parse_args()
    if args.command == "serve":
        uvicorn.run("dockflow.api:create_app", factory=True, host="127.0.0.1", port=args.port)
        return
    if args.command == "inspect":
        token = os.environ.get("DOCKFLOW_API_KEY")
        if not token:
            parser.error("DOCKFLOW_API_KEY is required")
        with httpx.Client(base_url=args.base_url, headers={"Authorization": f"Bearer {token}"}, timeout=5) as http:
            result = evaluate_release(SourceClient(http).get_snapshot(args.order_id), now=utc_now())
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
