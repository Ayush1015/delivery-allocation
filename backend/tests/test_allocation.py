from __future__ import annotations

import pytest
from sqlalchemy import text

from app import service
from app.seed import Scenario, load_scenario, sync_redis_geo

STRATEGIES = ["naive", "pg", "pg_redis"]


async def add_partner(sessions, redis_layer, **kwargs):
    return await service.create_partner(
        sessions,
        redis_layer,
        name=kwargs.pop("name", "p1"),
        lat=kwargs.pop("lat", 12.9716),
        lon=kwargs.pop("lon", 77.5946),
        **kwargs,
    )


async def add_order(sessions, **kwargs):
    payload = dict(
        external_ref=kwargs.pop("external_ref", "o1"),
        pickup_lat=kwargs.pop("pickup_lat", 12.9716),
        pickup_lon=kwargs.pop("pickup_lon", 77.5946),
        dropoff_lat=12.98,
        dropoff_lon=77.60,
    )
    payload.update(kwargs)
    return await service.create_order(sessions, **payload)


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_each_strategy_assigns_a_nearby_partner(
    sessions, redis_layer, allocator_factory, strategy
):
    partner = await add_partner(sessions, redis_layer)
    order = await add_order(sessions)
    result = await allocator_factory(strategy).allocate(order["id"])
    assert result.assigned
    assert result.partner_id == partner["id"]
    assert result.latency_ms > 0


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_offline_partner_is_never_chosen(
    sessions, redis_layer, allocator_factory, strategy
):
    await add_partner(sessions, redis_layer, name="offline", status="offline")
    order = await add_order(sessions)
    result = await allocator_factory(strategy).allocate(order["id"])
    assert not result.assigned
    assert result.reason == "no partner in range"


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_partner_outside_radius_is_not_used(
    sessions, redis_layer, allocator_factory, strategy
):
    await add_partner(sessions, redis_layer, lat=13.30, lon=77.90)  # ~45 km away
    order = await add_order(sessions)
    result = await allocator_factory(strategy).allocate(order["id"])
    assert not result.assigned


@pytest.mark.parametrize("strategy", STRATEGIES)
async def test_vehicle_constraint_respected(
    sessions, redis_layer, allocator_factory, strategy
):
    await add_partner(sessions, redis_layer, name="bike", vehicle="bike")
    order = await add_order(sessions, vehicle="car")
    result = await allocator_factory(strategy).allocate(order["id"])
    assert not result.assigned


async def test_capacity_is_not_exceeded(sessions, redis_layer, allocator_factory):
    partner = await add_partner(sessions, redis_layer, capacity=1)
    first = await add_order(sessions, external_ref="o1")
    second = await add_order(sessions, external_ref="o2", pickup_lat=12.9720)
    allocator = allocator_factory("pg")
    assert (await allocator.allocate(first["id"])).assigned
    result = await allocator.allocate(second["id"])
    assert not result.assigned
    async with sessions() as session:
        active = await session.scalar(
            text("SELECT active_orders FROM partners WHERE id = :id"), {"id": partner["id"]}
        )
    assert active == 1


async def test_decline_returns_order_to_pending(sessions, redis_layer, allocator_factory):
    partner = await add_partner(sessions, redis_layer)
    order = await add_order(sessions)
    allocator = allocator_factory("pg")
    assert (await allocator.allocate(order["id"])).assigned
    await service.decline_assignment(sessions, redis_layer, order["id"], partner["id"])
    async with sessions() as session:
        status = await session.scalar(
            text("SELECT status FROM orders WHERE id = :id"), {"id": order["id"]}
        )
        active = await session.scalar(
            text("SELECT active_orders FROM partners WHERE id = :id"), {"id": partner["id"]}
        )
    assert status == "pending"
    assert active == 0
    assert (await allocator.allocate(order["id"])).assigned


async def test_deliver_frees_capacity(sessions, redis_layer, allocator_factory):
    partner = await add_partner(sessions, redis_layer)
    order = await add_order(sessions)
    allocator = allocator_factory("pg")
    await allocator.allocate(order["id"])
    await service.deliver_order(sessions, redis_layer, order["id"])
    async with sessions() as session:
        active = await session.scalar(
            text("SELECT active_orders FROM partners WHERE id = :id"), {"id": partner["id"]}
        )
    assert active == 0


async def test_second_allocation_of_same_order_is_skipped(
    sessions, redis_layer, allocator_factory
):
    await add_partner(sessions, redis_layer)
    order = await add_order(sessions)
    allocator = allocator_factory("pg")
    assert (await allocator.allocate(order["id"])).assigned
    second = await allocator.allocate(order["id"])
    assert not second.assigned
    assert second.reason == "order already assigned"


async def test_redis_geo_index_matches_online_partners(sessions, redis_layer):
    scenario = Scenario(seed=7, partners=40, orders=0)
    await load_scenario(sessions, scenario)
    async with sessions() as session:
        online = await session.scalar(
            text("SELECT count(*) FROM partners WHERE status = 'online'")
        )
    added = await sync_redis_geo(sessions, redis_layer)
    assert added == online
    assert await redis_layer.client.zcard("partners:geo") == online
    nearby = await redis_layer.nearby(12.9716, 77.5946, 20000, count=100)
    assert len(nearby) == online
    # Distances come back in metres and are ordered nearest first.
    assert all(a[1] <= b[1] for a, b in zip(nearby, nearby[1:]))
