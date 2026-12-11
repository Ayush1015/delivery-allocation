"""Runtime configuration, read once from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

STRATEGIES = ("naive", "pg", "pg_redis")


@dataclass(frozen=True)
class Settings:
    database_url: str = field(
        default_factory=lambda: os.getenv(
            "DATABASE_URL",
            "postgresql+asyncpg://postgres@127.0.0.1:55432/dispatch",
        )
    )
    redis_url: str = field(
        default_factory=lambda: os.getenv("REDIS_URL", "redis://127.0.0.1:56379/0")
    )
    strategy: str = field(
        default_factory=lambda: os.getenv("ALLOCATION_STRATEGY", "pg_redis")
    )
    # Search radius for candidate partners. An order that finds nobody inside it
    # stays pending and is retried, which is the honest behaviour at low supply.
    search_radius_m: float = 5000.0
    max_candidates: int = 100
    # TTLs are short on purpose: a stuck lock must expire, not deadlock dispatch.
    order_lock_ttl_ms: int = 3000
    sla_seconds: int = 30

    def __post_init__(self) -> None:
        if self.strategy not in STRATEGIES:
            raise ValueError(
                f"unknown strategy {self.strategy!r}; pick one of {STRATEGIES}"
            )
