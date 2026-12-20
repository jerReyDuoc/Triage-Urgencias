from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier

from fastapi.testclient import TestClient

from urgencias.application.use_cases.urgency_service import UrgencyService
from urgencias.domain.entities import Event, EventType, PatientStatus
from urgencias.domain.events import apply_event
from urgencias.infrastructure.persistence.sqlite import SQLiteStore

from conftest import FrozenClock, UnusedBedsGateway


def test_same_timestamp_arrival_precedes_triage_and_survives_sqlite_restart(
    tmp_path,
):
    database = tmp_path / "same-timestamp.sqlite3"
    cutoff = datetime(2026, 12, 20, 10, 15)
    event_time = datetime(2026, 12, 20, 10, 0)
    store = SQLiteStore(database)
    store.initialize()
    service = UrgencyService(
        store,
        store,
        UnusedBedsGateway(),
        FrozenClock(cutoff),
    )
    arrival = Event("EV-Z", "PAC-SAME-TIME", EventType.LLEGADA, event_time)
    triage = Event(
        "EV-A",
        "PAC-SAME-TIME",
        EventType.TRIAGE,
        event_time,
        categoria=4,
    )

    # Deliberately submit triage first; equal timestamps must respect lifecycle.
    result = service.process_batch([triage, arrival], received_at=cutoff)

    assert result.accepted == 2
    assert result.duplicates == 0
    assert result.rejected == ()
    queue = service.get_queue(cutoff)
    assert [entry.paciente_id for entry in queue] == ["PAC-SAME-TIME"]
    assert queue[0].categoria_efectiva == 4
    persisted_order = [
        record.event.event_id
        for record in store.list_event_records(
            paciente_id="PAC-SAME-TIME",
            accepted_only=True,
        )
    ]
    assert persisted_order == ["EV-Z", "EV-A"]

    reopened_store = SQLiteStore(database)
    reopened_store.initialize()
    restarted_service = UrgencyService(
        reopened_store,
        reopened_store,
        UnusedBedsGateway(),
        FrozenClock(cutoff),
    )
    restarted_queue = restarted_service.get_queue(cutoff)
    assert [entry.paciente_id for entry in restarted_queue] == ["PAC-SAME-TIME"]
    assert restarted_queue[0].categoria_efectiva == 4

    replayed_state = None
    for record in reopened_store.list_event_records(
        paciente_id="PAC-SAME-TIME",
        accepted_only=True,
    ):
        replayed_state = apply_event(replayed_state, record.event)
    assert replayed_state is not None
    assert replayed_state.status is PatientStatus.WAITING


def test_recovery_conflict_is_reported_without_aborting_valid_events_and_audits_times(
    tmp_path,
    monkeypatch,
):
    received_at = datetime(2026, 12, 20, 12, 0)
    monkeypatch.setenv(
        "URGENCIAS_DB_PATH",
        str(tmp_path / "default-api.sqlite3"),
    )
    # Import after setting the environment so module-level app setup stays in tmp_path.
    from urgencias.main import create_app

    app = create_app(
        db_path=tmp_path / "recovery-api.sqlite3",
        beds_gateway=UnusedBedsGateway(),
        clock=FrozenClock(received_at),
    )
    occurrence = "2026-12-20T09:00:00"
    with TestClient(app) as client:
        original = client.post(
            "/events",
            json={
                "event_id": "EV-CONFLICT",
                "paciente_id": "PAC-ORIGINAL",
                "tipo": "llegada",
                "occurred_at": occurrence,
            },
        )
        assert original.status_code == 200
        assert original.json()["status"] == "accepted"

        imported = client.post(
            "/reconciliation/import",
            json={
                "outage_id": "OUTAGE-CONFLICT-1",
                "events": [
                    {
                        "event_id": "EV-CONFLICT",
                        "paciente_id": "PAC-ALTERED",
                        "tipo": "llegada",
                        "occurred_at": occurrence,
                    },
                    {
                        "event_id": "EV-VALID-ARR",
                        "paciente_id": "PAC-VALID-REMAINS",
                        "tipo": "llegada",
                        "occurred_at": "2026-12-20T10:00:00",
                    },
                    {
                        "event_id": "EV-VALID-TRI",
                        "paciente_id": "PAC-VALID-REMAINS",
                        "tipo": "triage",
                        "occurred_at": "2026-12-20T10:01:00",
                        "categoria": 4,
                    },
                ],
            },
        )

        assert imported.status_code == 200
        result = imported.json()
        assert result["accepted"] == 2
        assert result["duplicates"] == 0
        assert [
            (item["event_id"], item["status"])
            for item in result["rejected"]
        ] == [("EV-CONFLICT", "conflict")]
        assert result["rejected"][0]["reason"]

        queue = client.get(
            "/queue",
            params={"at": "2026-12-20T11:00:00"},
        )
        assert queue.status_code == 200
        assert [item["paciente_id"] for item in queue.json()] == [
            "PAC-VALID-REMAINS"
        ]

        rejections = client.get("/events/rejections")
        assert rejections.status_code == 200
        recorded = [
            item for item in rejections.json()
            if item["event_id"] == "EV-CONFLICT"
        ]
        assert len(recorded) == 1
        assert recorded[0]["paciente_id"] == "PAC-ALTERED"
        assert recorded[0]["fecha_hora"] == occurrence
        assert recorded[0]["received_at"] == received_at.isoformat()
        assert recorded[0]["received_at"] != recorded[0]["fecha_hora"]
        assert recorded[0]["source"] == "manual:OUTAGE-CONFLICT-1"

    stored_original = app.state.store.get_event_record("EV-CONFLICT")
    assert stored_original is not None
    assert stored_original.event.paciente_id == "PAC-ORIGINAL"
    assert stored_original.event.fecha_hora.isoformat() == occurrence
    conflicts = app.state.store.list_event_conflicts()
    assert len(conflicts) == 1
    assert conflicts[0].event.paciente_id == "PAC-ALTERED"


