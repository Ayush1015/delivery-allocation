from __future__ import annotations

import os

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.allocator import Allocator
from app.config import Settings
from app.db import (
    create_schema,
    drop_schema,
    make_engine,
    make_pg_pool,
    make_session_factory,
)
from app.redis_layer import RedisLayer

DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://postgres@127.0.0.1:55432/dispatch_test",
)
REDIS_URL = os.getenv("TEST_REDIS_URL", "redis://127.0.0.1:56379/1")


def make_settings(strategy: str = "pg_redis") -> Settings:
    return Settings(database_url=DATABASE_URL, redis_url=REDIS_URL, strategy=strategy)


@pytest_asyncio.fixture(scope="session")
async def engine():
    eng = make_engine(make_settings())
    await drop_schema(eng)
    await create_schema(eng)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def sessions(engine):
    factory = make_session_factory(engine)
    async with factory() as session:
        async with session.begin():
            await session.execute(text("TRUNCATE assignments, orders, partners RESTART IDENTITY"))
    return factory


@pytest_asyncio.fixture
async def pg_pool(engine):
    pool = await make_pg_pool(make_settings(), min_size=2, max_size=10)
    yield pool
    await pool.close()


@pytest_asyncio.fixture
async def redis_layer():
    layer = RedisLayer.from_url(REDIS_URL)
    await layer.client.flushdb()
    yield layer
    await layer.client.flushdb()
    await layer.close()


@pytest.fixture
def allocator_factory(pg_pool, redis_layer):
    def build(strategy: str) -> Allocator:
        return Allocator(pg_pool, make_settings(strategy), redis_layer)

    return build
