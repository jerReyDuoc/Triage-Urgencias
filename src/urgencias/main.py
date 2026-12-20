from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI

from urgencias.api.routers import (
    alerts,
    audit,
    box_assignments,
    events,
    metrics,
    queue,
)
from urgencias.application.ports import BedsGateway, Clock
from urgencias.application.use_cases.urgency_service import UrgencyService
from urgencias.infrastructure.beds_client import BedsHttpClient
from urgencias.infrastructure.clock import SystemClock
from urgencias.infrastructure.persistence.sqlite import SQLiteStore


def create_app(
    *,
    db_path: str | Path | None = None,
    beds_gateway: BedsGateway | None = None,
    clock: Clock | None = None,
) -> FastAPI:
    database_path = db_path or os.getenv(
        "URGENCIAS_DB_PATH",
        str(Path("data") / "urgencias.sqlite3"),
    )
    store = SQLiteStore(database_path)
    store.initialize()
    gateway = beds_gateway or BedsHttpClient(
        os.getenv("BEDS_SERVICE_URL", "http://127.0.0.1:8001")
    )
    owns_gateway = beds_gateway is None

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_gateway and isinstance(gateway, BedsHttpClient):
                await gateway.aclose()

    app = FastAPI(
        title="Urgencias: cola y asignación de boxes",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.store = store
    app.state.urgency_service = UrgencyService(
        event_store=store,
        assignment_store=store,
        beds_gateway=gateway,
        clock=clock or SystemClock(),
    )
    app.include_router(events.router)
    app.include_router(queue.router)
    app.include_router(box_assignments.router)
    app.include_router(alerts.router)
    app.include_router(audit.router)
    app.include_router(metrics.router)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
