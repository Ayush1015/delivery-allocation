"""Order and partner operations that are not the allocation algorithm itself."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .geo import vehicle_rank
from .redis_layer import RedisLayer


async def create_partner(
    sessions: async_sessionmaker[AsyncSession],
    redis_layer: RedisLayer | None,
    *,
    name: str,
    lat: float,
    lon: float,
    zone: str = "central",
    vehicle: str = "bike",
    rating: float = 4.5,
    capacity: int = 1,
    status: str = "online",
) -> dict[str, Any]:
    async with sessions() as session:
        row = (
            await session.execute(
                text(
                    """
                    INSERT INTO partners
                        (name, lat, lon, zone, vehicle, vehicle_rank, rating, capacity, status)
                    VALUES
                        (:name, :lat, :lon, :zone, :vehicle, :vehicle_rank, :rating, :capacity, :status)
                    RETURNING id, name, lat, lon, zone, vehicle, rating, capacity, status,
                              active_orders, total_assignments
                    """
                ),
                {
                    "name": name,
                    "lat": lat,
                    "lon": lon,
                    "zone": zone,
                    "vehicle": vehicle,
                    "vehicle_rank": vehicle_rank(vehicle),
                    "rating": rating,
                    "capacity": capacity,
                    "status": status,
                },
            )
        ).mappings().one()
        await session.commit()
    if redis_layer is not None:
        await redis_layer.upsert_partner(int(row["id"]), lat, lon)
    return dict(row)


async def set_partner_status(
    sessions: async_sessionmaker[AsyncSession],
    redis_layer: RedisLayer | None,
    partner_id: int,
    status: str,
) -> dict[str, Any] | None:
    if status not in ("online", "offline", "busy"):
        raise ValueError("status must be online, offline or busy")
    async with sessions() as session:
        row = (
            await session.execute(
                text(
                    """
                    UPDATE partners SET status = :status, updated_at = now()
                    WHERE id = :partner_id
                    RETURNING id, name, lat, lon, status, active_orders, capacity
                    """
                ),
                {"status": status, "partner_id": partner_id},
            )
        ).mappings().first()
        await session.commit()
    if row is None:
        return None
    if redis_layer is not None:
        if status == "offline":
            # Offline partners leave the geo index entirely, so they never
            # reach the candidate set.
            await redis_layer.remove_partner(partner_id)
        elif status == "online":
            await redis_layer.upsert_partner(partner_id, float(row["lat"]), float(row["lon"]))
    return dict(row)


async def create_order(
    sessions: async_sessionmaker[AsyncSession],
    *,
    external_ref: str,
    pickup_lat: float,
    pickup_lon: float,
    dropoff_lat: float,
    dropoff_lon: float,
    zone: str = "central",
    vehicle: str = "bike",
    priority: int = 0,
) -> dict[str, Any]:
    async with sessions() as session:
        row = (
            await session.execute(
                text(
                    """
                    INSERT INTO orders
                        (external_ref, pickup_lat, pickup_lon, dropoff_lat, dropoff_lon,
                         zone, vehicle_rank, priority, status)
                    VALUES
                        (:external_ref, :pickup_lat, :pickup_lon, :dropoff_lat, :dropoff_lon,
                         :zone, :vehicle_rank, :priority, 'pending')
                    RETURNING id, external_ref, status, created_at
                    """
                ),
                {
                    "external_ref": external_ref,
                    "pickup_lat": pickup_lat,
                    "pickup_lon": pickup_lon,
                    "dropoff_lat": dropoff_lat,
                    "dropoff_lon": dropoff_lon,
                    "zone": zone,
                    "vehicle_rank": vehicle_rank(vehicle),
                    "priority": priority,
                },
            )
        ).mappings().one()
        await session.commit()
    return dict(row)


async def decline_assignment(
    sessions: async_sessionmaker[AsyncSession],
    redis_layer: RedisLayer | None,
    order_id: int,
    partner_id: int,
) -> dict[str, Any]:
    """Partner declined or went offline mid-assignment: put the order back."""
    async with sessions() as session:
        async with session.begin():
            await session.execute(
                text(
                    """
                    UPDATE assignments SET outcome = 'declined'
                    WHERE order_id = :order_id AND partner_id = :partner_id
                      AND outcome = 'assigned'
                    """
                ),
                {"order_id": order_id, "partner_id": partner_id},
            )
            await session.execute(
                text(
                    """
                    UPDATE partners
                    SET active_orders = GREATEST(active_orders - 1, 0),
                        accepted = GREATEST(accepted - 1, 0),
                        updated_at = now()
                    WHERE id = :partner_id
                    """
                ),
                {"partner_id": partner_id},
            )
            row = (
                await session.execute(
                    text(
                        """
                        UPDATE orders
                        SET status = 'pending', assigned_partner_id = NULL, assigned_at = NULL
                        WHERE id = :order_id AND assigned_partner_id = :partner_id
                        RETURNING id, status
                        """
                    ),
                    {"order_id": order_id, "partner_id": partner_id},
                )
            ).mappings().first()
    return dict(row) if row else {"id": order_id, "status": "unchanged"}


async def deliver_order(
    sessions: async_sessionmaker[AsyncSession],
    redis_layer: RedisLayer | None,
    order_id: int,
) -> dict[str, Any]:
    async with sessions() as session:
        async with session.begin():
            row = (
                await session.execute(
                    text(
                        """
                        UPDATE orders SET status = 'delivered'
                        WHERE id = :order_id AND status = 'assigned'
                        RETURNING id, status, assigned_partner_id
                        """
                    ),
                    {"order_id": order_id},
                )
            ).mappings().first()
            if row is not None and row["assigned_partner_id"] is not None:
                await session.execute(
                    text(
                        """
                        UPDATE partners
                        SET active_orders = GREATEST(active_orders - 1, 0),
                            updated_at = now()
                        WHERE id = :partner_id
                        """
                    ),
                    {"partner_id": row["assigned_partner_id"]},
                )
    return dict(row) if row else {"id": order_id, "status": "unchanged"}


async def pending_order_ids(
    sessions: async_sessionmaker[AsyncSession], limit: int = 50
) -> list[int]:
    async with sessions() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id FROM orders
                    WHERE status = 'pending'
                    ORDER BY priority DESC, created_at ASC
                    LIMIT :limit
                    """
                ),
                {"limit": limit},
            )
        ).scalars().all()
    return [int(r) for r in rows]


