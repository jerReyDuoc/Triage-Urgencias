from __future__ import annotations

import sqlite3
from contextvars import ContextVar, Token
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from urgencias.application.ports import (
    AssignmentStore,
    BoxAssignment,
    EventStore,
    StateChange,
    StoredEvent,
)
from urgencias.domain.entities import Alert, Event, EventType


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds")


class SQLiteStore(EventStore, AssignmentStore):
    """Durable event, audit, alert, and box-assignment repository."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._active_connection: ContextVar[sqlite3.Connection | None] = ContextVar(
            f"sqlite_connection_{id(self)}",
            default=None,
        )
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)

    def initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER NOT NULL UNIQUE,
                    event_id TEXT PRIMARY KEY,
                    paciente_id TEXT NOT NULL,
                    tipo TEXT NOT NULL,
                    fecha_hora TEXT NOT NULL,
                    categoria INTEGER,
                    box TEXT,
                    received_at TEXT NOT NULL,
                    source TEXT NOT NULL,
                    accepted INTEGER NOT NULL,
                    rejection_reason TEXT
                );
                CREATE TABLE IF NOT EXISTS event_conflicts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL,
                    paciente_id TEXT NOT NULL,
                    tipo TEXT NOT NULL,
                    fecha_hora TEXT NOT NULL,
                    categoria INTEGER,
                    box TEXT,
                    received_at TEXT NOT NULL,
                    source TEXT NOT NULL,
                    rejection_reason TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS state_changes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    paciente_id TEXT NOT NULL,
                    estado TEXT NOT NULL,
                    fecha_hora TEXT NOT NULL,
                    motivo TEXT NOT NULL,
                    source TEXT NOT NULL,
                    event_id TEXT,
                    UNIQUE (paciente_id, estado, fecha_hora, motivo, event_id)
                );
                CREATE TABLE IF NOT EXISTS alerts (
                    alert_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    message TEXT NOT NULL,
                    patient_id TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_alerts_kind_time
                    ON alerts (kind, occurred_at);

                CREATE TABLE IF NOT EXISTS assignments (
                    paciente_id TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL,
                    box TEXT UNIQUE,
                    attempts INTEGER NOT NULL,
                    last_error TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bed_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    paciente_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    duration_seconds REAL NOT NULL,
                    outcome TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                """
            )
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(events)").fetchall()
            }
            if "sequence" not in columns:
                connection.execute("ALTER TABLE events ADD COLUMN sequence INTEGER")
                connection.execute(
                    "UPDATE events SET sequence = rowid WHERE sequence IS NULL"
                )
                connection.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_events_sequence "
                    "ON events (sequence)"
                )
            connection.execute("DROP INDEX IF EXISTS idx_events_patient_time")
            connection.execute(
                """
                CREATE INDEX idx_events_patient_time
                ON events (paciente_id, fecha_hora, sequence)
                """
            )
            attempt_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(bed_attempts)"
                ).fetchall()
            }
            if "idempotency_key" not in attempt_columns:
                connection.execute(
                    "ALTER TABLE bed_attempts "
                    "ADD COLUMN idempotency_key TEXT NOT NULL DEFAULT ''"
                )

    def get_event_record(self, event_id: str) -> StoredEvent | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
        return self._stored_event(row) if row else None

    @contextmanager
    def event_transaction(self) -> Iterator[None]:
        active = self._active_connection.get()
        if active is not None:
            yield
            return

        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")
        token: Token[sqlite3.Connection | None] = self._active_connection.set(
            connection
        )
        try:
            yield
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            self._active_connection.reset(token)
            connection.close()

    def list_event_records(
        self,
        *,
        paciente_id: str | None = None,
        through: datetime | None = None,
        accepted_only: bool = True,
    ) -> list[StoredEvent]:
        clauses: list[str] = []
        values: list[object] = []
        if paciente_id is not None:
            clauses.append("paciente_id = ?")
            values.append(paciente_id)
        if through is not None:
            clauses.append("fecha_hora <= ?")
            values.append(_timestamp(through))
        if accepted_only:
            clauses.append("accepted = 1")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM events{where} ORDER BY fecha_hora, sequence",
                values,
            ).fetchall()
        return [self._stored_event(row) for row in rows]

    def save_event_record(self, record: StoredEvent) -> bool:
        with self.event_transaction():
            with self._connect() as connection:
                existing = connection.execute(
                    "SELECT * FROM events WHERE event_id = ?",
                    (record.event.event_id,),
                ).fetchone()
                if existing is not None:
                    return False
                sequence = connection.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 AS next_sequence FROM events"
                ).fetchone()["next_sequence"]
                connection.execute(
                    """
                    INSERT INTO events (
                        sequence, event_id, paciente_id, tipo, fecha_hora, categoria, box,
                        received_at, source, accepted, rejection_reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sequence,
                        record.event.event_id,
                        record.event.paciente_id,
                        record.event.tipo.value,
                        _timestamp(record.event.fecha_hora),
                        record.event.categoria,
                        record.event.box,
                        _timestamp(record.received_at),
                        record.source,
                        int(record.accepted),
                        record.rejection_reason,
                    ),
                )
        return True

    def record_event_conflict(self, record: StoredEvent) -> None:
        if record.accepted or not record.rejection_reason:
            raise ValueError("conflict records must be rejected with a reason")
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO event_conflicts (
                    event_id, paciente_id, tipo, fecha_hora, categoria, box,
                    received_at, source, rejection_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.event.event_id,
                    record.event.paciente_id,
                    record.event.tipo.value,
                    _timestamp(record.event.fecha_hora),
                    record.event.categoria,
                    record.event.box,
                    _timestamp(record.received_at),
                    record.source,
                    record.rejection_reason,
                ),
            )

    def list_event_conflicts(self) -> list[StoredEvent]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM event_conflicts ORDER BY received_at, id"
            ).fetchall()
        return [
            StoredEvent(
                event=Event(
                    event_id=row["event_id"],
                    paciente_id=row["paciente_id"],
                    tipo=EventType(row["tipo"]),
                    fecha_hora=datetime.fromisoformat(row["fecha_hora"]),
                    categoria=row["categoria"],
                    box=row["box"],
                ),
                received_at=datetime.fromisoformat(row["received_at"]),
                source=row["source"],
                accepted=False,
                rejection_reason=row["rejection_reason"],
            )
            for row in rows
        ]

    def save_state_change(self, change: StateChange) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO state_changes (
                    paciente_id, estado, fecha_hora, motivo, source, event_id
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    change.paciente_id,
                    change.estado,
                    _timestamp(change.fecha_hora),
                    change.motivo,
                    change.source,
                    change.event_id,
                ),
            )

    def list_state_changes(self, paciente_id: str | None = None) -> list[StateChange]:
        with self._connect() as connection:
            if paciente_id is None:
                rows = connection.execute(
                    "SELECT * FROM state_changes ORDER BY fecha_hora, id"
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM state_changes
                    WHERE paciente_id = ?
                    ORDER BY fecha_hora, id
                    """,
                    (paciente_id,),
                ).fetchall()
        return [
            StateChange(
                paciente_id=row["paciente_id"],
                estado=row["estado"],
                fecha_hora=datetime.fromisoformat(row["fecha_hora"]),
                motivo=row["motivo"],
                source=row["source"],
                event_id=row["event_id"],
            )
            for row in rows
        ]

    def save_alert(self, alert: Alert) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO alerts (
                    alert_id, kind, occurred_at, message, patient_id
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    alert.alert_id,
                    alert.kind,
                    _timestamp(alert.occurred_at),
                    alert.message,
                    alert.patient_id,
                ),
            )
        return cursor.rowcount == 1

    def last_alert_at(self, kind: str) -> datetime | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT MAX(occurred_at) AS occurred_at FROM alerts WHERE kind = ?",
                (kind,),
            ).fetchone()
        return (
            datetime.fromisoformat(row["occurred_at"])
            if row and row["occurred_at"]
            else None
        )

    def list_alerts(self) -> list[Alert]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM alerts ORDER BY occurred_at, alert_id"
            ).fetchall()
        return [
            Alert(
                alert_id=row["alert_id"],
                kind=row["kind"],
                occurred_at=datetime.fromisoformat(row["occurred_at"]),
                message=row["message"],
                patient_id=row["patient_id"],
            )
            for row in rows
        ]

    def get_assignment(self, paciente_id: str) -> BoxAssignment | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM assignments WHERE paciente_id = ?",
                (paciente_id,),
            ).fetchone()
        return self._assignment_from_row(row) if row else None

    def list_pending_assignments(self) -> list[BoxAssignment]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM assignments
                WHERE status = 'pending'
                ORDER BY updated_at, paciente_id
                """
            ).fetchall()
        return [self._assignment_from_row(row) for row in rows]

    def save_assignment(self, assignment: BoxAssignment) -> None:
        with self._connect() as connection:
            current = connection.execute(
                "SELECT * FROM assignments WHERE paciente_id = ?",
                (assignment.paciente_id,),
            ).fetchone()
            if current is not None and current["status"] == "assigned":
                if assignment.status == "released" and assignment.box is None:
                    connection.execute(
                        """
                        UPDATE assignments
                        SET status = 'released', box = NULL, last_error = NULL,
                            updated_at = ?
                        WHERE paciente_id = ?
                        """,
                        (_timestamp(assignment.updated_at), assignment.paciente_id),
                    )
                    return
                if current["box"] != assignment.box:
                    raise ValueError(
                        f"{assignment.paciente_id!r} already has an assigned box"
                    )
                return
            connection.execute(
                """
                INSERT INTO assignments (
                    paciente_id, idempotency_key, status, box, attempts,
                    last_error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(paciente_id) DO UPDATE SET
                    status = excluded.status,
                    box = excluded.box,
                    attempts = excluded.attempts,
                    last_error = excluded.last_error,
                    updated_at = excluded.updated_at
                """,
                (
                    assignment.paciente_id,
                    assignment.idempotency_key,
                    assignment.status,
                    assignment.box,
                    assignment.attempts,
                    assignment.last_error,
                    _timestamp(assignment.updated_at),
                ),
            )

    def record_bed_attempt(
        self,
        paciente_id: str,
        idempotency_key: str,
        duration_seconds: float,
        outcome: str,
        recorded_at: datetime,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO bed_attempts (
                    paciente_id, idempotency_key, duration_seconds, outcome, recorded_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    paciente_id,
                    idempotency_key,
                    duration_seconds,
                    outcome,
                    _timestamp(recorded_at),
                ),
            )

    def bed_metrics(self) -> dict[str, float | int]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS attempts,
                       COALESCE(SUM(duration_seconds), 0) AS total_duration,
                       COALESCE(AVG(duration_seconds), 0) AS average_duration,
                       SUM(CASE WHEN outcome = 'success' THEN 1 ELSE 0 END) AS successes,
                       SUM(CASE WHEN outcome != 'success' THEN 1 ELSE 0 END) AS failures,
                       COUNT(DISTINCT idempotency_key) AS operations
                FROM bed_attempts
                """
            ).fetchone()
        return {
            "attempts": int(row["attempts"]),
            "total_duration_seconds": float(row["total_duration"]),
            "average_duration_seconds": float(row["average_duration"]),
            "successes": int(row["successes"] or 0),
            "failures": int(row["failures"] or 0),
            "retries": max(int(row["attempts"]) - int(row["operations"]), 0),
        }

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        active = self._active_connection.get()
        if active is not None:
            yield active
            return
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> Event:
        return Event(
            event_id=row["event_id"],
            paciente_id=row["paciente_id"],
            tipo=EventType(row["tipo"]),
            fecha_hora=datetime.fromisoformat(row["fecha_hora"]),
            categoria=row["categoria"],
            box=row["box"],
        )

    @classmethod
    def _stored_event(cls, row: sqlite3.Row) -> StoredEvent:
        return StoredEvent(
            event=cls._event_from_row(row),
            received_at=datetime.fromisoformat(row["received_at"]),
            source=row["source"],
            accepted=bool(row["accepted"]),
            rejection_reason=row["rejection_reason"],
        )

    @staticmethod
    def _assignment_from_row(row: sqlite3.Row) -> BoxAssignment:
        return BoxAssignment(
            paciente_id=row["paciente_id"],
            idempotency_key=row["idempotency_key"],
            status=row["status"],
            box=row["box"],
            attempts=row["attempts"],
            last_error=row["last_error"],
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )
