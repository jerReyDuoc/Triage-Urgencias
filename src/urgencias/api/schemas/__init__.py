from __future__ import annotations

from datetime import datetime

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    field_validator,
)

from urgencias.application.use_cases.urgency_service import BatchResult, EventResult
from urgencias.application.ports import BoxAssignment, StateChange, StoredEvent
from urgencias.domain.entities import Alert, Event, EventType
from urgencias.domain.queue import QueueEntry


class EventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1)
    paciente_id: str = Field(min_length=1)
    tipo: EventType
    fecha_hora: datetime = Field(
        validation_alias=AliasChoices("fecha_hora", "occurred_at")
    )
    categoria: StrictInt | None = None
    box: str | None = None

    @field_validator("fecha_hora")
    @classmethod
    def require_local_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is not None and value.utcoffset() is not None:
            raise ValueError("fecha_hora must be a local timestamp without timezone")
        return value

    def to_domain(self) -> Event:
        return Event(
            event_id=self.event_id,
            paciente_id=self.paciente_id,
            tipo=self.tipo,
            fecha_hora=self.fecha_hora,
            categoria=self.categoria,
            box=self.box,
        )


class EventsBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    events: list[EventRequest]


class RecoveryImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outage_id: str = Field(min_length=1)
    events: list[EventRequest]


class EventResultResponse(BaseModel):
    event_id: str
    status: str
    reason: str | None = None

    @classmethod
    def from_result(cls, result: EventResult) -> EventResultResponse:
        return cls(
            event_id=result.event_id,
            status=result.status,
            reason=result.reason,
        )


class BatchResultResponse(BaseModel):
    accepted: int
    duplicates: int
    rejected: list[EventResultResponse]

    @classmethod
    def from_result(cls, result: BatchResult) -> BatchResultResponse:
        return cls(
            accepted=result.accepted,
            duplicates=result.duplicates,
            rejected=[
                EventResultResponse.from_result(item) for item in result.rejected
            ],
        )


class QueueEntryResponse(BaseModel):
    paciente_id: str
    categoria_efectiva: int
    escalada: bool
    motivo: str | None
    espera_minutos: int
    objetivo_minutos: int
    excedido: bool
    pending_box: bool
    box: str | None

    @classmethod
    def from_entry(cls, entry: QueueEntry) -> QueueEntryResponse:
        return cls(
            paciente_id=entry.paciente_id,
            categoria_efectiva=entry.categoria_efectiva,
            escalada=entry.state.escalada,
            motivo=entry.state.motivo_escalamiento,
            espera_minutos=entry.wait_minutes,
            objetivo_minutos=entry.objective_minutes,
            excedido=entry.overdue,
            pending_box=entry.state.pending_box,
            box=entry.state.box,
        )


class BoxAssignmentResponse(BaseModel):
    paciente_id: str
    estado: str
    box: str | None
    intentos: int
    error: str | None

    @classmethod
    def from_assignment(cls, assignment: BoxAssignment) -> BoxAssignmentResponse:
        return cls(
            paciente_id=assignment.paciente_id,
            estado=assignment.status,
            box=assignment.box,
            intentos=assignment.attempts,
            error=assignment.last_error,
        )


class AlertResponse(BaseModel):
    alert_id: str
    kind: str
    occurred_at: datetime
    message: str
    patient_id: str | None

    @classmethod
    def from_alert(cls, alert: Alert) -> AlertResponse:
        return cls(
            alert_id=alert.alert_id,
            kind=alert.kind,
            occurred_at=alert.occurred_at,
            message=alert.message,
            patient_id=alert.patient_id,
        )


class StateChangeResponse(BaseModel):
    paciente_id: str
    estado: str
    fecha_hora: datetime
    motivo: str
    source: str
    event_id: str | None

    @classmethod
    def from_change(cls, change: StateChange) -> StateChangeResponse:
        return cls(
            paciente_id=change.paciente_id,
            estado=change.estado,
            fecha_hora=change.fecha_hora,
            motivo=change.motivo,
            source=change.source,
            event_id=change.event_id,
        )


class RejectedEventResponse(BaseModel):
    event_id: str
    paciente_id: str
    tipo: str
    fecha_hora: datetime
    motivo: str | None
    received_at: datetime
    source: str

    @classmethod
    def from_record(cls, record: StoredEvent) -> RejectedEventResponse:
        return cls(
            event_id=record.event.event_id,
            paciente_id=record.event.paciente_id,
            tipo=record.event.tipo.value,
            fecha_hora=record.event.fecha_hora,
            motivo=record.rejection_reason,
            received_at=record.received_at,
            source=record.source,
        )
