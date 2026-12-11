"""Engine, session factory and schema creation."""

from __future__ import annotations

import asyncpg
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from .config import Settings
from .models import Base


def make_engine(settings: Settings) -> AsyncEngine:
    return create_async_engine(
        settings.database_url,
        pool_size=20,
        max_overflow=30,
        pool_pre_ping=True,
    )


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def create_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def drop_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def pg_dsn(settings: Settings) -> str:
    """asyncpg wants a plain postgresql:// DSN, not the SQLAlchemy dialect prefix."""
    return settings.database_url.replace("postgresql+asyncpg://", "postgresql://")


async def make_pg_pool(
    settings: Settings, *, min_size: int = 10, max_size: int = 40
) -> asyncpg.Pool:
    """Driver-level pool for the allocation hot path."""
    return await asyncpg.create_pool(
        dsn=pg_dsn(settings), min_size=min_size, max_size=max_size
    )
