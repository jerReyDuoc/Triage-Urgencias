from __future__ import annotations

from dataclasses import dataclass
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Protocol

from urgencias.domain.entities import Alert, Event


@dataclass(frozen=True)
class StoredEvent:
    event: Event
    received_at: datetime
    source: str
    accepted: bool
    rejection_reason: str | None = None


@dataclass(frozen=True)
class BoxAssignment:
    paciente_id: str
    idempotency_key: str
    status: str
    box: str | None
    attempts: int
    last_error: str | None
    updated_at: datetime


@dataclass(frozen=True)
class BedsAttempt:
    duration_seconds: float
    outcome: str


@dataclass(frozen=True)
class BedsAllocation:
    box: str
    attempts: tuple[BedsAttempt, ...]


@dataclass(frozen=True)
class StateChange:
    paciente_id: str
    estado: str
    fecha_hora: datetime
    motivo: str
    source: str
    event_id: str | None = None


class BedsUnavailable(RuntimeError):
    """The beds gateway exhausted its bounded attempts."""

    def __init__(
        self,
        message: str,
        *,
        attempts: int,
        last_error: str | None = None,
        attempt_metrics: tuple[BedsAttempt, ...] = (),
    ) -> None:
        self.attempts = attempts
        self.last_error = last_error
        self.attempt_metrics = attempt_metrics
        super().__init__(message)


class BedsReleaseUnavailable(RuntimeError):
    """The beds service could not release an assigned box."""

    def __init__(self, message: str, *, attempts: int) -> None:
        self.attempts = attempts
        super().__init__(message)


class EventStore(Protocol):
    def event_transaction(self) -> AbstractContextManager[None]: ...

    def get_event_record(self, event_id: str) -> StoredEvent | None: ...

    def list_event_records(
        self,
        *,
        paciente_id: str | None = None,
        through: datetime | None = None,
        accepted_only: bool = True,
    ) -> list[StoredEvent]: ...

    def save_event_record(self, record: StoredEvent) -> bool: ...

    def record_event_conflict(self, record: StoredEvent) -> None: ...

    def list_event_conflicts(self) -> list[StoredEvent]: ...

    def save_state_change(self, change: StateChange) -> None: ...

    def list_state_changes(self, paciente_id: str | None = None) -> list[StateChange]: ...

    def save_alert(self, alert: Alert) -> bool: ...

    def last_alert_at(self, kind: str) -> datetime | None: ...

    def list_alerts(self) -> list[Alert]: ...


class AssignmentStore(Protocol):
    def get_assignment(self, paciente_id: str) -> BoxAssignment | None: ...

    def list_pending_assignments(self) -> list[BoxAssignment]: ...

    def save_assignment(self, assignment: BoxAssignment) -> None: ...

    def record_bed_attempt(
        self,
        paciente_id: str,
        idempotency_key: str,
        duration_seconds: float,
        outcome: str,
        recorded_at: datetime,
    ) -> None: ...

    def bed_metrics(self) -> dict[str, float | int]: ...


class BedsGateway(Protocol):
    async def assign_box(
        self,
        paciente_id: str,
        idempotency_key: str,
    ) -> BedsAllocation: ...

    async def release_box(self, paciente_id: str) -> None: ...


class Clock(Protocol):
    def now(self) -> datetime: ...
