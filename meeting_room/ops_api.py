from __future__ import annotations

from .service import MeetingRoomService, ServiceResponse


class OpsAPI:
    def __init__(self, service: MeetingRoomService) -> None:
        self.service = service

    def healthz(self, request_id: str) -> ServiceResponse:
        return self.service._response(200, self.service.health(), request_id)

    def readyz(self, request_id: str) -> ServiceResponse:
        body = self.service.ready()
        return self.service._response(200 if body["status"] == "ready" else 503, body, request_id)

    def drain(self, request_id: str, authorization: str | None) -> ServiceResponse:
        self.service._authenticate_dispatcher(authorization)
        return self.service.drain(request_id)

    def shutdown(self, request_id: str, authorization: str | None) -> ServiceResponse:
        self.service._authenticate_dispatcher(authorization)
        return self.service.shutdown(request_id)
