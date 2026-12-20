from fastapi import APIRouter, Depends

from urgencias.api.dependencies import get_service
from urgencias.api.schemas import AlertResponse
from urgencias.application.use_cases.urgency_service import UrgencyService


router = APIRouter(tags=["alerts"])


@router.get("/alerts", response_model=list[AlertResponse])
def get_alerts(
    service: UrgencyService = Depends(get_service),
) -> list[AlertResponse]:
    return [AlertResponse.from_alert(alert) for alert in service.event_store.list_alerts()]
