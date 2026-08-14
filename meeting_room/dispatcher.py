from __future__ import annotations

from .service import MeetingRoomService


class Dispatcher:
    def __init__(self, service: MeetingRoomService) -> None:
        self.service = service

    def dispatch_once(self) -> int:
        return self.service.dispatch_once()
