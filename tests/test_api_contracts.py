from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from dockflow.api import create_app
from dockflow.client import SourceClient
from dockflow.seed import seed_demo

URL = "postgresql://unused@127.0.0.1:1/unused"
PATHS = [
    "/oms/orders/order-ready", "/wms/orders/order-ready/inventory",
    "/wms/orders/order-ready/events", "/carrier/orders/order-ready/pickup",
]


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("authorization", [None, "Bearer wrong", "Basic wrong"])
def test_unauthenticated_requests_never_reach_database(path, authorization):
    with TestClient(create_app(URL, {"valid-key": "tenant-demo"})) as client:
        headers = {"Authorization": authorization} if authorization else {}
        response = client.get(path, headers=headers)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("keys", [{}, [], {"": "tenant-demo"}, {"key": ""}, {"key": 3}])
def test_auth_configuration_fails_closed(keys):
    with pytest.raises(ValueError, match="DOCKFLOW_API_KEYS"):
        create_app(URL, keys)


def test_missing_database_configuration_fails_at_startup(monkeypatch):
    monkeypatch.delenv("DOCKFLOW_DATABASE_URL", raising=False)
    with pytest.raises(ValueError, match="DOCKFLOW_DATABASE_URL"):
        create_app(api_keys={"key": "tenant-demo"})


def test_database_failure_does_not_disclose_connection_details():
    with TestClient(create_app(URL, {"key": "tenant-demo"})) as client:
        response = client.get(PATHS[0], headers={"Authorization": "Bearer key"})
    assert response.status_code == 503
    assert response.json() == {"detail": "Source database unavailable"}


def test_client_propagates_source_errors():
    def error(request):
        return httpx.Response(503, json={"detail": "Source database unavailable"})
    with httpx.Client(transport=httpx.MockTransport(error), base_url="http://simulator") as http:
        with pytest.raises(httpx.HTTPStatusError):
            SourceClient(http).get_order("order-ready")


def test_client_does_not_turn_timeouts_into_eligibility():
    def timeout(request):
        raise httpx.ReadTimeout("Simulated source timeout", request=request)
    with httpx.Client(transport=httpx.MockTransport(timeout), base_url="http://simulator") as http:
        with pytest.raises(httpx.ReadTimeout):
            SourceClient(http).get_snapshot("order-ready")


def test_client_rejects_mixed_scope_envelopes(snapshot_data):
    def mixed(request):
        if request.url.path.startswith("/oms"):
            return httpx.Response(200, json=snapshot_data["order"])
        if request.url.path.endswith("/inventory"):
            return httpx.Response(200, json={"tenant_id": "other", "order_id": "order-101", "inventory": []})
        if request.url.path.endswith("/events"):
            return httpx.Response(200, json={"tenant_id": "tenant-1", "order_id": "order-101", "holds": [], "events": []})
        return httpx.Response(200, json=snapshot_data["pickup"])
    with httpx.Client(transport=httpx.MockTransport(mixed), base_url="http://simulator") as http:
        with pytest.raises(ValueError, match="scope"):
            SourceClient(http).get_snapshot("order-101")


def test_seed_rejects_naive_anchor_before_database_access():
    with pytest.raises(ValueError, match="timezone-aware"):
        seed_demo(URL, anchor=datetime(2026, 12, 13))
