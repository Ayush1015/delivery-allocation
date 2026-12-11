from __future__ import annotations

import httpx
import pytest
from sqlalchemy import text

from app.main import create_app
from tests.conftest import make_settings


@pytest.fixture
async def client(sessions, redis_layer):
    app = create_app(make_settings("pg_redis"))
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


async def test_health(client):
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["strategy"] == "pg_redis"


async def test_full_order_lifecycle(client):
    partner = await client.post(
        "/partners",
        json={"name": "api-partner", "lat": 12.9716, "lon": 77.5946, "capacity": 1},
    )
    assert partner.status_code == 200
    partner_id = partner.json()["id"]

    order = await client.post(
        "/orders",
        json={
            "pickup_lat": 12.9720,
            "pickup_lon": 77.5950,
            "dropoff_lat": 12.99,
            "dropoff_lon": 77.62,
        },
    )
    assert order.status_code == 200
    order_id = order.json()["id"]

    allocated = await client.post(f"/orders/{order_id}/allocate")
    body = allocated.json()
    assert body["assigned"] is True
    assert body["partner_id"] == partner_id
    assert set(body["breakdown"]) >= {"distance", "load", "rating", "acceptance", "fairness", "total"}

    metrics = (await client.get("/metrics")).json()
    assert metrics["orders"]["assigned"] == 1
    assert metrics["double_assignments"] == 0

    delivered = await client.post(f"/orders/{order_id}/deliver")
    assert delivered.json()["status"] == "delivered"


async def test_dashboard_returns_partners_orders_and_metrics(client):
    await client.post(
        "/partners", json={"name": "dash", "lat": 12.9716, "lon": 77.5946}
    )
    await client.post(
        "/orders",
        json={
            "pickup_lat": 12.9716,
            "pickup_lon": 77.5946,
            "dropoff_lat": 12.98,
            "dropoff_lon": 77.60,
        },
    )
    body = (await client.get("/dashboard")).json()
    assert len(body["partners"]) == 1
    assert len(body["pending_orders"]) == 1
    assert "metrics" in body


async def test_dispatch_allocates_pending_orders(client):
    await client.post("/partners", json={"name": "d1", "lat": 12.9716, "lon": 77.5946, "capacity": 5})
    for i in range(4):
        await client.post(
            "/orders",
            json={
                "pickup_lat": 12.9716 + i * 0.0002,
                "pickup_lon": 77.5946,
                "dropoff_lat": 12.98,
                "dropoff_lon": 77.60,
            },
        )
    result = (await client.post("/dispatch?limit=10&concurrency=4")).json()
    assert result["attempted"] == 4
    assert result["assigned"] == 4
