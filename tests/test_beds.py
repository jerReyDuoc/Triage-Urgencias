from __future__ import annotations

import asyncio
import json
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from urgencias.application.ports import BedsUnavailable
from urgencias.domain.entities import Event, EventType
from urgencias.infrastructure.beds_client import BedsHttpClient
from urgencias.infrastructure.beds_simulator.api import create_app as create_beds_app
from urgencias.infrastructure.beds_simulator.simulator import BedsSimulatorConfig

from conftest import FrozenClock


def _waiting_patient(service, patient_id: str = "PAC-BEDS") -> None:
    service.process_batch(
        [
            Event(
                f"{patient_id}-ARR",
                patient_id,
                EventType.LLEGADA,
                datetime(2026, 12, 16, 9, 0),
            ),
            Event(
                f"{patient_id}-TRI",
                patient_id,
                EventType.TRIAGE,
                datetime(2026, 12, 16, 9, 1),
                categoria=4,
            ),
        ]
    )


def test_ca5_two_failures_then_one_idempotent_assignment(service_factory):
    requests = []
    assignments = {}
    scripted_statuses = [503, 503, 200]

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append((body, request.extensions.get("timeout")))
        if scripted_statuses.pop(0) == 503:
            return httpx.Response(503, request=request)
        key = body["clave"]
        assignments.setdefault(key, {"paciente_id": body["paciente_id"], "box": "BOX-9"})
        return httpx.Response(200, json=assignments[key], request=request)

    async_client = httpx.AsyncClient(
        base_url="http://beds.test",
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(3.0),
    )
    gateway = BedsHttpClient("http://beds.test", client=async_client)
    service = service_factory(
        clock=FrozenClock(datetime(2026, 12, 16, 10, 0)),
        beds_gateway=gateway,
    )
    _waiting_patient(service)

    assignment = asyncio.run(service.request_box("PAC-BEDS"))

    assert assignment.status == "assigned"
    assert assignment.box == "BOX-9"
    assert assignment.attempts == 3
    assert [body["clave"] for body, _ in requests] == ["box:PAC-BEDS"] * 3
    assert all(timeout["read"] == 3.0 for _, timeout in requests)
    assert len(assignments) == 1
    assert service.assignment_store.get_assignment("PAC-BEDS") == assignment
    assert service.assignment_store.bed_metrics()["attempts"] == 3
    asyncio.run(async_client.aclose())


def test_ca6_exhausted_retries_leave_patient_pending_in_queue(service_factory):
    requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503, request=request)

    async_client = httpx.AsyncClient(
        base_url="http://beds.test",
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(3.0),
    )
    gateway = BedsHttpClient("http://beds.test", client=async_client)
    service = service_factory(
        clock=FrozenClock(datetime(2026, 12, 16, 10, 0)),
        beds_gateway=gateway,
    )
    _waiting_patient(service, "PAC-PENDING")

    with pytest.raises(BedsUnavailable) as error:
        asyncio.run(service.request_box("PAC-PENDING"))

    assignment = service.assignment_store.get_assignment("PAC-PENDING")
    assert error.value.attempts == 3
    assert len(requests) == 3
    assert assignment is not None
    assert assignment.status == "pending"
    assert assignment.attempts == 3
    assert assignment.idempotency_key == "box:PAC-PENDING"
    queue = service.get_queue(datetime(2026, 12, 16, 10, 0))
    assert [entry.paciente_id for entry in queue] == ["PAC-PENDING"]
    assert queue[0].state.pending_box is True
    assert any(alert.kind == "box_unavailable" for alert in service.event_store.list_alerts())
    asyncio.run(async_client.aclose())


