from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import wraps
from threading import RLock
from typing import Callable, ParamSpec, TypeVar
from typing import Iterable

from urgencias.application.ports import (
    AssignmentStore,
    BedsReleaseUnavailable,
    BedsUnavailable,
    BedsGateway,
    BoxAssignment,
    Clock,
    EventStore,
    StateChange,
    StoredEvent,
)
from urgencias.domain.entities import (
    Alert,
    Event,
    EventType,
    PatientState,
    PatientStatus,
)
from urgencias.domain.events import InvalidEventData, InvalidEventOrder, apply_event
from urgencias.domain.queue import (
    OBJECTIVES_MINUTES,
    QueueEntry,
    apply_waiting_rules,
    calculate_queue,
    should_alert_saturation,
)

P = ParamSpec("P")
R = TypeVar("R")
_EVENT_LOCK = RLock()
_EVENT_PHASE = {
    EventType.LLEGADA: 0,
    EventType.TRIAGE: 1,
    EventType.INICIO_ATENCION: 2,
    EventType.ALTA: 3,
    EventType.HOSPITALIZACION: 3,
}


def _serialize_event_changes(function: Callable[P, R]) -> Callable[P, R]:
    @wraps(function)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        with _EVENT_LOCK:
            service = args[0]
            with service.event_store.event_transaction():
                return function(*args, **kwargs)

    return wrapped


@dataclass(frozen=True)
class EventResult:
    event_id: str
    status: str
    reason: str | None = None


@dataclass(frozen=True)
class BatchResult:
    accepted: int
    duplicates: int
    rejected: tuple[EventResult, ...]


class PatientNotWaitingError(ValueError):
    """A box may only be requested for a patient currently waiting."""


