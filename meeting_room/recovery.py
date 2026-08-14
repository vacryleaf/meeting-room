from __future__ import annotations

from .service import MeetingRoomService


class RecoveryWorker:
    def __init__(self, service: MeetingRoomService) -> None:
        self.service = service

    def recover_once(self) -> dict[str, int]:
        return self.service.recover_once()
