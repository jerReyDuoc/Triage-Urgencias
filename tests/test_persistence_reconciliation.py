from __future__ import annotations

from datetime import datetime

from urgencias.application.use_cases.urgency_service import UrgencyService
from urgencias.domain.entities import Event, EventType
from urgencias.infrastructure.persistence.sqlite import SQLiteStore

from conftest import FrozenClock, UnusedBedsGateway


def test_sqlite_persists_events_and_recovery_import_is_idempotent(tmp_path):
    database = tmp_path / "recovery.sqlite3"
    clock = FrozenClock(datetime(2026, 12, 16, 12, 0))
    store = SQLiteStore(database)
    store.initialize()
    service = UrgencyService(store, store, UnusedBedsGateway(), clock)

    arrival = Event(
        "REC-ARR",
        "PAC-REC",
        EventType.LLEGADA,
        datetime(2026, 12, 16, 9, 0),
    )
    triage = Event(
        "REC-TRI",
        "PAC-REC",
        EventType.TRIAGE,
        datetime(2026, 12, 16, 9, 5),
        categoria=4,
    )
    manual_attendance = Event(
        "REC-CARE",
        "PAC-REC",
        EventType.INICIO_ATENCION,
        datetime(2026, 12, 16, 9, 20),
        box="BOX-MANUAL",
    )

    assert service.process_event(arrival).status == "accepted"
    assert [entry.paciente_id for entry in service.get_queue()] == []
    initial_recovery = service.import_recovery(
        [manual_attendance, triage],
        outage_id="OUTAGE-1",
    )
    assert initial_recovery.accepted == 2
    assert initial_recovery.duplicates == 0
    assert service.get_queue() == ()

    changes_before_repeat = store.list_state_changes("PAC-REC")
    repeat = service.import_recovery(
        [triage, manual_attendance],
        outage_id="OUTAGE-1",
    )
    assert repeat.accepted == 0
    assert repeat.duplicates == 2
    assert store.list_state_changes("PAC-REC") == changes_before_repeat

    reopened_store = SQLiteStore(database)
    reopened_store.initialize()
    reopened_service = UrgencyService(
        reopened_store,
        reopened_store,
        UnusedBedsGateway(),
        clock,
    )
    assert reopened_store.get_event_record("REC-ARR") is not None
    assert reopened_store.get_event_record("REC-TRI") is not None
    assert reopened_store.get_event_record("REC-CARE") is not None
    assert reopened_service.get_queue() == ()
    state_changes = reopened_store.list_state_changes("PAC-REC")
    assert [change.estado for change in state_changes] == [
        "arrived",
        "waiting",
        "in_care",
    ]
