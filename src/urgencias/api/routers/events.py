from fastapi import APIRouter, Depends, HTTPException

from urgencias.api.dependencies import get_service
from urgencias.api.schemas import (
    BatchResultResponse,
    EventRequest,
    EventResultResponse,
    EventsBatchRequest,
    RecoveryImportRequest,
)
from urgencias.application.ports import BedsReleaseUnavailable
from urgencias.application.use_cases.urgency_service import UrgencyService
from urgencias.domain.entities import EventType


router = APIRouter(tags=["events"])


async def _release_completed_boxes(
    service: UrgencyService,
    paciente_ids: list[str],
) -> None:
    try:
        await service.release_boxes_for_terminal_patients(paciente_ids)
    except BedsReleaseUnavailable as error:
        raise HTTPException(
            status_code=503,
            detail={
                "message": str(error),
                "attempts": error.attempts,
            },
        ) from error


@router.post("/events", response_model=EventResultResponse)
async def process_event(
    payload: EventRequest,
    service: UrgencyService = Depends(get_service),
) -> EventResultResponse:
    result = service.process_event(payload.to_domain())
    if result.status == "conflict":
        raise HTTPException(status_code=409, detail=result.reason)
    if result.status in {"accepted", "duplicate"} and payload.tipo in {
        EventType.ALTA,
        EventType.HOSPITALIZACION,
    }:
        await _release_completed_boxes(service, [payload.paciente_id])
    return EventResultResponse.from_result(result)


@router.post("/events/batch", response_model=BatchResultResponse)
async def process_batch(
    payload: EventsBatchRequest,
    service: UrgencyService = Depends(get_service),
) -> BatchResultResponse:
    result = service.process_batch(event.to_domain() for event in payload.events)
    rejected_ids = {item.event_id for item in result.rejected}
    terminal_patients = [
        event.paciente_id
        for event in payload.events
        if event.event_id not in rejected_ids
        and event.tipo in {EventType.ALTA, EventType.HOSPITALIZACION}
    ]
    await _release_completed_boxes(service, terminal_patients)
    return BatchResultResponse.from_result(result)


@router.post("/reconciliation/import", response_model=BatchResultResponse)
async def import_recovery(
    payload: RecoveryImportRequest,
    service: UrgencyService = Depends(get_service),
) -> BatchResultResponse:
    result = service.import_recovery(
        (event.to_domain() for event in payload.events),
        outage_id=payload.outage_id,
    )
    rejected_ids = {item.event_id for item in result.rejected}
    terminal_patients = [
        event.paciente_id
        for event in payload.events
        if event.event_id not in rejected_ids
        and event.tipo in {EventType.ALTA, EventType.HOSPITALIZACION}
    ]
    await _release_completed_boxes(service, terminal_patients)
    return BatchResultResponse.from_result(result)
