from fastapi import APIRouter, Depends, HTTPException

from urgencias.api.dependencies import get_service
from urgencias.api.schemas import BoxAssignmentResponse
from urgencias.application.ports import BedsUnavailable
from urgencias.application.use_cases.urgency_service import (
    PatientNotWaitingError,
    UrgencyService,
)


router = APIRouter(tags=["box assignments"])


@router.post(
    "/patients/{paciente_id}/box-assignment",
    response_model=BoxAssignmentResponse,
)
async def request_box(
    paciente_id: str,
    service: UrgencyService = Depends(get_service),
) -> BoxAssignmentResponse:
    try:
        assignment = await service.request_box(paciente_id)
    except PatientNotWaitingError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except BedsUnavailable as error:
        assignment = service.assignment_store.get_assignment(paciente_id)
        raise HTTPException(
            status_code=503,
            detail={
                "message": str(error),
                "attempts": error.attempts,
                "assignment": (
                    BoxAssignmentResponse.from_assignment(assignment).model_dump()
                    if assignment
                    else None
                ),
            },
        ) from error
    return BoxAssignmentResponse.from_assignment(assignment)


@router.post(
    "/assignments/pending/retry",
    response_model=list[BoxAssignmentResponse],
)
async def retry_pending(
    service: UrgencyService = Depends(get_service),
) -> list[BoxAssignmentResponse]:
    assignments = await service.retry_pending_assignments()
    return [BoxAssignmentResponse.from_assignment(item) for item in assignments]
