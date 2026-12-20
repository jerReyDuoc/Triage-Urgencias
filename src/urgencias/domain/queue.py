"""Pure waiting-time, queue ordering, escalation, and saturation rules."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from math import ceil
from types import MappingProxyType
from typing import Iterable, Mapping

from .entities import PatientState, PatientStatus


OBJECTIVES_MINUTES: Mapping[int, int] = MappingProxyType(
    {1: 0, 2: 10, 3: 60, 4: 120, 5: 240}
)
SATURATION_C3_THRESHOLD = 5
SATURATION_COOLDOWN = timedelta(minutes=60)


@dataclass(frozen=True, slots=True)
class QueueEntry:
    """A patient with evaluated waiting-time and priority information."""

    state: PatientState
    wait_duration: timedelta
    wait_minutes: int
    objective_minutes: int
    overdue: bool

    @property
    def paciente_id(self) -> str:
        return self.state.paciente_id

    @property
    def categoria_efectiva(self) -> int:
        # Queue entries are built only from states with a valid triage category.
        assert self.state.categoria_efectiva is not None
        return self.state.categoria_efectiva


def objective_minutes(categoria: int) -> int:
    """Return the waiting objective for a C1-C5 category."""
    if not isinstance(categoria, int) or isinstance(categoria, bool):
        raise ValueError("categoria must be an integer from 1 to 5")
    try:
        return OBJECTIVES_MINUTES[categoria]
    except KeyError as error:
        raise ValueError("categoria must be from 1 to 5") from error


def apply_waiting_rules(state: PatientState, at: datetime) -> PatientState:
    """Return a waiting state with any currently due one-time escalation applied."""
    if state.status is not PatientStatus.WAITING:
        return state
    if state.triage_at is None or state.categoria_original is None:
        raise ValueError("waiting state requires triage_at and categoria_original")
    if state.categoria_efectiva is None:
        raise ValueError("waiting state requires categoria_efectiva")

    wait = _waiting_duration(state, at)
    original = state.categoria_original
    objective = objective_minutes(original)
    if (
        state.escalada
        or original not in (3, 4, 5)
        or wait <= timedelta(minutes=2 * objective)
    ):
        return state

    escalated_to = original - 1
    reason_wait_minutes = _ceil_minutes(wait)
    reason = (
        f"escalada de C{original} a C{escalated_to}: espera "
        f"{reason_wait_minutes} min > 2 x {objective} min"
    )
    return replace(
        state,
        categoria_efectiva=escalated_to,
        escalada=True,
        motivo_escalamiento=reason,
    )


def calculate_queue(
    states: Iterable[PatientState],
    at: datetime,
) -> tuple[QueueEntry, ...]:
    """Evaluate and sort waiting patients by effective category and wait time.

    Patients remain in the queue while ``pending_box`` is true. Only lifecycle
    status ``waiting`` with a completed triage is included.
    """
    entries: list[QueueEntry] = []
    for state in states:
        if state.status is not PatientStatus.WAITING:
            continue
        evaluated = apply_waiting_rules(state, at)
        if evaluated.triage_at is None or evaluated.categoria_original is None:
            raise ValueError("waiting state requires completed triage")
        if evaluated.categoria_efectiva is None:
            raise ValueError("waiting state requires categoria_efectiva")

        wait = _waiting_duration(evaluated, at)
        objective = objective_minutes(evaluated.categoria_original)
        entries.append(
            QueueEntry(
                state=evaluated,
                wait_duration=wait,
                wait_minutes=int(wait.total_seconds() // 60),
                objective_minutes=objective,
                overdue=wait > timedelta(minutes=objective),
            )
        )

    entries.sort(
        key=lambda entry: (
            entry.categoria_efectiva,
            -entry.wait_duration.total_seconds(),
            entry.state.triage_at,
            entry.paciente_id,
        )
    )
    return tuple(entries)


def is_saturated(queue: Iterable[QueueEntry]) -> bool:
    """Whether at least five waiting patients have effective category C3."""
    return sum(entry.categoria_efectiva == 3 for entry in queue) >= (
        SATURATION_C3_THRESHOLD
    )


def should_alert_saturation(
    queue: Iterable[QueueEntry],
    last_alert_at: datetime | None,
    now: datetime,
) -> bool:
    """Return whether saturation is active and its 60-minute cooldown has elapsed."""
    if not is_saturated(queue):
        return False
    if last_alert_at is None:
        return True
    try:
        elapsed = now - last_alert_at
    except TypeError as error:
        raise ValueError("alert timestamps must use comparable timezones") from error
    return elapsed >= SATURATION_COOLDOWN


def _waiting_duration(state: PatientState, at: datetime) -> timedelta:
    assert state.triage_at is not None
    try:
        duration = at - state.triage_at
    except TypeError as error:
        raise ValueError("triage_at and at must use comparable timezones") from error
    if duration < timedelta(0):
        raise ValueError("queue evaluation time cannot precede triage_at")
    return duration


def _ceil_minutes(duration: timedelta) -> int:
    return ceil(duration.total_seconds() / 60)
