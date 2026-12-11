"""Benchmark harness: three allocation strategies, same scenario, real numbers.

Phase A - dispatch. Every order is allocated once, one at a time, so the
latency percentiles are service time and not queueing. Seven orders in ten are
delivered straight after assignment, which keeps partner capacity in play the
way it is in a live system.

Phase B - duplicate delivery. A sample of orders is put back to pending and
then delivered to three workers at once. This is the at-least-once case, and it
is where the naive strategy breaks.

Phase C - declines. Partners decline a share of assignments and the order is
re-allocated, which measures the retry path.

Run:  python bench/simulate.py --partners 1000 --orders 3000 --label p1k
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import random
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from sqlalchemy import text  # noqa: E402

from app.allocator import Allocator  # noqa: E402
from app.config import Settings  # noqa: E402
from app.db import (  # noqa: E402
    create_schema,
    drop_schema,
    make_engine,
    make_pg_pool,
    make_session_factory,
)
from app.redis_layer import RedisLayer  # noqa: E402
from app.seed import Scenario, load_scenario, sync_redis_geo  # noqa: E402

STRATEGIES = ("naive", "pg", "pg_redis")
DELIVER_MODULO = 10
DELIVER_KEEP = 7
DUPLICATE_SAMPLE_CAP = 400


@dataclass
class StrategyResult:
    strategy: str
    partners: int
    orders: int
    open_assigned: int
    delivered: int
    assigned_pct: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    mean_ms: float
    orders_per_min: float
    dispatch_seconds: float
    avg_distance_m: float
    p95_distance_m: float
    avg_candidates: float
    double_assignments: int
    capacity_violations: int
    active_partners: int
    top_decile_share: float
    duplicate_attempts: int
    declines: int
    reassigned_after_decline: int
    unassigned_reasons: dict


async def _deliver(pool, order_id: int) -> None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE orders SET status = 'delivered' "
            "WHERE id = $1 AND status = 'assigned' RETURNING assigned_partner_id",
            order_id,
        )
        if row and row["assigned_partner_id"] is not None:
            await conn.execute(
                "UPDATE partners SET active_orders = GREATEST(active_orders - 1, 0) "
                "WHERE id = $1",
                row["assigned_partner_id"],
            )


async def _stats(pool) -> dict:
    async with pool.acquire() as conn:
        duplicates = int(
            await conn.fetchval(
                """
                SELECT count(*) FROM (
                    SELECT order_id FROM assignments
                    WHERE outcome = 'assigned'
                    GROUP BY order_id HAVING count(*) > 1
                ) d
                """
            )
        )
        violations = int(
            await conn.fetchval(
                "SELECT count(*) FROM partners WHERE active_orders > capacity"
            )
        )
        rows = await conn.fetch(
            """
            SELECT count(a.id) AS n
            FROM partners p
            LEFT JOIN assignments a
                   ON a.partner_id = p.id AND a.outcome = 'assigned'
            GROUP BY p.id
            """
        )
    loads = sorted((int(r["n"]) for r in rows), reverse=True)
    active = [n for n in loads if n > 0]
    total = sum(active)
    # Concentration among partners that got work: if the busiest tenth of the
    # working partners takes half the orders, the policy is not spreading work.
    top = max(1, len(active) // 10)
    share = (sum(active[:top]) / total) if total else 0.0
    return {
        "double_assignments": duplicates,
        "capacity_violations": violations,
        "active_partners": len(active),
        "top_decile_share": round(share, 4),
    }


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    idx = min(len(values) - 1, int(round(p * (len(values) - 1))))
    return round(values[idx], 2)


async def run_strategy(
    strategy: str,
    scenario: Scenario,
    *,
    duplicates_per_order: int,
    decline_rate: float,
    settings_kwargs: dict,
) -> StrategyResult:
    settings = Settings(strategy=strategy, **settings_kwargs)
    engine = make_engine(settings)
    sessions = make_session_factory(engine)
    # Fresh schema every run, so an index added to the models is actually
    # present in the measurement rather than only in the source.
    await drop_schema(engine)
    await create_schema(engine)
    await load_scenario(sessions, scenario)
    pool = await make_pg_pool(settings, min_size=8, max_size=16)

    redis_layer = RedisLayer.from_url(settings.redis_url)
    await redis_layer.client.flushdb()
    await sync_redis_geo(sessions, redis_layer)
    allocator = Allocator(pool, settings, redis_layer)

    async with sessions() as session:
        order_ids = [
            int(r)
            for r in (
                await session.execute(text("SELECT id FROM orders ORDER BY id"))
            ).scalars()
        ]

    # ---------------------------------------------------------- phase A
    latencies: list[float] = []
    distances: list[float] = []
    candidate_counts: list[int] = []
    reasons: dict[str, int] = {}
    assigned_ids: list[int] = []
    started = time.perf_counter()
    for order_id in order_ids:
        result = await allocator.allocate(order_id)
        latencies.append(result.latency_ms)
        if result.assigned:
            assigned_ids.append(order_id)
            distances.append(result.distance_m or 0.0)
            candidate_counts.append(result.candidates)
            if order_id % DELIVER_MODULO < DELIVER_KEEP:
                await _deliver(pool, order_id)
        else:
            reasons[result.reason] = reasons.get(result.reason, 0) + 1
    dispatch_seconds = time.perf_counter() - started

    # ---------------------------------------------------------- phase B
    async with pool.acquire() as conn:
        sample_size = max(100, min(DUPLICATE_SAMPLE_CAP, scenario.orders // 5))
        still_assigned = await conn.fetch(
            "SELECT id FROM orders WHERE status = 'assigned' ORDER BY id LIMIT $1",
            sample_size,
        )
        sample = [int(r["id"]) for r in still_assigned]
        if sample:
            reset = await conn.fetch(
                """
                UPDATE orders
                SET status = 'pending', assigned_partner_id = NULL, assigned_at = NULL
                WHERE id = ANY($1::bigint[]) AND status = 'assigned'
                RETURNING assigned_partner_id
                """,
                sample,
            )
            freed = [r[0] for r in reset if r[0] is not None]
            if freed:
                await conn.execute(
                    "UPDATE partners p SET active_orders = GREATEST(p.active_orders - 1, 0) "
                    "FROM unnest($1::int[]) x(id) WHERE p.id = x.id",
                    freed,
                )
            await conn.execute(
                "DELETE FROM assignments WHERE order_id = ANY($1::bigint[])", sample
            )

    semaphore = asyncio.Semaphore(32)

    async def duplicate_dispatch(order_id: int) -> None:
        async with semaphore:
            await asyncio.gather(
                *(allocator.allocate(order_id) for _ in range(duplicates_per_order))
            )

    await asyncio.gather(*(duplicate_dispatch(oid) for oid in sample))
    stats = await _stats(pool)

    # ---------------------------------------------------------- phase C
    declines = 0
    reassigned = 0
    if decline_rate > 0:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT DISTINCT ON (order_id) order_id, partner_id
                FROM assignments WHERE outcome = 'assigned'
                ORDER BY order_id, id DESC
                """
            )
        rng = random.Random(99)
        chosen = [r for r in rows if rng.random() < decline_rate]
        for row in chosen:
            declines += 1
            order_id, partner_id = int(row["order_id"]), int(row["partner_id"])
            async with pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute(
                        "UPDATE assignments SET outcome = 'declined' "
                        "WHERE order_id = $1 AND partner_id = $2 AND outcome = 'assigned'",
                        order_id,
                        partner_id,
                    )
                    await conn.execute(
                        "UPDATE partners SET active_orders = GREATEST(active_orders - 1, 0), "
                        "accepted = GREATEST(accepted - 1, 0) WHERE id = $1",
                        partner_id,
                    )
                    await conn.execute(
                        "UPDATE orders SET status = 'pending', assigned_partner_id = NULL, "
                        "assigned_at = NULL WHERE id = $1 AND assigned_partner_id = $2",
                        order_id,
                        partner_id,
                    )
            retry = await allocator.allocate(order_id, attempt=2)
            if retry.assigned:
                reassigned += 1

    async with pool.acquire() as conn:
        final_assigned = int(
            await conn.fetchval("SELECT count(*) FROM orders WHERE status = 'assigned'")
        )
        delivered = int(
            await conn.fetchval("SELECT count(*) FROM orders WHERE status = 'delivered'")
        )

    latencies_sorted = sorted(latencies)
    distances_sorted = sorted(distances)

    result = StrategyResult(
        strategy=strategy,
        partners=scenario.partners,
        orders=scenario.orders,
        open_assigned=final_assigned,
        delivered=delivered,
        assigned_pct=round(100.0 * (final_assigned + delivered) / scenario.orders, 2),
        p50_ms=_pct(latencies_sorted, 0.50),
        p95_ms=_pct(latencies_sorted, 0.95),
        p99_ms=_pct(latencies_sorted, 0.99),
        mean_ms=round(statistics.fmean(latencies), 2) if latencies else 0.0,
        orders_per_min=round(scenario.orders / dispatch_seconds * 60.0, 1)
        if dispatch_seconds
        else 0.0,
        dispatch_seconds=round(dispatch_seconds, 2),
        avg_distance_m=round(statistics.fmean(distances), 1) if distances else 0.0,
        p95_distance_m=_pct(distances_sorted, 0.95),
        avg_candidates=round(statistics.fmean(candidate_counts), 1)
        if candidate_counts
        else 0.0,
        double_assignments=stats["double_assignments"],
        capacity_violations=stats["capacity_violations"],
        active_partners=stats["active_partners"],
        top_decile_share=stats["top_decile_share"],
        duplicate_attempts=len(sample) * duplicates_per_order,
        declines=declines,
        reassigned_after_decline=reassigned,
        unassigned_reasons=reasons,
    )
    print(json.dumps(asdict(result)), flush=True)

    await redis_layer.client.flushdb()
    await redis_layer.close()
    await pool.close()
    await engine.dispose()
    return result


