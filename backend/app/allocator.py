"""Allocation strategies.

Three implementations of the same contract, selected by ``Settings.strategy``:

``naive``     the version most tutorials ship: read the order, find the nearest
              online partner, write both rows. No lock, no conditional update.
``pg``        Postgres only: the order row is locked FOR UPDATE, candidates come
              from a bbox-filtered haversine query, the partner is claimed with
              a conditional UPDATE, all in one transaction.
``pg_redis``  Redis GEOSEARCH for candidates plus a SET NX PX lock per order,
              and a short Postgres transaction that only writes the result.

All three share the same scorer and the same hard constraints, so the benchmark
compares the mechanism, not the policy.

This module talks to Postgres through asyncpg rather than the ORM. The ORM adds
roughly 1.5 ms per allocation on this machine, which is the same order of
magnitude as the work being measured, so the hot path uses the driver directly.
The API and CRUD layer stay on SQLAlchemy.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import asyncpg

from .config import Settings
from .geo import bbox
from .redis_layer import RedisLayer
from .scoring import Candidate, DEFAULT_WEIGHTS, Weights, explain, rank

ORDER_FOR_UPDATE_SQL = """
    SELECT id, pickup_lat, pickup_lon, vehicle_rank, status, attempts
    FROM orders
    WHERE id = $1
    FOR UPDATE
"""

ORDER_PLAIN_SQL = """
    SELECT id, pickup_lat, pickup_lon, vehicle_rank, status, attempts
    FROM orders
    WHERE id = $1
"""

# Postgres-only candidate search: a bbox prefilter the (lat, lon) btree can
# serve, then exact haversine ordering, then a LIMIT.
CANDIDATES_SQL = """
    SELECT
        id,
        rating,
        capacity,
        active_orders,
        offered,
        accepted,
        total_assignments,
        6371008.8 * 2 * asin(sqrt(
            power(sin(radians(lat - $1) / 2), 2)
            + cos(radians($1)) * cos(radians(lat))
              * power(sin(radians(lon - $2) / 2), 2)
        )) AS distance_m
    FROM partners
    WHERE status = 'online'
      AND active_orders < capacity
      AND vehicle_rank >= $3
      AND lat BETWEEN $4 AND $5
      AND lon BETWEEN $6 AND $7
    ORDER BY distance_m
    LIMIT $8
"""

# Nearest online partner, distance only. Used by the naive strategy.
NEAREST_SQL = """
    SELECT id,
           6371008.8 * 2 * asin(sqrt(
               power(sin(radians(lat - $1) / 2), 2)
               + cos(radians($1)) * cos(radians(lat))
                 * power(sin(radians(lon - $2) / 2), 2)
           )) AS distance_m
    FROM partners
    WHERE status = 'online' AND active_orders < capacity AND vehicle_rank >= $3
    ORDER BY distance_m
    LIMIT 1
"""

CANDIDATES_BY_ID_SQL = """
    SELECT id, rating, capacity, active_orders, offered, accepted, total_assignments
    FROM partners
    WHERE id = ANY($1::int[])
      AND status = 'online'
      AND active_orders < capacity
      AND vehicle_rank >= $2
"""

CLAIM_PARTNER_SQL = """
    UPDATE partners
    SET active_orders = active_orders + 1,
        total_assignments = total_assignments + 1,
        offered = offered + 1,
        accepted = accepted + 1,
        updated_at = now()
    WHERE id = $1
      AND status = 'online'
      AND active_orders < capacity
    RETURNING active_orders
"""

ASSIGN_ORDER_SQL = """
    UPDATE orders
    SET status = 'assigned',
        assigned_partner_id = $2,
        assigned_at = now(),
        attempts = attempts + 1
    WHERE id = $1
"""

ASSIGN_ORDER_GUARDED_SQL = """
    UPDATE orders
    SET status = 'assigned',
        assigned_partner_id = $2,
        assigned_at = now(),
        attempts = attempts + 1
    WHERE id = $1 AND status = 'pending'
    RETURNING id
"""

INSERT_ASSIGNMENT_SQL = """
    INSERT INTO assignments
        (order_id, partner_id, strategy, attempt, score, distance_m, latency_ms, outcome)
    VALUES ($1, $2, $3, $4, $5, $6, $7, 'assigned')
    RETURNING id
"""

BUSIEST_SQL = "SELECT COALESCE(MAX(total_assignments), 0) FROM partners"


@dataclass
class AllocationResult:
    order_id: int
    assigned: bool
    partner_id: int | None = None
    strategy: str = ""
    score: float | None = None
    distance_m: float | None = None
    latency_ms: float = 0.0
    reason: str = ""
    candidates: int = 0
    breakdown: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "assigned": self.assigned,
            "partner_id": self.partner_id,
            "strategy": self.strategy,
            "score": self.score,
            "distance_m": self.distance_m,
            "latency_ms": round(self.latency_ms, 3),
            "reason": self.reason,
            "candidates": self.candidates,
            "breakdown": self.breakdown,
        }


class Allocator:
    def __init__(
        self,
        pool: asyncpg.Pool,
        settings: Settings,
        redis_layer: RedisLayer | None = None,
        weights: Weights = DEFAULT_WEIGHTS,
    ) -> None:
        self._pool = pool
        self._settings = settings
        self._redis = redis_layer
        self._weights = weights
        self._owner = uuid.uuid4().hex[:12]

    # ------------------------------------------------------------------ api
    async def allocate(self, order_id: int, *, attempt: int = 1) -> AllocationResult:
        started = time.perf_counter()
        strategy = self._settings.strategy
        if strategy == "naive":
            result = await self._allocate_naive(order_id, attempt, started)
        elif strategy == "pg":
            result = await self._allocate_pg(order_id, attempt, started)
        elif strategy == "pg_redis":
            result = await self._allocate_pg_redis(order_id, attempt, started)
        else:  # pragma: no cover - guarded by Settings
            raise ValueError(f"unknown strategy {strategy!r}")
        result.strategy = strategy
        result.latency_ms = (time.perf_counter() - started) * 1000.0
        return result

    # ------------------------------------------------------------- helpers
    def _candidates_from_rows(
        self, rows: list[Any], distances: dict[int, float] | None = None
    ) -> list[Candidate]:
        out: list[Candidate] = []
        for row in rows:
            pid = int(row["id"])
            distance = (
                distances[pid]
                if distances is not None and pid in distances
                else float(row["distance_m"])
            )
            if distance > self._settings.search_radius_m:
                continue
            out.append(
                Candidate(
                    partner_id=pid,
                    distance_m=distance,
                    rating=float(row["rating"]),
                    active_orders=int(row["active_orders"]),
                    capacity=int(row["capacity"]),
                    offered=int(row["offered"]),
                    accepted=int(row["accepted"]),
                    total_assignments=int(row["total_assignments"]),
                )
            )
        return out

    def _pick(
        self, candidates: list[Candidate], busiest: int
    ) -> list[tuple[float, Candidate]]:
        return rank(
            candidates,
            max_distance_m=self._settings.search_radius_m,
            busiest_assignments=busiest,
            weights=self._weights,
        )

    def _bbox_params(self, order: Any) -> tuple[float, float, float, float]:
        return bbox(
            float(order["pickup_lat"]),
            float(order["pickup_lon"]),
            self._settings.search_radius_m,
        )

    async def _record(
        self, conn: asyncpg.Connection, result: AllocationResult, attempt: int
    ) -> None:
        await conn.execute(
            INSERT_ASSIGNMENT_SQL,
            result.order_id,
            result.partner_id,
            result.strategy or self._settings.strategy,
            attempt,
            result.score,
            result.distance_m,
            result.latency_ms,
        )

    # ----------------------------------------------------------- naive
    async def _allocate_naive(
        self, order_id: int, attempt: int, started: float
    ) -> AllocationResult:
        """Nearest partner, no locking, no conditional writes.

        This is the code most tutorials produce. It is correct for one worker
        and wrong for two: two deliveries of the same order both read
        ``status = 'pending'`` and both assign.
        """
        async with self._pool.acquire() as conn:
            order = await conn.fetchrow(ORDER_PLAIN_SQL, order_id)
            if order is None:
                return AllocationResult(order_id, False, reason="order not found")
            if order["status"] != "pending":
                return AllocationResult(order_id, False, reason="order already assigned")

            min_lat, max_lat, min_lon, max_lon = self._bbox_params(order)
            nearest = await conn.fetchrow(
                NEAREST_SQL,
                float(order["pickup_lat"]),
                float(order["pickup_lon"]),
                int(order["vehicle_rank"]),
            )
            if nearest is None:
                return AllocationResult(order_id, False, reason="no partner in range")
            distance = float(nearest["distance_m"])
            if distance > self._settings.search_radius_m:
                return AllocationResult(
                    order_id, False, reason="nearest partner out of range"
                )

            result = AllocationResult(
                order_id,
                True,
                partner_id=int(nearest["id"]),
                distance_m=distance,
                candidates=1,
                reason="nearest online partner",
            )
            async with conn.transaction():
                await conn.execute(ASSIGN_ORDER_SQL, order_id, result.partner_id)
                await conn.execute(
                    """
                    UPDATE partners
                    SET active_orders = active_orders + 1,
                        total_assignments = total_assignments + 1,
                        offered = offered + 1,
                        accepted = accepted + 1
                    WHERE id = $1
                    """,
                    result.partner_id,
                )
                result.latency_ms = (time.perf_counter() - started) * 1000.0
                await self._record(conn, result, attempt)
            return result

    # -------------------------------------------------------------- pg
    async def _allocate_pg(
        self, order_id: int, attempt: int, started: float
    ) -> AllocationResult:
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                order = await conn.fetchrow(ORDER_FOR_UPDATE_SQL, order_id)
                if order is None:
                    return AllocationResult(order_id, False, reason="order not found")
                if order["status"] != "pending":
                    # The row lock made this the single winner; everyone else
                    # sees the committed status and backs off.
                    return AllocationResult(
                        order_id, False, reason="order already assigned"
                    )

                min_lat, max_lat, min_lon, max_lon = self._bbox_params(order)
                rows = await conn.fetch(
                    CANDIDATES_SQL,
                    float(order["pickup_lat"]),
                    float(order["pickup_lon"]),
                    int(order["vehicle_rank"]),
                    min_lat,
                    max_lat,
                    min_lon,
                    max_lon,
                    self._settings.max_candidates,
                )
                candidates = self._candidates_from_rows(rows)
                if not candidates:
                    return AllocationResult(order_id, False, reason="no partner in range")

                busiest = int(await conn.fetchval(BUSIEST_SQL) or 0)
                ranked = self._pick(candidates, busiest)

                chosen: Candidate | None = None
                chosen_score = 0.0
                for candidate_score, candidate in ranked[:5]:
                    claimed = await conn.fetchrow(
                        CLAIM_PARTNER_SQL, candidate.partner_id
                    )
                    if claimed is not None:
                        chosen, chosen_score = candidate, candidate_score
                        break
                if chosen is None:
                    return AllocationResult(
                        order_id,
                        False,
                        reason="all candidates taken concurrently",
                        candidates=len(candidates),
                    )

                await conn.execute(ASSIGN_ORDER_SQL, order_id, chosen.partner_id)
                result = AllocationResult(
                    order_id,
                    True,
                    partner_id=chosen.partner_id,
                    score=chosen_score,
                    distance_m=chosen.distance_m,
                    candidates=len(candidates),
                    reason="scored allocation",
                    breakdown=explain(
                        chosen,
                        max_distance_m=self._settings.search_radius_m,
                        busiest_assignments=busiest,
                        weights=self._weights,
                    ),
                )
                result.latency_ms = (time.perf_counter() - started) * 1000.0
                await self._record(conn, result, attempt)
                return result

    # -------------------------------------------------------- pg + redis
    async def _allocate_pg_redis(
        self, order_id: int, attempt: int, started: float
    ) -> AllocationResult:
        if self._redis is None:  # pragma: no cover - wiring error
            raise RuntimeError("pg_redis strategy needs a RedisLayer")

        redis = self._redis
        if not await redis.acquire_order_lock(
            order_id, self._settings.order_lock_ttl_ms, self._owner
        ):
            return AllocationResult(
                order_id, False, reason="another worker holds this order"
            )

        try:
            async with self._pool.acquire() as conn:
                order = await conn.fetchrow(ORDER_PLAIN_SQL, order_id)
                if order is None:
                    return AllocationResult(order_id, False, reason="order not found")
                if order["status"] != "pending":
                    return AllocationResult(
                        order_id, False, reason="order already assigned"
                    )

                lat, lon = float(order["pickup_lat"]), float(order["pickup_lon"])
                nearby = await redis.nearby(
                    lat, lon, self._settings.search_radius_m, self._settings.max_candidates
                )
                if not nearby:
                    return AllocationResult(order_id, False, reason="no partner in range")

                distances = {pid: dist for pid, dist in nearby}
                rows = await conn.fetch(
                    CANDIDATES_BY_ID_SQL, list(distances), int(order["vehicle_rank"])
                )
                candidates = self._candidates_from_rows(rows, distances)
                if not candidates:
                    return AllocationResult(order_id, False, reason="no partner in range")

                busiest = int(await conn.fetchval(BUSIEST_SQL) or 0)
                ranked = self._pick(candidates, busiest)

                chosen: Candidate | None = None
                chosen_score = 0.0
                async with conn.transaction():
                    for candidate_score, candidate in ranked[:5]:
                        claimed = await conn.fetchrow(
                            CLAIM_PARTNER_SQL, candidate.partner_id
                        )
                        if claimed is not None:
                            chosen, chosen_score = candidate, candidate_score
                            break
                    if chosen is None:
                        return AllocationResult(
                            order_id,
                            False,
                            reason="all candidates taken concurrently",
                            candidates=len(candidates),
                        )

                    # Authoritative guard: the conditional update decides the
                    # winner even if two workers somehow got past the lock.
                    guarded = await conn.fetchrow(
                        ASSIGN_ORDER_GUARDED_SQL, order_id, chosen.partner_id
                    )
                    if guarded is None:
                        raise _OrderGone()

                    result = AllocationResult(
                        order_id,
                        True,
                        partner_id=chosen.partner_id,
                        score=chosen_score,
                        distance_m=chosen.distance_m,
                        candidates=len(candidates),
                        reason="scored allocation",
                        breakdown=explain(
                            chosen,
                            max_distance_m=self._settings.search_radius_m,
                            busiest_assignments=busiest,
                            weights=self._weights,
                        ),
                    )
                    result.latency_ms = (time.perf_counter() - started) * 1000.0
                    await self._record(conn, result, attempt)
                    return result
        except _OrderGone:
            return AllocationResult(order_id, False, reason="order already assigned")
        finally:
            await redis.release_order_lock(order_id, self._owner)


class _OrderGone(Exception):
    """Raised inside the transaction so the partner claim rolls back too."""