def test_timeout_failures_are_bounded_and_retried_with_same_key():
    observations = []

    async def handler(request: httpx.Request) -> httpx.Response:
        observations.append(
            (request.url.path, request.extensions.get("timeout"), request.content)
        )
        raise httpx.ReadTimeout("simulated timeout", request=request)

    async_client = httpx.AsyncClient(
        base_url="http://beds.test",
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(3.0),
    )
    gateway = BedsHttpClient("http://beds.test", client=async_client)

    with pytest.raises(BedsUnavailable) as error:
        asyncio.run(gateway.assign_box("PAC-TIMEOUT", "idem:PAC-TIMEOUT"))

    assert error.value.attempts == 3
    assert len(observations) == 3
    assert all(path == "/asignar" for path, _, _ in observations)
    assert all(timeout["read"] == 3.0 for _, timeout, _ in observations)
    assert all(b'"clave":"idem:PAC-TIMEOUT"' in content for _, _, content in observations)
    assert [item.outcome for item in gateway.metrics.observations] == ["timeout"] * 3
    asyncio.run(async_client.aclose())


def test_simulator_idempotency_seeded_failure_and_fast_mode(monkeypatch):
    from urgencias.infrastructure.beds_simulator import simulator as simulator_module

    sleeps = []

    async def fake_sleep(duration: float) -> None:
        sleeps.append(duration)

    monkeypatch.setattr(simulator_module.asyncio, "sleep", fake_sleep)
    app = create_beds_app(
        BedsSimulatorConfig(
            seed=1,
            fast_mode=True,
            minimum_latency_seconds=6.0,
            maximum_latency_seconds=6.0,
        )
    )
    client = TestClient(app)
    payload = {"paciente_id": "PAC-SIM", "clave": "stable-key"}

    first = client.post("/asignar", json=payload)
    assert first.status_code == 503
    retry = client.post("/asignar", json=payload)
    assert retry.status_code == 200
    repeat = client.post("/asignar", json=payload)
    assert repeat.status_code == 200
    assert repeat.json() == retry.json()
    assert client.get("/estado").json() == [retry.json()]
    # A repeated successful idempotency key is returned before any new wait.
    assert sleeps == [0.6, 0.6]


def test_simulator_persists_idempotent_assignment_across_app_recreation(tmp_path):
    database = tmp_path / "beds-simulator.sqlite3"
    config = BedsSimulatorConfig(
        seed=0,
        fast_mode=True,
        minimum_latency_seconds=0,
        maximum_latency_seconds=0,
    )
    payload = {"paciente_id": "PAC-PERSISTED", "clave": "persisted-key"}

    with TestClient(create_beds_app(config, database_path=database)) as first_client:
        first_response = first_client.post("/asignar", json=payload)
        assert first_response.status_code == 200
        first_assignment = first_response.json()
        assert first_client.get("/estado").json() == [first_assignment]

    with TestClient(create_beds_app(config, database_path=database)) as restarted_client:
        retry_response = restarted_client.post("/asignar", json=payload)
        assert retry_response.status_code == 200
        assert retry_response.json() == first_assignment
        assert restarted_client.get("/estado").json() == [first_assignment]


def test_simulator_releases_and_reuses_box(tmp_path, monkeypatch):
    database = tmp_path / "beds-simulator-release.sqlite3"
    config = BedsSimulatorConfig(
        seed=0,
        fast_mode=True,
        minimum_latency_seconds=0,
        maximum_latency_seconds=0,
    )
    first_payload = {"paciente_id": "PAC-RELEASED", "clave": "key-released"}
    next_payload = {"paciente_id": "PAC-NEXT", "clave": "key-next"}

    with TestClient(create_beds_app(config, database_path=database)) as client:
        monkeypatch.setattr(
            client.app.state.beds_simulator._random,
            "randrange",
            lambda *_: 1,
        )
        first = client.post("/asignar", json=first_payload)
        assert first.status_code == 200
        assert first.json()["box"] == "BOX-1"

        released = client.delete("/asignar/PAC-RELEASED")
        assert released.status_code == 200
        assert released.json() == {
            "paciente_id": "PAC-RELEASED",
            "box": "BOX-1",
            "liberado": True,
        }
        assert client.get("/estado").json() == []

    with TestClient(create_beds_app(config, database_path=database)) as restarted_client:
        monkeypatch.setattr(
            restarted_client.app.state.beds_simulator._random,
            "randrange",
            lambda *_: 1,
        )
        assert restarted_client.get("/estado").json() == []
        assert (
            restarted_client.delete("/asignar/PAC-RELEASED").json()["liberado"]
            is False
        )

        next_assignment = restarted_client.post("/asignar", json=next_payload)
        assert next_assignment.status_code == 200
        assert next_assignment.json()["box"] == "BOX-1"
        assert restarted_client.get("/estado").json() == [next_assignment.json()]
        assert restarted_client.post("/asignar", json=first_payload).status_code == 409