def test_concurrent_distinct_triages_accept_only_one_and_remain_replayable(
    service_factory,
):
    event_time = datetime(2026, 12, 20, 10, 5)
    service = service_factory(clock=FrozenClock(datetime(2026, 12, 20, 11, 0)))
    arrival = Event(
        "CONCURRENT-ARR",
        "PAC-CONCURRENT",
        EventType.LLEGADA,
        datetime(2026, 12, 20, 10, 0),
    )
    service.process_event(arrival)
    triages = [
        Event(
            "CONCURRENT-TRI-3",
            "PAC-CONCURRENT",
            EventType.TRIAGE,
            event_time,
            categoria=3,
        ),
        Event(
            "CONCURRENT-TRI-4",
            "PAC-CONCURRENT",
            EventType.TRIAGE,
            event_time,
            categoria=4,
        ),
    ]
    barrier = Barrier(2)

    def submit(event: Event):
        barrier.wait(timeout=5)
        return service.process_event(
            event,
            received_at=datetime(2026, 12, 20, 10, 6),
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(submit, triages))

    assert sorted(result.status for result in results) == ["accepted", "rejected"]
    records = service.event_store.list_event_records(
        paciente_id="PAC-CONCURRENT",
        accepted_only=True,
    )
    assert [record.event.event_id for record in records][0] == "CONCURRENT-ARR"
    assert len(records) == 2

    replayed_state = None
    for record in records:
        replayed_state = apply_event(replayed_state, record.event)
    assert replayed_state is not None
    assert replayed_state.status is PatientStatus.WAITING
    assert replayed_state.categoria_original in (3, 4)
    assert [entry.paciente_id for entry in service.get_queue()] == [
        "PAC-CONCURRENT"
    ]


def test_simulator_returns_conflict_when_idempotency_key_belongs_to_other_patient():
    from urgencias.infrastructure.beds_simulator.api import create_app
    from urgencias.infrastructure.beds_simulator.simulator import BedsSimulatorConfig

    client = TestClient(
        create_app(
            BedsSimulatorConfig(
                seed=0,
                fast_mode=True,
                minimum_latency_seconds=0,
                maximum_latency_seconds=0,
            )
        )
    )
    first = client.post(
        "/asignar",
        json={"paciente_id": "PAC-KEY-OWNER", "clave": "shared-key"},
    )
    assert first.status_code == 200

    conflicting = client.post(
        "/asignar",
        json={"paciente_id": "PAC-OTHER", "clave": "shared-key"},
    )

    assert conflicting.status_code == 409
    assignments = client.get("/estado")
    assert assignments.status_code == 200
    assert assignments.json() == [first.json()]
