"""The tests that matter: what happens when the same order is dispatched twice.

Every queue worth using is at-least-once, so the allocator has to survive
duplicate deliveries, two workers racing for the same partner, and a partner
going offline in the middle. These run against real Postgres and real Redis.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text

from app import service
from app.seed import Scenario, load_scenario, sync_redis_geo


async def _duplicates(sessions) -> int:
    async with sessions() as session:
        return int(
            await session.scalar(
                text(
                    """
                    SELECT count(*) FROM (
                        SELECT order_id FROM assignments
                        WHERE outcome = 'assigned'
                        GROUP BY order_id HAVING count(*) > 1
                    ) d
                    """
                )
            )
        )


async def _capacity_violations(sessions) -> int:
    async with sessions() as session:
        return int(
            await session.scalar(
                text("SELECT count(*) FROM partners WHERE active_orders > capacity")
            )
        )


async def _assigned_orders(sessions) -> int:
    async with sessions() as session:
        return int(
            await session.scalar(text("SELECT count(*) FROM orders WHERE status = 'assigned'"))
        )


@pytest.mark.parametrize("strategy", ["pg", "pg_redis"])
async def test_duplicate_dispatch_never_double_assigns(
    sessions, redis_layer, allocator_factory, strategy
):
    scenario = Scenario(seed=11, partners=200, orders=60)
    await load_scenario(sessions, scenario)
    await sync_redis_geo(sessions, redis_layer)
    async with sessions() as session:
        ids = [
            int(r)
            for r in (
                await session.execute(text("SELECT id FROM orders ORDER BY id"))
            ).scalars()
        ]

    allocator = allocator_factory(strategy)
    # Three workers each get the same message for every order.
    tasks = [allocator.allocate(order_id) for order_id in ids for _ in range(3)]
    results = await asyncio.gather(*tasks)

    winners = sum(1 for r in results if r.assigned)
    losers = [r for r in results if not r.assigned]
    assert await _duplicates(sessions) == 0
    assert await _capacity_violations(sessions) == 0
    # Every order lands on exactly one partner, and only supply can refuse it.
    assert await _assigned_orders(sessions) == winners
    assert all(
        r.reason
        in {
            "order already assigned",
            "no partner in range",
            "all candidates taken concurrently",
            "another worker holds this order",
        }
        for r in losers
    ), {r.reason for r in losers}
    assert winners >= len(ids) - 5


async def test_naive_strategy_double_assigns_under_the_same_load(
    sessions, redis_layer, allocator_factory
):
    """This is the bug the pg and pg_redis strategies exist to prevent.

    The naive path reads the order status and writes it back without a lock, so
    two concurrent deliveries of the same message both see 'pending'. If this
    ever stops reproducing, the benchmark claim about naive needs revisiting.
    """
    scenario = Scenario(seed=12, partners=200, orders=40)
    await load_scenario(sessions, scenario)
    allocator = allocator_factory("naive")
    async with sessions() as session:
        ids = [
            int(r)
            for r in (
                await session.execute(text("SELECT id FROM orders ORDER BY id"))
            ).scalars()
        ]

    for _ in range(3):
        tasks = [allocator.allocate(order_id) for order_id in ids for _ in range(4)]
        await asyncio.gather(*tasks)
        if await _duplicates(sessions) > 0:
            return
    pytest.fail("naive strategy produced no double assignment; the race did not reproduce")


async def test_two_orders_racing_for_one_partner(sessions, redis_layer, allocator_factory):
    await service.create_partner(
        sessions, redis_layer, name="only-one", lat=12.9716, lon=77.5946, capacity=1
    )
    orders = [
        await service.create_order(
            sessions,
            external_ref=f"race-{i}",
            pickup_lat=12.9716 + i * 0.0001,
            pickup_lon=77.5946,
            dropoff_lat=12.98,
            dropoff_lon=77.60,
        )
        for i in range(8)
    ]
    allocator = allocator_factory("pg_redis")
    results = await asyncio.gather(*(allocator.allocate(o["id"]) for o in orders))
    assert sum(1 for r in results if r.assigned) == 1
    assert await _capacity_violations(sessions) == 0


async def test_partner_going_offline_mid_assignment_triggers_reassignment(
    sessions, redis_layer, allocator_factory
):
    first = await service.create_partner(
        sessions, redis_layer, name="flaky", lat=12.9716, lon=77.5946
    )
    second = await service.create_partner(
        sessions, redis_layer, name="backup", lat=12.9800, lon=77.6000
    )
    order = await service.create_order(
        sessions,
        external_ref="offline-mid",
        pickup_lat=12.9716,
        pickup_lon=77.5946,
        dropoff_lat=12.99,
        dropoff_lon=77.61,
    )
    allocator = allocator_factory("pg_redis")
    result = await allocator.allocate(order["id"])
    assert result.partner_id == first["id"]

    # The partner app dies: status goes offline and the order is released.
    await service.set_partner_status(sessions, redis_layer, first["id"], "offline")
    await service.decline_assignment(sessions, redis_layer, order["id"], first["id"])

    retry = await allocator.allocate(order["id"], attempt=2)
    assert retry.assigned
    assert retry.partner_id == second["id"]


async def test_redis_lock_blocks_a_second_worker_while_held(
    sessions, redis_layer, allocator_factory
):
    await service.create_partner(sessions, redis_layer, name="solo", lat=12.9716, lon=77.5946)
    order = await service.create_order(
        sessions,
        external_ref="locked",
        pickup_lat=12.9716,
        pickup_lon=77.5946,
        dropoff_lat=12.98,
        dropoff_lon=77.60,
    )
    allocator = allocator_factory("pg_redis")
    # Simulate another worker mid-allocation for this order.
    held = await redis_layer.acquire_order_lock(order["id"], 3000, "other-worker")
    assert held
    result = await allocator.allocate(order["id"])
    assert not result.assigned
    assert result.reason == "another worker holds this order"
    await redis_layer.release_order_lock(order["id"], "other-worker")
    assert (await allocator.allocate(order["id"])).assigned
