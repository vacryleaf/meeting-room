from __future__ import annotations

from .service import MeetingRoomService


class OutboxWorker:
    def __init__(self, service: MeetingRoomService) -> None:
        self.service = service

    def recover_once(self) -> int:
        return self.service.repo.recover_outbox(self.service.clock(), self.service.config.outbox_claim_timeout_seconds)
