"""Pure domain API for urgent-care events and queue rules."""

from .entities import Alert, Event, EventType, PatientState, PatientStatus
from .events import InvalidEventData, InvalidEventOrder, apply_event
from .queue import (
    OBJECTIVES_MINUTES,
    SATURATION_C3_THRESHOLD,
    SATURATION_COOLDOWN,
    QueueEntry,
    apply_waiting_rules,
    calculate_queue,
    is_saturated,
    objective_minutes,
    should_alert_saturation,
)

__all__ = [
    "Alert",
    "Event",
    "EventType",
    "InvalidEventData",
    "InvalidEventOrder",
    "OBJECTIVES_MINUTES",
    "PatientState",
    "PatientStatus",
    "QueueEntry",
    "SATURATION_C3_THRESHOLD",
    "SATURATION_COOLDOWN",
    "apply_event",
    "apply_waiting_rules",
    "calculate_queue",
    "is_saturated",
    "objective_minutes",
    "should_alert_saturation",
]
