"""The two jobs Redis does in this system.

1. ``partners:geo``  - a GEO sorted set of partner locations, so "who is near
   this pickup" is a GEOSEARCH instead of a scan plus trigonometry.
2. ``order:lock:<id>`` - SET NX PX around one order, so two workers cannot run
   the same allocation at once when a queue delivers the same message twice.

Nothing here is authoritative. The database still owns the final state: the
order update is conditional on ``status = 'pending'`` and the partner claim is
conditional on free capacity, so the lock only removes duplicated work. It is
an optimisation, not the correctness guarantee, and the README says so.
"""

from __future__ import annotations

from typing import Iterable, Sequence

from redis.asyncio import Redis

GEO_KEY = "partners:geo"


def order_lock_key(order_id: int) -> str:
    return f"order:lock:{order_id}"


class RedisLayer:
    def __init__(self, client: Redis) -> None:
        self.client = client

    @classmethod
    def from_url(cls, url: str, max_connections: int = 256) -> "RedisLayer":
        return cls(
            Redis.from_url(
                url, decode_responses=True, max_connections=max_connections
            )
        )

    async def close(self) -> None:
        await self.client.aclose()

    # ---------------------------------------------------------------- geo
    async def sync_partners(
        self, partners: Iterable[tuple[int, float, float]]
    ) -> int:
        """Replace the geo index with the given (id, lat, lon) triples."""
        await self.client.delete(GEO_KEY)
        triples = [(pid, lat, lon) for pid, lat, lon in partners]
        if not triples:
            return 0
        added = 0
        for start in range(0, len(triples), 2000):
            flat: list = []
            for pid, lat, lon in triples[start : start + 2000]:
                flat.extend([lon, lat, str(pid)])
            added += await self.client.geoadd(GEO_KEY, flat)
        return added

    async def upsert_partner(self, partner_id: int, lat: float, lon: float) -> None:
        await self.client.geoadd(GEO_KEY, [lon, lat, str(partner_id)])

    async def remove_partner(self, partner_id: int) -> None:
        await self.client.zrem(GEO_KEY, str(partner_id))

    async def nearby(
        self, lat: float, lon: float, radius_m: float, count: int = 100
    ) -> list[tuple[int, float]]:
        """(partner_id, distance_m) ordered nearest first."""
        raw = await self.client.geosearch(
            GEO_KEY,
            longitude=lon,
            latitude=lat,
            radius=radius_m,
            unit="m",
            sort="ASC",
            count=count,
            withdist=True,
        )
        return [(int(member), float(dist)) for member, dist in raw]

    # --------------------------------------------------------------- locks
    async def acquire_order_lock(self, order_id: int, ttl_ms: int, owner: str) -> bool:
        return bool(
            await self.client.set(
                order_lock_key(order_id), owner, nx=True, px=ttl_ms
            )
        )

    async def release_order_lock(self, order_id: int, owner: str) -> None:
        # Only the owner may release: compare-and-delete, so an expired lock
        # that another worker has since taken is left alone.
        key = order_lock_key(order_id)
        current = await self.client.get(key)
        if current == owner:
            await self.client.delete(key)

    async def reset(self, extra_keys: Sequence[str] = ()) -> None:
        keys = list(await self.client.keys("order:lock:*"))
        keys += list(extra_keys)
        if keys:
            await self.client.delete(*keys)