@pytest.mark.parametrize("terminal_type", ["alta", "hospitalizacion"])
def test_terminal_event_releases_box_for_reuse(
    tmp_path,
    monkeypatch,
    terminal_type: str,
):
    from urgencias.main import create_app

    beds_app = create_beds_app(
        BedsSimulatorConfig(
            seed=0,
            fast_mode=True,
            minimum_latency_seconds=0,
            maximum_latency_seconds=0,
        )
    )
    monkeypatch.setattr(
        beds_app.state.beds_simulator._random,
        "randrange",
        lambda *_: 1,
    )

    async def run_scenario():
        beds_http = httpx.AsyncClient(
            base_url="http://beds.test",
            transport=httpx.ASGITransport(app=beds_app),
        )
        gateway = BedsHttpClient("http://beds.test", client=beds_http)
        clock = FrozenClock(datetime(2026, 12, 16, 10, 0))
        app = create_app(
            db_path=tmp_path / f"urgencias-{terminal_type}.sqlite3",
            beds_gateway=gateway,
            clock=clock,
        )
        async with httpx.AsyncClient(
            base_url="http://urgencias.test",
            transport=httpx.ASGITransport(app=app),
        ) as api:
            for event in (
                {
                    "event_id": "PAC-ONE-ARR",
                    "paciente_id": "PAC-ONE",
                    "tipo": "llegada",
                    "fecha_hora": "2026-12-16T09:00:00",
                },
                {
                    "event_id": "PAC-ONE-TRI",
                    "paciente_id": "PAC-ONE",
                    "tipo": "triage",
                    "fecha_hora": "2026-12-16T09:01:00",
                    "categoria": 3,
                },
            ):
                response = await api.post("/events", json=event)
                assert response.json()["status"] == "accepted"

            first_assignment = await api.post(
                "/patients/PAC-ONE/box-assignment"
            )
            assert first_assignment.status_code == 200
            first_box = first_assignment.json()["box"]
            assert first_box == "BOX-1"

            started = await api.post(
                "/events",
                json={
                    "event_id": "PAC-ONE-CARE",
                    "paciente_id": "PAC-ONE",
                    "tipo": "inicio_atencion",
                    "fecha_hora": "2026-12-16T09:02:00",
                    "box": first_box,
                },
            )
            assert started.json()["status"] == "accepted"

            terminal = await api.post(
                "/events",
                json={
                    "event_id": "PAC-ONE-END",
                    "paciente_id": "PAC-ONE",
                    "tipo": terminal_type,
                    "fecha_hora": "2026-12-16T09:03:00",
                },
            )
            assert terminal.json()["status"] == "accepted"
            assert (await beds_http.get("/estado")).json() == []

            for event in (
                {
                    "event_id": "PAC-TWO-ARR",
                    "paciente_id": "PAC-TWO",
                    "tipo": "llegada",
                    "fecha_hora": "2026-12-16T09:00:00",
                },
                {
                    "event_id": "PAC-TWO-TRI",
                    "paciente_id": "PAC-TWO",
                    "tipo": "triage",
                    "fecha_hora": "2026-12-16T09:01:00",
                    "categoria": 3,
                },
            ):
                response = await api.post("/events", json=event)
                assert response.json()["status"] == "accepted"

            second_assignment = await api.post(
                "/patients/PAC-TWO/box-assignment"
            )
            assert second_assignment.status_code == 200
            assert second_assignment.json()["box"] == first_box
            released_record = app.state.store.get_assignment("PAC-ONE")
            active_record = app.state.store.get_assignment("PAC-TWO")
            assert released_record is not None
            assert released_record.status == "released"
            assert released_record.box is None
            assert active_record is not None
            assert active_record.status == "assigned"
        await beds_http.aclose()

    asyncio.run(run_scenario())
