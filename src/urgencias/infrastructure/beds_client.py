"""HTTP gateway to the simulated beds service."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from threading import Lock
from urllib.parse import quote

import httpx

from urgencias.application.ports import (
    BedsAllocation,
    BedsAttempt,
    BedsGateway,
    BedsReleaseUnavailable,
    BedsUnavailable,
)


LOGGER = logging.getLogger(__name__)
MAX_ATTEMPT_TIMEOUT_SECONDS = 3.0
MAX_RETRIES = 2


class BedsAssignmentExhausted(BedsUnavailable):
    """Raised after all bounded HTTP attempts fail; callers may mark pending_box."""

    def __init__(
        self,
        patient_id: str,
        idempotency_key: str,
        last_error: BaseException,
        attempt_metrics: tuple[BedsAttempt, ...],
    ) -> None:
        self.patient_id = patient_id
        self.idempotency_key = idempotency_key
        self.cause = last_error
        self.duration_seconds = sum(
            attempt.duration_seconds for attempt in attempt_metrics
        )
        attempts = len(attempt_metrics)
        super().__init__(
            f"Box assignment for {patient_id!r} failed after {attempts} attempts: "
            f"{last_error}",
            attempts=attempts,
            last_error=str(last_error),
            attempt_metrics=attempt_metrics,
        )


class BedsClientProtocolError(RuntimeError):
    """Raised when the beds service returns a malformed or mismatched response."""


@dataclass
class BedsClientMetrics:
    """Thread-safe per-client attempt and duration measurements."""

    _attempts: list[BedsAttempt] = field(default_factory=list, init=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    def record(self, duration_seconds: float, outcome: str) -> None:
        with self._lock:
            self._attempts.append(BedsAttempt(duration_seconds, outcome))

    @property
    def attempts(self) -> int:
        with self._lock:
            return len(self._attempts)

    @property
    def total_duration_seconds(self) -> float:
        with self._lock:
            return sum(metric.duration_seconds for metric in self._attempts)

    @property
    def observations(self) -> tuple[BedsAttempt, ...]:
        with self._lock:
            return tuple(self._attempts)


class BedsHttpClient:
    """Async HTTP implementation with a three-second timeout and bounded retries."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = MAX_ATTEMPT_TIMEOUT_SECONDS,
        max_retries: int = MAX_RETRIES,
        client: httpx.AsyncClient | None = None,
        metrics: BedsClientMetrics | None = None,
    ) -> None:
        if not 0 < timeout_seconds <= MAX_ATTEMPT_TIMEOUT_SECONDS:
            raise ValueError("timeout_seconds must be greater than 0 and at most 3")
        if not 0 <= max_retries <= MAX_RETRIES:
            raise ValueError("max_retries must be between 0 and 2")

        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_seconds),
        )
        self.metrics = metrics or BedsClientMetrics()

    async def assign_box(
        self,
        patient_id: str,
        idempotency_key: str,
    ) -> BedsAllocation:
        """Return the assignment and this request's attempt metrics."""
        last_error: BaseException | None = None
        attempt_metrics: list[BedsAttempt] = []

        for attempt in range(1, self._max_retries + 2):
            started_at = time.perf_counter()
            outcome = "error"
            assigned_box: str | None = None
            try:
                async with asyncio.timeout(self._timeout_seconds):
                    response = await self._client.post(
                        "/asignar",
                        json={"paciente_id": patient_id, "clave": idempotency_key},
                    )

                if response.status_code >= 500:
                    response.raise_for_status()
                if response.is_error:
                    response.raise_for_status()

                try:
                    body = response.json()
                    response_patient_id = body["paciente_id"]
                    box = body["box"]
                except (ValueError, KeyError, TypeError) as error:
                    raise BedsClientProtocolError(
                        "Beds service response must contain paciente_id and box"
                    ) from error

                if response_patient_id != patient_id or not isinstance(box, str) or not box:
                    raise BedsClientProtocolError(
                        "Beds service returned an invalid patient or box assignment"
                    )

                outcome = "success"
                assigned_box = box
            except httpx.HTTPStatusError as error:
                if error.response.status_code < 500:
                    outcome = f"http_{error.response.status_code}"
                    raise
                last_error = error
                outcome = f"http_{error.response.status_code}"
            except (httpx.TransportError, TimeoutError) as error:
                last_error = error
                outcome = (
                    "timeout"
                    if isinstance(error, (httpx.TimeoutException, TimeoutError))
                    else "transport_error"
                )
            finally:
                duration = time.perf_counter() - started_at
                metric = BedsAttempt(duration, outcome)
                attempt_metrics.append(metric)
                self.metrics.record(duration, outcome)
                LOGGER.info(
                    "beds assignment attempt=%d patient_id=%s duration_seconds=%.6f outcome=%s",
                    attempt,
                    patient_id,
                    duration,
                    outcome,
                )

            if assigned_box is not None:
                return BedsAllocation(assigned_box, tuple(attempt_metrics))

            if attempt <= self._max_retries:
                continue

        assert last_error is not None
        raise BedsAssignmentExhausted(
            patient_id=patient_id,
            idempotency_key=idempotency_key,
            last_error=last_error,
            attempt_metrics=tuple(attempt_metrics),
        ) from last_error

    async def release_box(self, paciente_id: str) -> None:
        """Release a box, retrying the idempotent DELETE on transient failures."""
        last_error: BaseException | None = None
        path = f"/asignar/{quote(paciente_id, safe='')}"
        for attempt in range(1, self._max_retries + 2):
            try:
                async with asyncio.timeout(self._timeout_seconds):
                    response = await self._client.delete(path)
                response.raise_for_status()
                return
            except httpx.HTTPStatusError as error:
                if error.response.status_code < 500:
                    raise BedsClientProtocolError(
                        f"Beds service rejected box release with HTTP "
                        f"{error.response.status_code}"
                    ) from error
                last_error = error
            except (httpx.TransportError, TimeoutError) as error:
                last_error = error

            LOGGER.warning(
                "beds release attempt=%d patient_id=%s failed: %s",
                attempt,
                paciente_id,
                last_error,
            )

        assert last_error is not None
        raise BedsReleaseUnavailable(
            f"Box release for {paciente_id!r} failed after "
            f"{self._max_retries + 1} attempts: {last_error}",
            attempts=self._max_retries + 1,
        ) from last_error

    async def aclose(self) -> None:
        """Close the underlying HTTP client when this instance owns it."""
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> BedsHttpClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()
