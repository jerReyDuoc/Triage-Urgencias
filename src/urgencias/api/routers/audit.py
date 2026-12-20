from fastapi import APIRouter, Depends

from urgencias.api.dependencies import get_service
from urgencias.api.schemas import RejectedEventResponse, StateChangeResponse
from urgencias.application.use_cases.urgency_service import UrgencyService


router = APIRouter(tags=["audit"])


@router.get("/audit/state-changes", response_model=list[StateChangeResponse])
def get_state_changes(
    paciente_id: str | None = None,
    service: UrgencyService = Depends(get_service),
) -> list[StateChangeResponse]:
    return [
        StateChangeResponse.from_change(change)
        for change in service.state_changes(paciente_id)
    ]


@router.get("/events/rejections", response_model=list[RejectedEventResponse])
def get_rejections(
    service: UrgencyService = Depends(get_service),
) -> list[RejectedEventResponse]:
    return [
        RejectedEventResponse.from_record(record)
        for record in service.rejected_events()
    ]