class UrgencyService:
    """Coordinates domain rules with persistence and external gateways."""

    def __init__(
        self,
        event_store: EventStore,
        assignment_store: AssignmentStore,
        beds_gateway: BedsGateway,
        clock: Clock,
    ) -> None:
        self.event_store = event_store
        self.assignment_store = assignment_store
        self.beds_gateway = beds_gateway
        self.clock = clock

    @_serialize_event_changes
    def process_event(
        self,
        event: Event,
        *,
        source: str = "api",
        received_at: datetime | None = None,
    ) -> EventResult:
        received = received_at or self.clock.now()
        existing = self.event_store.get_event_record(event.event_id)
        if existing is not None:
            if existing.event != event:
                reason = "event_id ya existe con otro contenido"
                self._record_event_conflict(
                    event,
                    source,
                    received,
                    reason,
                )
                return EventResult(event.event_id, "conflict", reason)
            return EventResult(event.event_id, "duplicate")

        patient_events = self.event_store.list_event_records(
            paciente_id=event.paciente_id,
            accepted_only=True,
        )
        if patient_events and event.fecha_hora < patient_events[-1].event.fecha_hora:
            return self._reject(
                event,
                "evento fuera de orden; importar el lote por reconciliación",
                source,
                received,
            )

        if self._box_mismatch(event):
            return self._reject(
                event,
                "box de inicio_atencion no coincide con la asignación registrada",
                source,
                received,
            )

        state = self._replay(record.event for record in patient_events)
        try:
            new_state = apply_event(state, event)
        except (InvalidEventData, InvalidEventOrder) as error:
            return self._reject(event, str(error), source, received)

        record = StoredEvent(event, received, source, True)
        if not self.event_store.save_event_record(record):
            previous = self.event_store.get_event_record(event.event_id)
            if previous is not None and previous.event == event:
                return EventResult(event.event_id, "duplicate")
            reason = "event_id ya existe con otro contenido"
            self._record_event_conflict(
                event,
                source,
                received,
                reason,
            )
            return EventResult(event.event_id, "conflict", reason)

        self.event_store.save_state_change(
            StateChange(
                paciente_id=event.paciente_id,
                estado=new_state.status.value,
                fecha_hora=event.fecha_hora,
                motivo=event.tipo.value,
                source=source,
                event_id=event.event_id,
            )
        )
        if new_state.status is not PatientStatus.WAITING:
            self._cancel_stale_pending_assignment(event.paciente_id, received)
        self._evaluate_queue(event.fecha_hora)
        return EventResult(event.event_id, "accepted")

    @_serialize_event_changes
    def process_batch(
        self,
        events: Iterable[Event],
        *,
        source: str = "batch",
        received_at: datetime | None = None,
    ) -> BatchResult:
        received = received_at or self.clock.now()
        ordered = sorted(
            enumerate(events),
            key=lambda item: (
                item[1].fecha_hora,
                _EVENT_PHASE[item[1].tipo],
                item[0],
            ),
        )
        accepted = 0
        duplicates = 0
        rejected: list[EventResult] = []
        for _, event in ordered:
            result = self.process_event(
                event,
                source=source,
                received_at=received,
            )
            if result.status == "accepted":
                accepted += 1
            elif result.status == "duplicate":
                duplicates += 1
            else:
                rejected.append(result)
        return BatchResult(accepted, duplicates, tuple(rejected))

    @_serialize_event_changes
    def import_recovery(
        self,
        events: Iterable[Event],
        *,
        outage_id: str,
        received_at: datetime | None = None,
    ) -> BatchResult:
        if not outage_id.strip():
            raise ValueError("outage_id must be non-empty")
        received = received_at or self.clock.now()
        source = f"manual:{outage_id}"
        ordered = sorted(
            enumerate(events),
            key=lambda item: (
                item[1].fecha_hora,
                _EVENT_PHASE[item[1].tipo],
                item[0],
            ),
        )
        accepted = 0
        duplicates = 0
        rejected: list[EventResult] = []

        for _, event in ordered:
            existing = self.event_store.get_event_record(event.event_id)
            if existing is not None:
                if existing.event != event:
                    reason = "event_id ya existe con otro contenido"
                    self._record_event_conflict(
                        event,
                        source,
                        received,
                        reason,
                    )
                    rejected.append(EventResult(event.event_id, "conflict", reason))
                    continue
                duplicates += 1
                continue

            existing_events = self.event_store.list_event_records(
                paciente_id=event.paciente_id,
                accepted_only=True,
            )
            combined = sorted(
                [record.event for record in existing_events] + [event],
                key=lambda item: (
                    item.fecha_hora,
                    _EVENT_PHASE[item.tipo],
                ),
            )
            try:
                state_at_event: PatientState | None = None
                current: PatientState | None = None
                for candidate in combined:
                    current = apply_event(current, candidate)
                    if candidate.event_id == event.event_id:
                        state_at_event = current
            except (InvalidEventData, InvalidEventOrder) as error:
                result = self._reject(event, str(error), source, received)
                rejected.append(result)
                continue

            record = StoredEvent(event, received, source, True)
            if not self.event_store.save_event_record(record):
                previous = self.event_store.get_event_record(event.event_id)
                if previous is not None and previous.event == event:
                    duplicates += 1
                    continue
                reason = "event_id ya existe con otro contenido"
                self._record_event_conflict(
                    event,
                    source,
                    received,
                    reason,
                )
                rejected.append(EventResult(event.event_id, "conflict", reason))
                continue

            if state_at_event is not None:
                self.event_store.save_state_change(
                    StateChange(
                        paciente_id=event.paciente_id,
                        estado=state_at_event.status.value,
                        fecha_hora=event.fecha_hora,
                        motivo=event.tipo.value,
                        source=source,
                        event_id=event.event_id,
                    )
                )
                if event.tipo is EventType.INICIO_ATENCION:
                    assignment = self.assignment_store.get_assignment(event.paciente_id)
                    if (
                        assignment is not None
                        and assignment.status == "assigned"
                        and assignment.box != event.box
                    ):
                        self.event_store.save_alert(
                            Alert(
                                alert_id=f"reconciliation-box-conflict:{event.event_id}",
                                kind="reconciliation_conflict",
                                occurred_at=received,
                                message=(
                                    f"Box manual {event.box} difiere del box registrado "
                                    f"{assignment.box} para {event.paciente_id}"
                                ),
                                patient_id=event.paciente_id,
                            )
                        )
                        self.event_store.save_state_change(
                            StateChange(
                                paciente_id=event.paciente_id,
                                estado="reconciliation_conflict",
                                fecha_hora=received,
                                motivo="box manual difiere de la asignación registrada",
                                source=source,
                                event_id=f"conflict:{event.event_id}",
                            )
                        )
                    self._cancel_stale_pending_assignment(event.paciente_id, received)
            accepted += 1

        self._evaluate_queue(self.clock.now())
        return BatchResult(accepted, duplicates, tuple(rejected))

    @_serialize_event_changes
    def get_queue(self, at: datetime | None = None) -> tuple[QueueEntry, ...]:
        return self._evaluate_queue(at or self.clock.now())

    def state_changes(self, paciente_id: str | None = None) -> list[StateChange]:
        return self.event_store.list_state_changes(paciente_id)

    def rejected_events(self) -> list[StoredEvent]:
        return [
            record
            for record in self.event_store.list_event_records(accepted_only=False)
            if not record.accepted
        ] + self.event_store.list_event_conflicts()

    async def release_boxes_for_terminal_patients(
        self,
        paciente_ids: Iterable[str],
    ) -> None:
        """Release assigned boxes for patients whose lifecycle has ended."""
        now = self.clock.now()
        states = self._patient_states(now)
        for paciente_id in dict.fromkeys(paciente_ids):
            state = states.get(paciente_id)
            if state is None or state.status not in (
                PatientStatus.DISCHARGED,
                PatientStatus.HOSPITALIZED,
            ):
                continue

            assignment = self.assignment_store.get_assignment(paciente_id)
            if assignment is None or assignment.status != "assigned":
                continue

            try:
                await self.beds_gateway.release_box(paciente_id)
            except BedsReleaseUnavailable as error:
                self.event_store.save_alert(
                    Alert(
                        alert_id=(
                            f"box-release-unavailable:{paciente_id}:"
                            f"{assignment.idempotency_key}"
                        ),
                        kind="box_release_unavailable",
                        occurred_at=now,
                        message=(
                            f"Box {assignment.box} no pudo liberarse tras "
                            f"{error.attempts} intentos"
                        ),
                        patient_id=paciente_id,
                    )
                )
                self.event_store.save_state_change(
                    StateChange(
                        paciente_id=paciente_id,
                        estado="box_release_pending",
                        fecha_hora=now,
                        motivo=str(error),
                        source="beds",
                        event_id=(
                            f"box:{assignment.idempotency_key}:release-pending"
                        ),
                    )
                )
                raise

            released = replace(
                assignment,
                status="released",
                box=None,
                last_error=None,
                updated_at=self.clock.now(),
            )
            self.assignment_store.save_assignment(released)
            self.event_store.save_state_change(
                StateChange(
                    paciente_id=paciente_id,
                    estado="box_released",
                    fecha_hora=released.updated_at,
                    motivo=f"box liberado: {assignment.box}",
                    source="beds",
                    event_id=f"box:{assignment.idempotency_key}:released",
                )
            )

    async def request_box(self, paciente_id: str) -> BoxAssignment:
        now = self.clock.now()
        states = self._patient_states(now)
        state = states.get(paciente_id)
        if state is None or state.status is not PatientStatus.WAITING:
            raise PatientNotWaitingError(
                f"{paciente_id!r} is not currently waiting for attention"
            )

        existing = self.assignment_store.get_assignment(paciente_id)
        if existing is not None and existing.status == "assigned":
            return existing
        key = existing.idempotency_key if existing else f"box:{paciente_id}"
        previous_attempts = existing.attempts if existing else 0
        self.assignment_store.save_assignment(
            BoxAssignment(
                paciente_id=paciente_id,
                idempotency_key=key,
                status="pending",
                box=None,
                attempts=previous_attempts,
                last_error=None,
                updated_at=now,
            )
        )
        if existing is None or existing.status == "cancelled":
            self.event_store.save_state_change(
                StateChange(
                    paciente_id=paciente_id,
                    estado="pending_box",
                    fecha_hora=now,
                    motivo="asignación de box solicitada",
                    source="beds",
                    event_id=f"box:{key}:pending:{now.isoformat()}",
                )
            )

        try:
            allocation = await self.beds_gateway.assign_box(paciente_id, key)
        except BedsUnavailable as error:
            attempts = previous_attempts + error.attempts
            for attempt in error.attempt_metrics:
                self.assignment_store.record_bed_attempt(
                    paciente_id,
                    key,
                    attempt.duration_seconds,
                    attempt.outcome,
                    self.clock.now(),
                )
            pending = BoxAssignment(
                paciente_id=paciente_id,
                idempotency_key=key,
                status="pending",
                box=None,
                attempts=attempts,
                last_error=str(error),
                updated_at=self.clock.now(),
            )
            self.assignment_store.save_assignment(pending)
            alert = Alert(
                alert_id=f"box-unavailable:{paciente_id}:{key}",
                kind="box_unavailable",
                occurred_at=self.clock.now(),
                message=f"Asignación de box agotó {error.attempts} intentos",
                patient_id=paciente_id,
            )
            self.event_store.save_alert(alert)
            raise

        assigned = BoxAssignment(
            paciente_id=paciente_id,
            idempotency_key=key,
            status="assigned",
            box=allocation.box,
            attempts=previous_attempts + len(allocation.attempts),
            last_error=None,
            updated_at=self.clock.now(),
        )
        for attempt in allocation.attempts:
            self.assignment_store.record_bed_attempt(
                paciente_id,
                key,
                attempt.duration_seconds,
                attempt.outcome,
                assigned.updated_at,
            )
        self.assignment_store.save_assignment(assigned)
        self.event_store.save_state_change(
            StateChange(
                paciente_id=paciente_id,
                estado="box_assigned",
                fecha_hora=assigned.updated_at,
                motivo=f"box asignado: {allocation.box}",
                source="beds",
                event_id=f"box:{key}",
            )
        )
        return assigned

    async def retry_pending_assignments(self) -> list[BoxAssignment]:
        results: list[BoxAssignment] = []
        for assignment in self.assignment_store.list_pending_assignments():
            state = self._patient_states(self.clock.now()).get(assignment.paciente_id)
            if state is None or state.status is not PatientStatus.WAITING:
                self.assignment_store.save_assignment(
                    BoxAssignment(
                        paciente_id=assignment.paciente_id,
                        idempotency_key=assignment.idempotency_key,
                        status="cancelled",
                        box=None,
                        attempts=assignment.attempts,
                        last_error="patient is no longer waiting",
                        updated_at=self.clock.now(),
                    )
                )
                self.event_store.save_state_change(
                    StateChange(
                        paciente_id=assignment.paciente_id,
                        estado="pending_box_cancelled",
                        fecha_hora=self.clock.now(),
                        motivo="persona ya no está esperando",
                        source="system",
                        event_id=f"box:{assignment.idempotency_key}:cancelled",
                    )
                )
                continue
            try:
                results.append(await self.request_box(assignment.paciente_id))
            except BedsUnavailable:
                results.append(
                    self.assignment_store.get_assignment(assignment.paciente_id)
                    or assignment
                )
        return results

    def metrics(self) -> dict[str, int | float]:
        now = self.clock.now()
        queue = self.get_queue(now)
        bed_metrics = self.assignment_store.bed_metrics()
        return {
            **bed_metrics,
            "waiting": len(queue),
            "overdue_waiting": sum(entry.overdue for entry in queue),
            "pending_box": sum(
                1
                for entry in queue
                if (
                    (assignment := self.assignment_store.get_assignment(entry.paciente_id))
                    is not None
                    and assignment.status == "pending"
                )
            ),
        }

    def _evaluate_queue(self, at: datetime) -> tuple[QueueEntry, ...]:
        queue = calculate_queue(self._patient_states(at).values(), at)
        for entry in queue:
            evaluated = apply_waiting_rules(entry.state, at)
            if evaluated.escalada and evaluated.motivo_escalamiento:
                original_category = evaluated.categoria_original
                if original_category is None or evaluated.triage_at is None:
                    continue
                threshold = evaluated.triage_at + timedelta(
                    minutes=2 * OBJECTIVES_MINUTES[original_category],
                    microseconds=1,
                )
                self.event_store.save_state_change(
                    StateChange(
                        paciente_id=evaluated.paciente_id,
                        estado=f"escalada:C{original_category}->C{evaluated.categoria_efectiva}",
                        fecha_hora=threshold,
                        motivo=evaluated.motivo_escalamiento,
                        source="system",
                        event_id=f"escalation:{evaluated.paciente_id}:{evaluated.triage_at.isoformat()}",
                    )
                )
            if entry.overdue:
                threshold = entry.state.triage_at
                if threshold is not None:
                    threshold += timedelta(
                        minutes=entry.objective_minutes,
                        microseconds=1,
                    )
                    self.event_store.save_alert(
                        Alert(
                            alert_id=f"overdue:{entry.paciente_id}:{entry.state.triage_at.isoformat()}",
                            kind="wait_overdue",
                            occurred_at=threshold,
                            message=(
                                f"{entry.paciente_id} excedió el objetivo de espera "
                                f"de C{entry.state.categoria_original}"
                            ),
                            patient_id=entry.paciente_id,
                        )
                    )

        now = at
        last_saturation_alert = self.event_store.last_alert_at("saturation")
        if should_alert_saturation(queue, last_saturation_alert, now):
            self.event_store.save_alert(
                Alert(
                    alert_id=f"saturation:{now.isoformat()}",
                    kind="saturation",
                    occurred_at=now,
                    message="Saturación: cinco o más personas esperando en C3",
                )
            )
        return queue

    def _patient_states(self, through: datetime) -> dict[str, PatientState]:
        states: dict[str, PatientState] = {}
        records = self.event_store.list_event_records(through=through)
        for record in records:
            try:
                states[record.event.paciente_id] = apply_event(
                    states.get(record.event.paciente_id),
                    record.event,
                )
            except (InvalidEventData, InvalidEventOrder):
                # Persisted accepted events should always replay; surface corruption.
                raise RuntimeError(
                    f"accepted event {record.event.event_id!r} cannot be replayed"
                )
        for paciente_id, state in tuple(states.items()):
            if state.status is not PatientStatus.WAITING:
                continue
            assignment = self.assignment_store.get_assignment(paciente_id)
            if assignment is None:
                continue
            if assignment.status == "pending":
                states[paciente_id] = replace(state, pending_box=True)
            elif assignment.status == "assigned":
                states[paciente_id] = replace(state, box=assignment.box)
        return states

    @staticmethod
    def _replay(events: Iterable[Event]) -> PatientState | None:
        state: PatientState | None = None
        for event in events:
            state = apply_event(state, event)
        return state

    def _reject(
        self,
        event: Event,
        reason: str,
        source: str,
        received_at: datetime,
    ) -> EventResult:
        self.event_store.save_event_record(
            StoredEvent(
                event=event,
                received_at=received_at,
                source=source,
                accepted=False,
                rejection_reason=reason,
            )
        )
        return EventResult(event.event_id, "rejected", reason)

    def _record_event_conflict(
        self,
        event: Event,
        source: str,
        received_at: datetime,
        reason: str,
    ) -> None:
        self.event_store.record_event_conflict(
            StoredEvent(
                event=event,
                received_at=received_at,
                source=source,
                accepted=False,
                rejection_reason=reason,
            )
        )

    def _cancel_stale_pending_assignment(
        self,
        paciente_id: str,
        now: datetime,
    ) -> None:
        assignment = self.assignment_store.get_assignment(paciente_id)
        if assignment is None or assignment.status != "pending":
            return
        self.assignment_store.save_assignment(
            BoxAssignment(
                paciente_id=paciente_id,
                idempotency_key=assignment.idempotency_key,
                status="cancelled",
                box=None,
                attempts=assignment.attempts,
                last_error="reconciled as already in care",
                updated_at=now,
            )
        )
        self.event_store.save_state_change(
            StateChange(
                paciente_id=paciente_id,
                estado="pending_box_cancelled",
                fecha_hora=now,
                motivo="reconciliado como persona ya atendida",
                source="reconciliation",
                event_id=f"box:{assignment.idempotency_key}:cancelled",
            )
        )

    def _box_mismatch(self, event: Event) -> bool:
        if event.tipo is not EventType.INICIO_ATENCION:
            return False
        assignment = self.assignment_store.get_assignment(event.paciente_id)
        return (
            assignment is not None
            and assignment.status == "assigned"
            and assignment.box != event.box
        )
