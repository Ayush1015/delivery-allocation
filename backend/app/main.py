"""HTTP API and the wiring between the allocator, Postgres and Redis."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import text

from . import service
from .allocator import Allocator
from .config import Settings
from .db import create_schema, make_engine, make_pg_pool, make_session_factory
from .redis_layer import RedisLayer


class PartnerIn(BaseModel):
    name: str
    lat: float
    lon: float
    zone: str = "central"
    vehicle: str = "bike"
    rating: float = Field(4.5, ge=0, le=5)
    capacity: int = Field(1, ge=1, le=10)
    status: str = "online"


class PartnerStatusIn(BaseModel):
    status: str


class OrderIn(BaseModel):
    external_ref: str | None = None
    pickup_lat: float
    pickup_lon: float
    dropoff_lat: float
    dropoff_lon: float
    zone: str = "central"
    vehicle: str = "bike"
    priority: int = 0


class DeclineIn(BaseModel):
    partner_id: int


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine = make_engine(settings)
        sessions = make_session_factory(engine)
        await create_schema(engine)
        pool = await make_pg_pool(settings)
        redis_layer: RedisLayer | None = None
        if settings.strategy == "pg_redis" or settings.redis_url:
            try:
                redis_layer = RedisLayer.from_url(settings.redis_url)
                await redis_layer.client.ping()
            except Exception:
                # Redis is an optimisation for two of the three strategies; the
                # API still serves reads and the pg strategy without it.
                redis_layer = None
        app.state.settings = settings
        app.state.engine = engine
        app.state.sessions = sessions
        app.state.redis = redis_layer
        app.state.pool = pool
        app.state.allocator = Allocator(pool, settings, redis_layer)
        try:
            yield
        finally:
            if redis_layer is not None:
                await redis_layer.close()
            await pool.close()
            await engine.dispose()

    app = FastAPI(title="Delivery allocation service", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "strategy": app.state.settings.strategy,
            "redis": app.state.redis is not None,
        }

    @app.post("/partners")
    async def add_partner(payload: PartnerIn) -> dict[str, Any]:
        return await service.create_partner(
            app.state.sessions,
            app.state.redis,
            **payload.model_dump(),
        )

    @app.post("/partners/{partner_id}/status")
    async def partner_status(partner_id: int, payload: PartnerStatusIn) -> dict[str, Any]:
        try:
            row = await service.set_partner_status(
                app.state.sessions, app.state.redis, partner_id, payload.status
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if row is None:
            raise HTTPException(status_code=404, detail="partner not found")
        return row

    @app.post("/orders")
    async def add_order(payload: OrderIn) -> dict[str, Any]:
        ref = payload.external_ref or f"ord-{asyncio.get_running_loop().time():.0f}"
        data = payload.model_dump()
        data.pop("external_ref")
        return await service.create_order(
            app.state.sessions, external_ref=ref, **data
        )

    @app.get("/orders")
    async def list_orders(status: str | None = None, limit: int = 50) -> dict[str, Any]:
        query = (
            "SELECT id, external_ref, status, assigned_partner_id, attempts, created_at,"
            " pickup_lat, pickup_lon, zone FROM orders"
        )
        params: dict[str, Any] = {"limit": min(limit, 500)}
        if status:
            query += " WHERE status = :status"
            params["status"] = status
        query += " ORDER BY id DESC LIMIT :limit"
        async with app.state.sessions() as session:
            rows = (await session.execute(text(query), params)).mappings().all()
        return {"orders": [dict(r) for r in rows]}

    @app.post("/orders/{order_id}/allocate")
    async def allocate(order_id: int, attempt: int = 1) -> dict[str, Any]:
        result = await app.state.allocator.allocate(order_id, attempt=attempt)
        return result.as_dict()

    @app.post("/orders/{order_id}/decline")
    async def decline(order_id: int, payload: DeclineIn) -> dict[str, Any]:
        return await service.decline_assignment(
            app.state.sessions, app.state.redis, order_id, payload.partner_id
        )

    @app.post("/orders/{order_id}/deliver")
    async def deliver(order_id: int) -> dict[str, Any]:
        return await service.deliver_order(app.state.sessions, app.state.redis, order_id)

    @app.post("/dispatch")
    async def dispatch(limit: int = 25, concurrency: int = 8) -> dict[str, Any]:
        """Allocate every pending order it can see, `concurrency` at a time."""
        ids = await service.pending_order_ids(app.state.sessions, limit=limit)
        semaphore = asyncio.Semaphore(max(1, concurrency))

        async def run(order_id: int) -> dict[str, Any]:
            async with semaphore:
                result = await app.state.allocator.allocate(order_id)
                return result.as_dict()

        results = await asyncio.gather(*(run(i) for i in ids))
        return {
            "attempted": len(results),
            "assigned": sum(1 for r in results if r["assigned"]),
            "results": results,
        }

    @app.get("/dashboard")
    async def get_dashboard(limit: int = 40) -> dict[str, Any]:
        data = await service.dashboard(app.state.sessions, limit=limit)
        data["metrics"] = await service.metrics(app.state.sessions)
        data["strategy"] = app.state.settings.strategy
        return data

    @app.get("/metrics")
    async def get_metrics() -> dict[str, Any]:
        return await service.metrics(app.state.sessions)

    return app


app = create_app()
