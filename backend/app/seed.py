"""Seeded synthetic city: partners scattered around Bengaluru plus orders.

The same seed always produces the same data, which is what makes the benchmark
comparable across strategies and reproducible on someone else's machine.
"""

from __future__ import annotations

import asyncio
import math
import random
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .geo import vehicle_rank

CENTER_LAT = 12.9716
CENTER_LON = 77.5946
ZONES = ("central", "north", "south", "east", "west")


@dataclass(frozen=True)
class Scenario:
    seed: int
    partners: int
    orders: int

    @property
    def name(self) -> str:
        return f"seed{self.seed}-p{self.partners}-o{self.orders}"


def _jitter_point(rng: random.Random, spread_km: float) -> tuple[float, float]:
    # Uniform over a disc: sqrt of the radius keeps the density even.
    radius = spread_km * 1000 * math.sqrt(rng.random())
    angle = rng.uniform(0, 2 * math.pi)
    dlat = (radius * math.cos(angle)) / 111_320.0
    dlon = (radius * math.sin(angle)) / (111_320.0 * math.cos(math.radians(CENTER_LAT)))
    return CENTER_LAT + dlat, CENTER_LON + dlon


def build_partners(scenario: Scenario, spread_km: float = 12.0) -> list[dict]:
    rng = random.Random(scenario.seed * 7919 + 1)
    rows = []
    for i in range(scenario.partners):
        lat, lon = _jitter_point(rng, spread_km)
        vehicle = rng.choices(
            ["bike", "scooter", "car"], weights=[0.6, 0.3, 0.1], k=1
        )[0]
        rows.append(
            {
                "name": f"partner-{i:05d}",
                "lat": lat,
                "lon": lon,
                "zone": rng.choice(ZONES),
                "vehicle": vehicle,
                "vehicle_rank": vehicle_rank(vehicle),
                "rating": round(rng.gauss(4.4, 0.35), 2),
                "capacity": rng.choices([1, 2, 3], weights=[0.7, 0.25, 0.05], k=1)[0],
                "status": "online" if rng.random() > 0.08 else "offline",
                # A little history so the acceptance signal has something to read.
                "offered": rng.randint(0, 40),
            }
        )
    for row in rows:
        row["accepted"] = int(row["offered"] * rng.uniform(0.55, 0.98))
        row["total_assignments"] = row["accepted"]
        row["rating"] = min(max(row["rating"], 3.2), 5.0)
    return rows


def build_orders(scenario: Scenario, spread_km: float = 10.0) -> list[dict]:
    rng = random.Random(scenario.seed * 104729 + 7)
    rows = []
    for i in range(scenario.orders):
        plat, plon = _jitter_point(rng, spread_km)
        dlat, dlon = _jitter_point(rng, 4.0)
        vehicle = rng.choices(
            ["bike", "scooter", "car"], weights=[0.65, 0.25, 0.10], k=1
        )[0]
        rows.append(
            {
                "external_ref": f"order-{i:06d}",
                "pickup_lat": plat,
                "pickup_lon": plon,
                "dropoff_lat": dlat,
                "dropoff_lon": dlon,
                "zone": rng.choice(ZONES),
                "vehicle_rank": vehicle_rank(vehicle),
                "priority": 1 if rng.random() < 0.05 else 0,
            }
        )
    return rows


async def load_scenario(
    sessions: async_sessionmaker[AsyncSession],
    scenario: Scenario,
    spread_km: float = 12.0,
) -> tuple[int, int]:
    """Replace the contents of the tables with this scenario's data."""
    partners = build_partners(scenario, spread_km)
    orders = build_orders(scenario)
    async with sessions() as session:
        async with session.begin():
            await session.execute(text("TRUNCATE assignments, orders, partners RESTART IDENTITY"))
            if partners:
                await session.execute(
                    text(
                        """
                    INSERT INTO partners
                        (name, lat, lon, zone, vehicle, vehicle_rank, rating, capacity,
                         status, offered, accepted, total_assignments)
                    VALUES
                        (:name, :lat, :lon, :zone, :vehicle, :vehicle_rank, :rating, :capacity,
                         :status, :offered, :accepted, :total_assignments)
                    """
                    ),
                    partners,
                )
            if orders:
                await session.execute(
                    text(
                        """
                    INSERT INTO orders
                        (external_ref, pickup_lat, pickup_lon, dropoff_lat, dropoff_lon,
                         zone, vehicle_rank, priority, status)
                    VALUES
                        (:external_ref, :pickup_lat, :pickup_lon, :dropoff_lat, :dropoff_lon,
                         :zone, :vehicle_rank, :priority, 'pending')
                    """
                    ),
                    orders,
                )
    return len(partners), len(orders)


async def sync_redis_geo(sessions: async_sessionmaker[AsyncSession], redis_layer) -> int:
    async with sessions() as session:
        rows = (
            await session.execute(
                text("SELECT id, lat, lon FROM partners WHERE status = 'online'")
            )
        ).mappings().all()
    return await redis_layer.sync_partners(
        (int(r["id"]), float(r["lat"]), float(r["lon"])) for r in rows
    )


if __name__ == "__main__":  # pragma: no cover - manual helper
    from .config import Settings
    from .db import make_engine, make_session_factory
    from .redis_layer import RedisLayer

    async def main() -> None:
        settings = Settings()
        engine = make_engine(settings)
        sessions = make_session_factory(engine)
        scenario = Scenario(seed=42, partners=500, orders=200)
        p, o = await load_scenario(sessions, scenario)
        layer = RedisLayer.from_url(settings.redis_url)
        added = await sync_redis_geo(sessions, layer)
        print(f"loaded {p} partners, {o} orders, {added} geo entries")
        await layer.close()
        await engine.dispose()

    asyncio.run(main())
