from __future__ import annotations

from datetime import datetime, timedelta

from urgencias.domain.entities import Event, EventType

from conftest import (
    FrozenClock,
    load_acceptance_fixture,
    load_jsonl_fixture,
)


def as_event(payload: dict) -> Event:
    return Event(
        event_id=payload["event_id"],
        paciente_id=payload["paciente_id"],
        tipo=EventType(payload["tipo"]),
        fecha_hora=datetime.fromisoformat(payload["fecha_hora"]),
        categoria=payload.get("categoria"),
        box=payload.get("box"),
    )


def test_ca1_ca2_queue_order_and_reason(service_factory):
    acceptance = load_acceptance_fixture()["criterios_1_y_2"]
    cutoff = datetime.fromisoformat(acceptance["corte"])
    target_patients = {"PAC-101", "PAC-102", "PAC-103", "PAC-104"}
    fixture_events = [
        as_event(payload)
        for payload in load_jsonl_fixture("sistema_camas_simulado.md")
        if payload["paciente_id"] in target_patients
        and datetime.fromisoformat(payload["fecha_hora"]) <= cutoff
    ]
    service = service_factory(clock=FrozenClock(cutoff))

    result = service.process_batch(fixture_events, received_at=cutoff)
    queue = service.get_queue(cutoff)

    expected = acceptance["cola_esperada"]
    assert [entry.paciente_id for entry in queue] == [
        patient["paciente_id"] for patient in expected
    ]
    assert [
        {
            "paciente_id": entry.paciente_id,
            "categoria_efectiva": entry.categoria_efectiva,
            "escalada": entry.state.escalada,
            "motivo": entry.state.motivo_escalamiento,
        }
        for entry in queue
    ] == expected
    assert result.rejected == ()


def test_ca3_repeated_event_id_has_no_repeated_effects(service_factory):
    cutoff = datetime(2026, 12, 16, 11, 5)
    service = service_factory(clock=FrozenClock(cutoff))
    arrival = Event(
        "IDEMP-ARRIVAL",
        "PAC-IDEMP",
        EventType.LLEGADA,
        datetime(2026, 12, 16, 10, 0),
    )
    triage = Event(
        "IDEMP-TRIAGE",
        "PAC-IDEMP",
        EventType.TRIAGE,
        datetime(2026, 12, 16, 10, 1),
        categoria=3,
    )

    assert service.process_event(arrival).status == "accepted"
    first = service.process_event(triage)
    snapshot_after_first = (
        service.get_queue(cutoff),
        service.event_store.list_state_changes("PAC-IDEMP"),
        service.event_store.list_alerts(),
        service.event_store.list_event_records(
            paciente_id="PAC-IDEMP", accepted_only=False
        ),
    )
    duplicate = service.process_event(triage)

    assert first.status == "accepted"
    assert duplicate.status == "duplicate"
    assert (
        service.get_queue(cutoff),
        service.event_store.list_state_changes("PAC-IDEMP"),
        service.event_store.list_alerts(),
        service.event_store.list_event_records(
            paciente_id="PAC-IDEMP", accepted_only=False
        ),
    ) == snapshot_after_first


def test_ca4_out_of_order_event_is_rejected_and_informed(service_factory):
    service = service_factory()
    arrival = Event(
        "ORDER-ARRIVAL",
        "PAC-ORDER",
        EventType.LLEGADA,
        datetime(2026, 12, 16, 10, 0),
    )
    premature_discharge = Event(
        "ORDER-DISCHARGE",
        "PAC-ORDER",
        EventType.ALTA,
        datetime(2026, 12, 16, 10, 1),
    )
    service.process_event(arrival)

    result = service.process_event(premature_discharge)
    stored = service.event_store.get_event_record("ORDER-DISCHARGE")

    assert result.status == "rejected"
    assert result.reason
    assert stored is not None
    assert stored.accepted is False
    assert stored.rejection_reason == result.reason


def test_all_events_through_noon_match_acceptance_and_saturation_alerts(
    service_factory,
):
    acceptance = load_acceptance_fixture()["dia_completo"]
    cutoff = datetime.fromisoformat(acceptance["corte"])
    payloads = [
        payload
        for payload in load_jsonl_fixture("sistema_camas_simulado.md")
        if datetime.fromisoformat(payload["fecha_hora"]) <= cutoff
    ]
    events = [as_event(payload) for payload in payloads]
    service = service_factory(clock=FrozenClock(cutoff))

    result = service.process_batch(events, received_at=cutoff)
    queue = service.get_queue(cutoff)

    assert len(payloads) == acceptance["eventos_hasta_el_corte"] == 161
    assert result.accepted + result.duplicates + len(result.rejected) == 161
    assert result.duplicates == acceptance["duplicados_ignorados"] == 5
    assert sorted(item.event_id for item in result.rejected) == sorted(
        acceptance["rechazados"]
    )
    assert all(item.reason for item in result.rejected)
    assert len(queue) == 25
    assert [
        (
            entry.paciente_id,
            entry.categoria_efectiva,
            entry.state.escalada,
        )
        for entry in queue
    ] == [
        (
            item["paciente_id"],
            item["categoria_efectiva"],
            item["escalada"],
        )
        for item in acceptance["cola_esperada"]
    ]

    expected_alert_times = acceptance["alertas_saturacion_a_lo_largo_del_dia"]
    saturation_alerts = sorted(
        alert.occurred_at.isoformat(timespec="minutes")
        for alert in service.event_store.list_alerts()
        if alert.kind == "saturation"
    )
    expected_through_cutoff = [
        timestamp for timestamp in expected_alert_times if timestamp <= cutoff.isoformat()
    ]
    assert saturation_alerts == expected_through_cutoff


def test_saturation_alert_threshold_and_one_per_hour(service_factory):
    initial_time = datetime(2026, 12, 16, 8, 0)
    clock = FrozenClock(initial_time)
    service = service_factory(clock=clock)
    events = []
    for index in range(5):
        patient_id = f"PAC-SAT-{index}"
        arrival_at = initial_time + timedelta(minutes=index)
        events.extend(
            [
                Event(
                    f"SAT-ARR-{index}",
                    patient_id,
                    EventType.LLEGADA,
                    arrival_at,
                ),
                Event(
                    f"SAT-TRI-{index}",
                    patient_id,
                    EventType.TRIAGE,
                    arrival_at + timedelta(seconds=1),
                    categoria=3,
                ),
            ]
        )

    service.process_batch(events)
    def saturation_alerts():
        return [
            alert
            for alert in service.event_store.list_alerts()
            if alert.kind == "saturation"
        ]

    assert len(saturation_alerts()) == 1

    last_alert_at = saturation_alerts()[0].occurred_at
    clock.value = last_alert_at + timedelta(minutes=59)
    service.get_queue(clock.now())
    assert len(saturation_alerts()) == 1

    clock.value = last_alert_at + timedelta(minutes=60)
    service.get_queue(clock.now())
    assert len(saturation_alerts()) == 2
