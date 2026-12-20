from fastapi import Request

from urgencias.application.use_cases.urgency_service import UrgencyService


def get_service(request: Request) -> UrgencyService:
    return request.app.state.urgency_service
