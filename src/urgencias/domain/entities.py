"""Pure domain entities for the urgent-care queue."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum


class EventType(str, Enum):
    """Event values used by the source data and domain workflow."""

    LLEGADA = "llegada"
    TRIAGE = "triage"
    INICIO_ATENCION = "inicio_atencion"
    ALTA = "alta"
    HOSPITALIZACION = "hospitalizacion"


class PatientStatus(str, Enum):
    """Patient lifecycle; pending box assignment is an orthogonal flag."""

    ARRIVED = "arrived"
    WAITING = "waiting"
    IN_CARE = "in_care"
    DISCHARGED = "discharged"
    HOSPITALIZED = "hospitalized"


@dataclass(frozen=True, slots=True)
class Event:
    """Immutable occurrence received for one patient."""

    event_id: str
    paciente_id: str
    tipo: EventType
    fecha_hora: datetime
    categoria: int | None = None
    box: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, str) or not self.event_id:
            raise ValueError("event_id must be a non-empty string")
        if not isinstance(self.paciente_id, str) or not self.paciente_id:
            raise ValueError("paciente_id must be a non-empty string")
        if not isinstance(self.tipo, EventType):
            raise TypeError("tipo must be an EventType")
        if not isinstance(self.fecha_hora, datetime):
            raise TypeError("fecha_hora must be a datetime")
        if self.categoria is not None and (
            not isinstance(self.categoria, int) or isinstance(self.categoria, bool)
        ):
            raise TypeError("categoria must be an int or None")
        if self.box is not None and not isinstance(self.box, str):
            raise TypeError("box must be a str or None")


@dataclass(frozen=True, slots=True)
class Alert:
    """Immutable domain alert record."""

    alert_id: str
    kind: str
    occurred_at: datetime
    message: str
    patient_id: str | None = None


@dataclass(frozen=True, slots=True)
class PatientState:
    """Current domain state for one patient."""

    paciente_id: str
    status: PatientStatus
    llegada_at: datetime
    triage_at: datetime | None = None
    inicio_atencion_at: datetime | None = None
    categoria_original: int | None = None
    categoria_efectiva: int | None = None
    escalada: bool = False
    motivo_escalamiento: str | None = None
    box: str | None = None
    pending_box: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.paciente_id, str) or not self.paciente_id:
            raise ValueError("paciente_id must be a non-empty string")
        if not isinstance(self.status, PatientStatus):
            raise TypeError("status must be a PatientStatus")
        if not isinstance(self.llegada_at, datetime):
            raise TypeError("llegada_at must be a datetime")
        if self.triage_at is not None and not isinstance(self.triage_at, datetime):
            raise TypeError("triage_at must be a datetime or None")
        if self.inicio_atencion_at is not None and not isinstance(
            self.inicio_atencion_at, datetime
        ):
            raise TypeError("inicio_atencion_at must be a datetime or None")
        for name, category in (
            ("categoria_original", self.categoria_original),
            ("categoria_efectiva", self.categoria_efectiva),
        ):
            if category is not None and (
                not isinstance(category, int)
                or isinstance(category, bool)
                or category not in (1, 2, 3, 4, 5)
            ):
                raise ValueError(f"{name} must be from 1 to 5 or None")
        if self.box is not None and not isinstance(self.box, str):
            raise TypeError("box must be a str or None")
        if not isinstance(self.escalada, bool) or not isinstance(
            self.pending_box, bool
        ):
            raise TypeError("escalada and pending_box must be bool values")
