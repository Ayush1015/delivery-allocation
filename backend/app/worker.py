"""Dispatch worker.

Pulls pending orders and allocates them. It deliberately does *not* claim the
order before allocating: at-least-once queues deliver duplicates, and the
allocator is the thing that has to be safe under that. Run two of these at once
and the metrics endpoint will tell you whether the strategy held.
"""

from __future__ import annotations

import asyncio
import logging
import signal

from . import service
from .allocator import Allocator
from .config import Settings
from .db import make_engine, make_pg_pool, make_session_factory
from .redis_layer import RedisLayer

log = logging.getLogger("dispatch.worker")


async def run_worker(poll_interval: float = 0.25, batch: int = 50, concurrency: int = 8) -> None:
    settings = Settings()
    engine = make_engine(settings)
    sessions = make_session_factory(engine)
    pool = await make_pg_pool(settings)
    redis_layer = RedisLayer.from_url(settings.redis_url) if settings.strategy == "pg_redis" else None
    allocator = Allocator(pool, settings, redis_layer)
    stop = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - windows
            pass

    semaphore = asyncio.Semaphore(concurrency)

    async def handle(order_id: int) -> None:
        async with semaphore:
            result = await allocator.allocate(order_id)
            if not result.assigned:
                log.debug("order %s not assigned: %s", order_id, result.reason)

    log.info("worker up: strategy=%s", settings.strategy)
    try:
        while not stop.is_set():
            ids = await service.pending_order_ids(sessions, limit=batch)
            if not ids:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=poll_interval)
                except asyncio.TimeoutError:
                    pass
                continue
            await asyncio.gather(*(handle(i) for i in ids))
    finally:
        if redis_layer is not None:
            await redis_layer.close()
        await pool.close()
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(run_worker())
