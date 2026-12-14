"""Local simulated source APIs and deterministic case workflow."""

import json
import os
from datetime import datetime, timezone

import psycopg
import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError

from dockflow.domain import CarrierPickup, Order
from dockflow.source_models import InventoryResponse, WarehouseResponse
from dockflow.sources import SourceNotFound, SourceReader
from dockflow.cases import WorkflowError
from dockflow.client import SourceClient
from dockflow.release import ReleaseService
from dockflow.recovery import RecoveryRunner
from dockflow.faults import Faults
from dockflow.workflow import Workflow
from dockflow.workflow_models import ActionReceipt, ApprovalDecision, CaseView, FaultRequest, OpenCase, Principal, RecoveryBatch, ReleaseRequest


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def get_source_client(request: Request):
    with httpx.Client(base_url=request.app.state.source_base_url,
                      headers={"Authorization": request.headers.get("Authorization", "")}, timeout=2) as http:
        yield SourceClient(http)


def create_app(database_url: str | None = None, api_keys: dict[str, str] | None = None, *,
               clock=utc_now, operator_keys: dict | None = None, source_base_url: str | None = None,
               enable_faults: bool | None = None, fault_delay_seconds=3.0) -> FastAPI:
    database_url = database_url or os.environ.get("DOCKFLOW_DATABASE_URL")
    if not database_url:
        raise ValueError("DOCKFLOW_DATABASE_URL is required")
    if api_keys is None:
        api_keys = json.loads(os.environ.get("DOCKFLOW_API_KEYS", "{}"))
    if operator_keys is None:
        operator_keys = json.loads(os.environ.get("DOCKFLOW_OPERATOR_KEYS", "{}"))
    if not isinstance(operator_keys, dict):
        raise ValueError("DOCKFLOW_OPERATOR_KEYS must map tokens to trusted principals")
    operators = {}
    for key, value in operator_keys.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("DOCKFLOW_OPERATOR_KEYS requires nonempty tokens")
        operators[key] = Principal.model_validate(value)
    if not isinstance(api_keys, dict) or (not api_keys and not operators) or any(
        not isinstance(key, str) or not key.strip() or
        not isinstance(tenant, str) or not tenant.strip()
        for key, tenant in api_keys.items()
    ):
        raise ValueError("DOCKFLOW_API_KEYS must map nonempty bearer tokens to tenant IDs")
    api_keys = dict(api_keys)
    if api_keys.keys() & operators.keys():
        raise ValueError("Source and operator tokens must be distinct")
    reader = SourceReader(database_url)
    faults = Faults(database_url, clock, os.environ.get("DOCKFLOW_ENABLE_FAULTS") == "1" if enable_faults is None else enable_faults,
                    delay=fault_delay_seconds)
    bearer = HTTPBearer(auto_error=False)

    def tenant(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> str:
        if credentials and credentials.credentials in operators:
            return operators[credentials.credentials].tenant_id
        if credentials is None or credentials.credentials not in api_keys:
            raise HTTPException(status_code=401, detail="Invalid source API credentials", headers={"WWW-Authenticate": "Bearer"})
        return api_keys[credentials.credentials]

    def principal(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> Principal:
        if credentials and credentials.credentials in operators:
            return operators[credentials.credentials]
        if credentials and credentials.credentials in api_keys:
            raise HTTPException(status_code=403, detail="Workflow permission required")
        raise HTTPException(status_code=401, detail="Invalid workflow credentials", headers={"WWW-Authenticate": "Bearer"})

    root = FastAPI(title="Dockflow deterministic workflow", version="0.4.0")
    root.state.source_base_url = source_base_url or os.environ.get("DOCKFLOW_SOURCE_BASE_URL", "http://127.0.0.1:8000")
    oms = FastAPI(title="Simulated order management API")
    wms = FastAPI(title="Simulated warehouse API")
    carrier = FastAPI(title="Simulated carrier API")

    async def not_found(request, exc):
        return JSONResponse(status_code=404, content={"detail": "Source record not found"})

    async def unavailable(request, exc):
        # Do not disclose connection URLs, SQL, or database details to callers.
        return JSONResponse(status_code=503, content={"detail": "Source database unavailable"})

    async def invalid_source(request, exc):
        return JSONResponse(status_code=502, content={"detail": "Source record failed validation"})

    async def workflow_error(request, exc):
        return JSONResponse(status_code=exc.status, content={"detail": exc.code})

    async def source_error(request, exc):
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 503
        return JSONResponse(status_code=status if status in (404, 409) else 503,
                            content={"detail": "source_request_failed"})

    for app in (root, oms, wms, carrier):
        app.add_exception_handler(SourceNotFound, not_found)
        app.add_exception_handler(psycopg.Error, unavailable)
        app.add_exception_handler(ValidationError, invalid_source)
        app.add_exception_handler(WorkflowError, workflow_error)
        app.add_exception_handler(httpx.HTTPError, source_error)

    @oms.get("/orders/{order_id}", response_model=Order)
    def get_order(order_id: str, tenant_id: str = Depends(tenant)):
        mode = faults.consume(tenant_id, order_id, "order")
        if mode:
            return faults.response(mode)
        return reader.read("order", tenant_id, order_id, clock())

    @wms.get("/orders/{order_id}/inventory", response_model=InventoryResponse)
    def get_inventory(order_id: str, tenant_id: str = Depends(tenant)):
        mode = faults.consume(tenant_id, order_id, "inventory")
        if mode:
            return faults.response(mode)
        return reader.read("inventory", tenant_id, order_id, clock())

    @wms.get("/orders/{order_id}/events", response_model=WarehouseResponse)
    def get_warehouse_events(order_id: str, tenant_id: str = Depends(tenant)):
        mode = faults.consume(tenant_id, order_id, "warehouse")
        if mode:
            return faults.response(mode)
        return reader.read("warehouse", tenant_id, order_id, clock())

    @carrier.get("/orders/{order_id}/pickup", response_model=CarrierPickup)
    def get_pickup_schedule(order_id: str, tenant_id: str = Depends(tenant)):
        mode = faults.consume(tenant_id, order_id, "pickup")
        if mode:
            return faults.response(mode)
        return reader.read("pickup", tenant_id, order_id, clock())

    @wms.post("/orders/{order_id}/release", response_model=ActionReceipt)
    def release_order(order_id: str, body: ReleaseRequest, actor: Principal = Depends(principal)):
        if actor.role != "operator":
            raise WorkflowError("operator_permission_required", 403)
        mode = faults.consume(actor.tenant_id, order_id, "release")
        if mode in ("unavailable", "timeout_before"):
            return faults.response(mode)
        receipt = ReleaseService(database_url, clock).release(actor, order_id, body)
        return faults.response(mode) if mode == "timeout_after_commit" else receipt

    @wms.get("/orders/{order_id}/releases/{case_id}", response_model=ActionReceipt)
    def get_receipt(order_id: str, case_id: str, actor: Principal = Depends(principal)):
        if actor.role != "operator":
            raise WorkflowError("operator_permission_required", 403)
        mode = faults.consume(actor.tenant_id, order_id, "receipt")
        if mode:
            return faults.response(mode)
        receipt = ReleaseService(database_url, clock).receipt(actor, order_id, case_id)
        if receipt is None:
            raise SourceNotFound()
        return receipt

    @root.post("/cases", response_model=CaseView, status_code=201)
    def open_case(body: OpenCase, actor: Principal = Depends(principal), sources: SourceClient = Depends(get_source_client)):
        workflow = Workflow(database_url, sources, clock)
        case_id = workflow.start(actor, body.order_id, body.request_id)
        view = workflow.get(actor, case_id)
        if view.checkpoint.stage != "investigate":
            return view
        try:
            return RecoveryRunner(workflow).run(actor, case_id, "investigate")
        except WorkflowError as exc:
            # A duplicate caller can observe "investigate" just before another
            # worker finishes it. Returning the saved case is still idempotent.
            if exc.code not in ("case_busy", "invalid_case_state"):
                raise
            return workflow.get(actor, case_id)

    @root.get("/cases/{case_id}", response_model=CaseView)
    def get_case(case_id: str, actor: Principal = Depends(principal)):
        return Workflow(database_url, None, clock).get(actor, case_id)

    @root.post("/cases/{case_id}/decision", response_model=CaseView)
    def decide_case(case_id: str, body: ApprovalDecision, actor: Principal = Depends(principal)):
        return Workflow(database_url, None, clock).decide(actor, case_id, body)

    @root.post("/cases/{case_id}/execute", response_model=CaseView)
    def execute_case(case_id: str, actor: Principal = Depends(principal), sources: SourceClient = Depends(get_source_client)):
        return RecoveryRunner(Workflow(database_url, sources, clock)).run(actor, case_id, "execute")

    @root.post("/cases/{case_id}/verify", response_model=CaseView)
    def verify_case(case_id: str, actor: Principal = Depends(principal), sources: SourceClient = Depends(get_source_client)):
        return RecoveryRunner(Workflow(database_url, sources, clock)).run(actor, case_id, "verify")

    @root.post("/cases/{case_id}/resume", response_model=CaseView)
    def resume_case(case_id: str, actor: Principal = Depends(principal), sources: SourceClient = Depends(get_source_client)):
        return RecoveryRunner(Workflow(database_url, sources, clock)).run(actor, case_id)

    @root.post("/recovery/run", response_model=list[CaseView])
    def recover_cases(body: RecoveryBatch, actor: Principal = Depends(principal), sources: SourceClient = Depends(get_source_client)):
        return RecoveryRunner(Workflow(database_url, sources, clock)).recover_due(actor, body.limit)

    if faults.enabled:
        @root.post("/simulator/faults", status_code=201)
        def configure_fault(body: FaultRequest, actor: Principal = Depends(principal)):
            return faults.configure(actor, body)

    root.mount("/oms", oms)
    root.mount("/wms", wms)
    root.mount("/carrier", carrier)
    return root
