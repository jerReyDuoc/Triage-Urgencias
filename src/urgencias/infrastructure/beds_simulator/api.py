"""FastAPI routes for the simulated beds service."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .simulator import (
    Assignment,
    BedsAssignmentReleased,
    BedsIdempotencyConflict,
    BedsPatientAlreadyAssigned,
    BedsSimulator,
    BedsSimulatorConfig,
    BedsSimulatorUnavailable,
)


class AssignRequest(BaseModel):
    paciente_id: str = Field(min_length=1)
    clave: str = Field(min_length=1)


class AssignmentResponse(BaseModel):
    paciente_id: str
    box: str


class ReleaseResponse(BaseModel):
    paciente_id: str
    box: str | None
    liberado: bool


def create_beds_app(
    config: BedsSimulatorConfig | None = None,
    database_path: str | Path | None = None,
) -> FastAPI:
    """Create a hermetic in-memory app unless a SQLite path is explicitly supplied."""
    simulator = BedsSimulator(config, database_path=database_path)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            simulator.close()

    app = FastAPI(title="Simulador de camas", lifespan=lifespan)
    app.state.beds_simulator = simulator

    @app.post("/asignar", response_model=AssignmentResponse)
    async def assign(request: AssignRequest) -> Assignment:
        try:
            return await simulator.assign(request.paciente_id, request.clave)
        except BedsIdempotencyConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except BedsPatientAlreadyAssigned as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except BedsAssignmentReleased as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except BedsSimulatorUnavailable as error:
            raise HTTPException(status_code=503, detail=str(error)) from error

    @app.delete("/asignar/{paciente_id}", response_model=ReleaseResponse)
    async def release(paciente_id: str) -> ReleaseResponse:
        assignment = simulator.release(paciente_id)
        return ReleaseResponse(
            paciente_id=paciente_id,
            box=assignment.box if assignment else None,
            liberado=assignment is not None,
        )

    @app.get("/estado", response_model=list[AssignmentResponse])
    async def estado() -> list[Assignment]:
        return simulator.assignments()

    return app


def _production_config_from_environment() -> BedsSimulatorConfig:
    raw_fast_mode = os.getenv("BEDS_SIM_FAST_MODE", "false").strip().lower()
    if raw_fast_mode not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
        raise ValueError("BEDS_SIM_FAST_MODE must be a boolean value")
    return BedsSimulatorConfig(
        seed=int(os.getenv("BEDS_SIM_SEED", "0")),
        fast_mode=raw_fast_mode in {"1", "true", "yes", "on"},
    )


# Keep the previous factory name as a compatibility alias.
create_app = create_beds_app

# The deployment app persists state by default; tests can call create_beds_app()
# without a database_path to get isolated in-memory state.
app = create_beds_app(
    _production_config_from_environment(),
    database_path=os.getenv(
        "BEDS_SIMULATOR_DB_PATH",
        "data/beds_simulator.sqlite3",
    ),
)
