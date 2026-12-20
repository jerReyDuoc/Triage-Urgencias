from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException

from urgencias.api.dependencies import get_service
from urgencias.api.schemas import QueueEntryResponse
from urgencias.application.use_cases.urgency_service import UrgencyService


router = APIRouter(tags=["queue"])


@router.get("/queue", response_model=list[QueueEntryResponse])
def get_queue(
    at: datetime | None = None,
    service: UrgencyService = Depends(get_service),
) -> list[QueueEntryResponse]:
    if at is not None and at.tzinfo is not None and at.utcoffset() is not None:
        raise HTTPException(status_code=422, detail="at must be a local timestamp")
    return [QueueEntryResponse.from_entry(entry) for entry in service.get_queue(at)]
