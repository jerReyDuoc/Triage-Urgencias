from fastapi import APIRouter, Depends

from urgencias.api.dependencies import get_service
from urgencias.application.use_cases.urgency_service import UrgencyService


router = APIRouter(tags=["metrics"])


@router.get("/metrics")
def get_metrics(
    service: UrgencyService = Depends(get_service),
) -> dict[str, int | float]:
    return service.metrics()