async def dashboard(sessions: async_sessionmaker[AsyncSession], limit: int = 40) -> dict[str, Any]:
    async with sessions() as session:
        partners = (
            await session.execute(
                text(
                    """
                    SELECT id, name, lat, lon, zone, vehicle, rating, capacity,
                           active_orders, status, total_assignments, offered, accepted
                    FROM partners ORDER BY id LIMIT 5000
                    """
                )
            )
        ).mappings().all()
        pending = (
            await session.execute(
                text(
                    """
                    SELECT id, external_ref, pickup_lat, pickup_lon, zone, created_at
                    FROM orders WHERE status = 'pending'
                    ORDER BY created_at DESC LIMIT :limit
                    """
                ),
                {"limit": limit},
            )
        ).mappings().all()
        recent = (
            await session.execute(
                text(
                    """
                    SELECT a.id, a.order_id, a.partner_id, p.name AS partner_name,
                           a.strategy, a.distance_m, a.latency_ms, a.outcome, a.created_at
                    FROM assignments a JOIN partners p ON p.id = a.partner_id
                    ORDER BY a.id DESC LIMIT :limit
                    """
                ),
                {"limit": limit},
            )
        ).mappings().all()
    return {
        "partners": [dict(r) for r in partners],
        "pending_orders": [dict(r) for r in pending],
        "recent_assignments": [dict(r) for r in recent],
    }


async def metrics(sessions: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    async with sessions() as session:
        status_rows = (
            await session.execute(
                text("SELECT status, count(*) AS n FROM orders GROUP BY status")
            )
        ).mappings().all()
        by_status = {r["status"]: int(r["n"]) for r in status_rows}

        latency = (
            await session.execute(
                text(
                    """
                    SELECT
                        percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) AS p50,
                        percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95,
                        count(*) AS n
                    FROM assignments WHERE outcome = 'assigned'
                    """
                )
            )
        ).mappings().one()

        duplicates = await session.scalar(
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
        over_capacity = await session.scalar(
            text("SELECT count(*) FROM partners WHERE active_orders > capacity")
        )
        online = await session.scalar(
            text("SELECT count(*) FROM partners WHERE status = 'online'")
        )
        last_minute = await session.scalar(
            text(
                "SELECT count(*) FROM assignments WHERE created_at > now() - interval '60 seconds'"
            )
        )
    return {
        "orders": by_status,
        "partners_online": int(online or 0),
        "p50_latency_ms": round(float(latency["p50"] or 0), 2),
        "p95_latency_ms": round(float(latency["p95"] or 0), 2),
        "assignments": int(latency["n"] or 0),
        "double_assignments": int(duplicates or 0),
        "over_capacity_partners": int(over_capacity or 0),
        "assignments_last_minute": int(last_minute or 0),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
