"""Assignment rules with optional SQLite persistence, independent of HTTP."""

from __future__ import annotations

import asyncio
import random
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock


@dataclass(frozen=True)
class BedsSimulatorConfig:
    """Latency, reproducibility, and fast-mode settings for the simulator."""

    seed: int = 0
    fast_mode: bool = False
    minimum_latency_seconds: float = 0.0
    maximum_latency_seconds: float = 6.0

    def __post_init__(self) -> None:
        if self.minimum_latency_seconds < 0:
            raise ValueError("minimum_latency_seconds cannot be negative")
        if self.maximum_latency_seconds < self.minimum_latency_seconds:
            raise ValueError("maximum latency must be at least the minimum latency")
        if self.maximum_latency_seconds > 6.0:
            raise ValueError("maximum_latency_seconds cannot exceed 6")


@dataclass(frozen=True)
class Assignment:
    paciente_id: str
    box: str


class BedsSimulatorUnavailable(RuntimeError):
    """Signals a simulated HTTP 503 response."""


class BedsIdempotencyConflict(RuntimeError):
    """An idempotency key already belongs to a different patient."""

    def __init__(
        self,
        clave: str,
        existing_paciente_id: str,
        requested_paciente_id: str,
    ) -> None:
        self.clave = clave
        self.existing_paciente_id = existing_paciente_id
        self.requested_paciente_id = requested_paciente_id
        super().__init__(
            f"Idempotency key is already associated with patient "
            f"{existing_paciente_id!r}; cannot use it for {requested_paciente_id!r}"
        )


class BedsPatientAlreadyAssigned(RuntimeError):
    """A patient already owns a box and cannot receive another under a new key."""

    def __init__(
        self,
        paciente_id: str,
        box: str,
        existing_clave: str,
        requested_clave: str,
    ) -> None:
        self.paciente_id = paciente_id
        self.box = box
        self.existing_clave = existing_clave
        self.requested_clave = requested_clave
        super().__init__(
            f"Patient {paciente_id!r} already has {box!r} assigned under another key"
        )


class BedsAssignmentReleased(RuntimeError):
    """An idempotency key cannot create a new assignment after release."""