async def environment(settings_kwargs: dict) -> dict:
    """Real versions from the servers, so the table cannot claim a stack it did not run on."""
    settings = Settings(**settings_kwargs)
    engine = make_engine(settings)
    sessions = make_session_factory(engine)
    async with sessions() as session:
        pg_version = str(await session.scalar(text("SHOW server_version")))
        pg_settings = (
            await session.execute(
                text(
                    "SELECT name, setting FROM pg_settings "
                    "WHERE name IN ('fsync', 'synchronous_commit', 'shared_buffers', 'work_mem')"
                )
            )
        ).all()
    await engine.dispose()
    layer = RedisLayer.from_url(settings.redis_url)
    info = await layer.client.info("server")
    await layer.close()
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "postgres": f"{pg_version} "
        + "("
        + ", ".join(f"{k}={v}" for k, v in sorted(pg_settings))
        + ")",
        "redis": info.get("redis_version", "unknown"),
        "note": "single-node Postgres and Redis on the same host as the client",
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--partners", type=int, default=1000)
    parser.add_argument("--orders", type=int, default=3000)
    parser.add_argument("--duplicates", type=int, default=3)
    parser.add_argument("--decline-rate", type=float, default=0.05)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--label", default=None)
    parser.add_argument("--strategies", default=",".join(STRATEGIES))
    parser.add_argument(
        "--database-url",
        default=os.getenv(
            "BENCH_DATABASE_URL",
            "postgresql+asyncpg://postgres@127.0.0.1:55432/dispatch_bench",
        ),
    )
    parser.add_argument(
        "--redis-url",
        default=os.getenv("BENCH_REDIS_URL", "redis://127.0.0.1:56379/2"),
    )
    args = parser.parse_args()

    label = args.label or f"p{args.partners}"
    scenario = Scenario(seed=args.seed, partners=args.partners, orders=args.orders)
    settings_kwargs = {"database_url": args.database_url, "redis_url": args.redis_url}

    results = []
    for strategy in [s.strip() for s in args.strategies.split(",") if s.strip()]:
        print(
            f"[{label}] {strategy}: {scenario.partners} partners, {scenario.orders} orders",
            flush=True,
        )
        result = await run_strategy(
            strategy,
            scenario,
            duplicates_per_order=args.duplicates,
            decline_rate=args.decline_rate,
            settings_kwargs=settings_kwargs,
        )
        results.append(asdict(result))

    payload = {
        "label": label,
        "scenario": asdict(scenario),
        "environment": await environment(settings_kwargs),
        "results": results,
    }
    out = ROOT / "bench" / "results" / f"{label}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2))
    print(f"wrote {out}")


if __name__ == "__main__":
    asyncio.run(main())
