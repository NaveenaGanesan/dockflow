"""Local simulated source APIs. No mutation endpoints exist in this increment."""

import json
import os
from datetime import datetime, timezone

import psycopg
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError

from dockflow.domain import CarrierPickup, Order
from dockflow.source_models import InventoryResponse, WarehouseResponse
from dockflow.sources import SourceNotFound, SourceReader


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def create_app(database_url: str | None = None, api_keys: dict[str, str] | None = None, *, clock=utc_now) -> FastAPI:
    database_url = database_url or os.environ.get("DOCKFLOW_DATABASE_URL")
    if not database_url:
        raise ValueError("DOCKFLOW_DATABASE_URL is required")
    if api_keys is None:
        api_keys = json.loads(os.environ.get("DOCKFLOW_API_KEYS", "{}"))
    if not isinstance(api_keys, dict) or not api_keys or any(
        not isinstance(key, str) or not key.strip() or
        not isinstance(tenant, str) or not tenant.strip()
        for key, tenant in api_keys.items()
    ):
        raise ValueError("DOCKFLOW_API_KEYS must map nonempty bearer tokens to tenant IDs")
    api_keys = dict(api_keys)
    reader = SourceReader(database_url)
    bearer = HTTPBearer(auto_error=False)

    def tenant(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> str:
        if credentials is None or credentials.credentials not in api_keys:
            raise HTTPException(status_code=401, detail="Invalid source API credentials", headers={"WWW-Authenticate": "Bearer"})
        return api_keys[credentials.credentials]

    root = FastAPI(title="Dockflow simulated integrations", version="0.2.0")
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

    for app in (oms, wms, carrier):
        app.add_exception_handler(SourceNotFound, not_found)
        app.add_exception_handler(psycopg.Error, unavailable)
        app.add_exception_handler(ValidationError, invalid_source)

    @oms.get("/orders/{order_id}", response_model=Order)
    def get_order(order_id: str, tenant_id: str = Depends(tenant)):
        return reader.read("order", tenant_id, order_id, clock())

    @wms.get("/orders/{order_id}/inventory", response_model=InventoryResponse)
    def get_inventory(order_id: str, tenant_id: str = Depends(tenant)):
        return reader.read("inventory", tenant_id, order_id, clock())

    @wms.get("/orders/{order_id}/events", response_model=WarehouseResponse)
    def get_warehouse_events(order_id: str, tenant_id: str = Depends(tenant)):
        return reader.read("warehouse", tenant_id, order_id, clock())

    @carrier.get("/orders/{order_id}/pickup", response_model=CarrierPickup)
    def get_pickup_schedule(order_id: str, tenant_id: str = Depends(tenant)):
        return reader.read("pickup", tenant_id, order_id, clock())

    root.mount("/oms", oms)
    root.mount("/wms", wms)
    root.mount("/carrier", carrier)
    return root