class BedsSimulator:
    """Seeded simulator that never assigns one box to two patients."""

    def __init__(
        self,
        config: BedsSimulatorConfig | None = None,
        database_path: str | Path | None = None,
    ) -> None:
        self.config = config or BedsSimulatorConfig()
        self._random = random.Random(self.config.seed)
        self._lock = Lock()
        self._assignments_by_key: dict[str, Assignment] = {}
        self._released_assignments: dict[str, Assignment] = {}
        self._connection: sqlite3.Connection | None = None
        if database_path is not None:
            path = Path(database_path)
            if str(database_path) != ":memory:":
                path.parent.mkdir(parents=True, exist_ok=True)
            self._connection = sqlite3.connect(
                str(database_path),
                timeout=30,
                isolation_level=None,
                check_same_thread=False,
            )
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS beds_assignments (
                    clave TEXT PRIMARY KEY,
                    paciente_id TEXT NOT NULL UNIQUE,
                    box TEXT NOT NULL UNIQUE
                )
                """
            )
            self._connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS
                    idx_beds_assignments_paciente_id
                ON beds_assignments (paciente_id)
                """
            )
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS beds_released_assignments (
                    clave TEXT PRIMARY KEY,
                    paciente_id TEXT NOT NULL,
                    box TEXT NOT NULL
                )
                """
            )
            self._reload_assignments()

    async def assign(self, paciente_id: str, clave: str) -> Assignment:
        """Apply simulated latency/failure and idempotently allocate a box."""
        with self._lock:
            existing = self._get_existing_assignment(clave, paciente_id)
            if existing is not None:
                return existing
            latency = self._random.uniform(
                self.config.minimum_latency_seconds,
                self.config.maximum_latency_seconds,
            )
            should_fail = self._random.randrange(5) == 0

        if self.config.fast_mode:
            latency /= 10
        await asyncio.sleep(latency)

        with self._lock:
            # A concurrent request with this key may have completed while we slept.
            if self._connection is not None:
                return self._assign_persistent(paciente_id, clave, should_fail)
            existing = self._get_existing_assignment(clave, paciente_id)
            if existing is not None:
                return existing
            if should_fail:
                raise BedsSimulatorUnavailable("Simulated beds service failure (HTTP 503)")
            assignment = Assignment(
                paciente_id=paciente_id,
                box=self._next_available_box(self._assignments_by_key.values()),
            )
            self._assignments_by_key[clave] = assignment
            return assignment

    def release(self, paciente_id: str) -> Assignment | None:
        """Release a patient's current box so it can be allocated again."""
        with self._lock:
            if self._connection is None:
                matching_key = next(
                    (
                        key
                        for key, assignment in self._assignments_by_key.items()
                        if assignment.paciente_id == paciente_id
                    ),
                    None,
                )
                if matching_key is None:
                    return None
                assignment = self._assignments_by_key.pop(matching_key)
                self._released_assignments[matching_key] = assignment
                return assignment

            connection = self._connection
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT clave, paciente_id, box FROM beds_assignments "
                    "WHERE paciente_id = ?",
                    (paciente_id,),
                ).fetchone()
                if row is None:
                    connection.execute("COMMIT")
                    return None
                connection.execute(
                    "INSERT INTO beds_released_assignments "
                    "(clave, paciente_id, box) VALUES (?, ?, ?)",
                    (row[0], row[1], row[2]),
                )
                connection.execute(
                    "DELETE FROM beds_assignments WHERE paciente_id = ?",
                    (paciente_id,),
                )
                connection.execute("COMMIT")
                self._assignments_by_key.pop(row[0], None)
                self._released_assignments[row[0]] = Assignment(row[1], row[2])
                return Assignment(row[1], row[2])
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def _get_existing_assignment(
        self,
        clave: str,
        paciente_id: str,
    ) -> Assignment | None:
        if self._connection is None:
            existing = self._assignments_by_key.get(clave)
        else:
            row = self._connection.execute(
                "SELECT paciente_id, box FROM beds_assignments WHERE clave = ?",
                (clave,),
            ).fetchone()
            existing = Assignment(*row) if row is not None else None
            if existing is not None:
                self._assignments_by_key[clave] = existing
            else:
                row = self._connection.execute(
                    """
                    SELECT clave, box FROM beds_assignments
                    WHERE paciente_id = ?
                    """,
                    (paciente_id,),
                ).fetchone()
                if row is not None:
                    raise BedsPatientAlreadyAssigned(
                        paciente_id=paciente_id,
                        box=row[1],
                        existing_clave=row[0],
                        requested_clave=clave,
                    )
        if existing is not None and existing.paciente_id != paciente_id:
            raise BedsIdempotencyConflict(
                clave=clave,
                existing_paciente_id=existing.paciente_id,
                requested_paciente_id=paciente_id,
            )
        if existing is None:
            released = self._released_assignments.get(clave)
            if self._connection is not None and released is None:
                row = self._connection.execute(
                    "SELECT paciente_id, box FROM beds_released_assignments "
                    "WHERE clave = ?",
                    (clave,),
                ).fetchone()
                if row is not None:
                    released = Assignment(*row)
                    self._released_assignments[clave] = released
            if released is not None:
                self._check_patient_for_key(clave, paciente_id, released)
                raise BedsAssignmentReleased(
                    f"Assignment key {clave!r} has already been released"
                )
        return existing

    def _assign_persistent(
        self,
        paciente_id: str,
        clave: str,
        should_fail: bool,
    ) -> Assignment:
        connection = self._connection
        assert connection is not None
        connection.execute("BEGIN IMMEDIATE")
        try:
            row = connection.execute(
                "SELECT paciente_id, box FROM beds_assignments WHERE clave = ?",
                (clave,),
            ).fetchone()
            if row is not None:
                existing = Assignment(*row)
                self._check_patient_for_key(clave, paciente_id, existing)
                connection.execute("COMMIT")
                self._assignments_by_key[clave] = existing
                return existing
            row = connection.execute(
                "SELECT paciente_id, box FROM beds_released_assignments "
                "WHERE clave = ?",
                (clave,),
            ).fetchone()
            if row is not None:
                released = Assignment(*row)
                self._check_patient_for_key(clave, paciente_id, released)
                raise BedsAssignmentReleased(
                    f"Assignment key {clave!r} has already been released"
                )
            row = connection.execute(
                "SELECT clave, box FROM beds_assignments WHERE paciente_id = ?",
                (paciente_id,),
            ).fetchone()
            if row is not None:
                raise BedsPatientAlreadyAssigned(
                    paciente_id=paciente_id,
                    box=row[1],
                    existing_clave=row[0],
                    requested_clave=clave,
                )
            if should_fail:
                connection.execute("ROLLBACK")
                raise BedsSimulatorUnavailable(
                    "Simulated beds service failure (HTTP 503)"
                )

            occupied_boxes = {
                row[0]
                for row in connection.execute("SELECT box FROM beds_assignments")
            }
            box_number = 1
            while f"BOX-{box_number}" in occupied_boxes:
                box_number += 1
            assignment = Assignment(paciente_id, f"BOX-{box_number}")
            connection.execute(
                "INSERT INTO beds_assignments (clave, paciente_id, box) VALUES (?, ?, ?)",
                (clave, paciente_id, assignment.box),
            )
            connection.execute("COMMIT")
            self._assignments_by_key[clave] = assignment
            return assignment
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise

    @staticmethod
    def _check_patient_for_key(
        clave: str,
        paciente_id: str,
        existing: Assignment,
    ) -> None:
        if existing.paciente_id != paciente_id:
            raise BedsIdempotencyConflict(
                clave=clave,
                existing_paciente_id=existing.paciente_id,
                requested_paciente_id=paciente_id,
            )

    @staticmethod
    def _next_available_box(assignments: Iterable[Assignment]) -> str:
        occupied = {assignment.box for assignment in assignments}
        box_number = 1
        while f"BOX-{box_number}" in occupied:
            box_number += 1
        return f"BOX-{box_number}"

    def _reload_assignments(self) -> None:
        connection = self._connection
        assert connection is not None
        rows = connection.execute(
            "SELECT clave, paciente_id, box FROM beds_assignments ORDER BY rowid"
        )
        self._assignments_by_key = {
            clave: Assignment(paciente_id, box)
            for clave, paciente_id, box in rows
        }
        released_rows = connection.execute(
            "SELECT clave, paciente_id, box FROM beds_released_assignments"
        )
        self._released_assignments = {
            clave: Assignment(paciente_id, box)
            for clave, paciente_id, box in released_rows
        }

    def assignments(self) -> list[Assignment]:
        """Return a stable snapshot of confirmed assignments."""
        with self._lock:
            if self._connection is not None:
                self._reload_assignments()
            return list(self._assignments_by_key.values())

    def close(self) -> None:
        """Close the optional persistent database connection."""
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
