from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from urgencias.application.use_cases.urgency_service import UrgencyService
from urgencias.infrastructure.persistence.sqlite import SQLiteStore


ROOT = Path(__file__).resolve().parents[1]


class FrozenClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


class UnusedBedsGateway:
    async def assign_box(self, paciente_id: str, idempotency_key: str):
        raise AssertionError("This test must not request a beds assignment")

    async def release_box(self, paciente_id: str) -> None:
        raise AssertionError("This test must not release a beds assignment")


def load_jsonl_fixture(name: str) -> list[dict]:
    """Read JSON-lines content without relying on the fixture's file extension."""
    path = ROOT / "Caso" / name
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def load_acceptance_fixture() -> dict:
    """The acceptance JSON is stored under a misleading .jsonl extension."""
    return json.loads((ROOT / "Caso" / "eventos.jsonl").read_text(encoding="utf-8"))


@pytest.fixture
def service_factory(tmp_path):
    stores: list[SQLiteStore] = []

    def make(*, clock: FrozenClock | None = None, beds_gateway=None):
        store = SQLiteStore(tmp_path / f"urgencias-{len(stores)}.sqlite3")
        store.initialize()
        stores.append(store)
        return UrgencyService(
            event_store=store,
            assignment_store=store,
            beds_gateway=beds_gateway or UnusedBedsGateway(),
            clock=clock or FrozenClock(datetime(2026, 12, 16, 12, 0)),
        )

    return make
