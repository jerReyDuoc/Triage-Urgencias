"""Event validation and pure lifecycle transitions."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from .entities import Event, EventType, PatientState, PatientStatus


class InvalidEventOrder(ValueError):
    """Raised when an event cannot follow the patient's current lifecycle state."""


class InvalidEventData(ValueError):
    """Raised when an event is missing or has invalid type-specific data."""


def apply_event(
    state: PatientState | None,
    event: Event,
) -> PatientState:
    """Apply one valid event and return a new patient state.

    This function validates lifecycle order, but deliberately does not implement
    event-id deduplication; that belongs to the application/repository boundary.
    """
    if event.tipo is EventType.LLEGADA:
        if state is not None:
            raise InvalidEventOrder(
                f"llegada for {event.paciente_id!r} requires no existing state"
            )
        return PatientState(
            paciente_id=event.paciente_id,
            status=PatientStatus.ARRIVED,
            llegada_at=event.fecha_hora,
        )

    if state is None:
        raise InvalidEventOrder(
            f"{event.tipo.value} for {event.paciente_id!r} requires a prior llegada"
        )
    if state.paciente_id != event.paciente_id:
        raise InvalidEventOrder(
            "event paciente_id does not match the current patient state"
        )

    if event.tipo is EventType.TRIAGE:
        if state.status is not PatientStatus.ARRIVED:
            raise InvalidEventOrder("triage requires an arrived patient")
        if (
            not isinstance(event.categoria, int)
            or isinstance(event.categoria, bool)
            or event.categoria not in (1, 2, 3, 4, 5)
        ):
            raise InvalidEventData("triage requires categoria from 1 to 5")
        _require_not_before(event, state.llegada_at, "triage cannot precede llegada")
        return replace(
            state,
            status=PatientStatus.WAITING,
            triage_at=event.fecha_hora,
            categoria_original=event.categoria,
            categoria_efectiva=event.categoria,
        )

    if event.tipo is EventType.INICIO_ATENCION:
        if state.status is not PatientStatus.WAITING or state.triage_at is None:
            raise InvalidEventOrder("inicio_atencion requires prior triage")
        if not isinstance(event.box, str) or not event.box.strip():
            raise InvalidEventData("inicio_atencion requires a box")
        _require_not_before(
            event, state.triage_at, "inicio_atencion cannot precede triage"
        )
        return replace(
            state,
            status=PatientStatus.IN_CARE,
            inicio_atencion_at=event.fecha_hora,
            box=event.box,
            pending_box=False,
        )

    if event.tipo in (EventType.ALTA, EventType.HOSPITALIZACION):
        if state.status is not PatientStatus.IN_CARE:
            raise InvalidEventOrder(
                f"{event.tipo.value} requires attention to have started"
            )
        if state.inicio_atencion_at is None:
            raise InvalidEventOrder(
                f"{event.tipo.value} requires a recorded inicio_atencion"
            )
        _require_not_before(
            event,
            state.inicio_atencion_at,
            f"{event.tipo.value} cannot precede inicio_atencion",
        )
        final_status = (
            PatientStatus.DISCHARGED
            if event.tipo is EventType.ALTA
            else PatientStatus.HOSPITALIZED
        )
        return replace(state, status=final_status, pending_box=False)

    # EventType is exhaustive, but retain a safe failure if it is extended.
    raise InvalidEventData(f"unsupported event type: {event.tipo!r}")


def _require_not_before(event: Event, earlier: datetime, message: str) -> None:
    """Check comparable timestamps without imposing a timezone policy."""
    try:
        is_before = event.fecha_hora < earlier
    except TypeError as error:
        raise InvalidEventData(
            "event timestamps must use comparable timezones"
        ) from error
    if is_before:
        raise InvalidEventOrder(message)
