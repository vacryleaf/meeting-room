from __future__ import annotations

from typing import Any

from .service import MeetingRoomService, ServiceResponse


class RoleAPI:
    def __init__(self, service: MeetingRoomService) -> None:
        self.service = service


    def join_room(self, room_id: str, body: Any, role_id: str, role_token: str, request_id: str, idempotency_key: str) -> ServiceResponse:
        return self.service.join_room(room_id, body, request_id, role_id=role_id, role_token=role_token, idempotency_key=idempotency_key)

    def heartbeat_room_membership(self, room_id: str, body: Any, role_id: str, role_token: str, request_id: str) -> ServiceResponse:
        return self.service.heartbeat_room_membership(room_id, body, request_id, role_id=role_id, role_token=role_token)

    def heartbeat_role(self, role_id: str, body: Any, request_id: str, role_token: str) -> ServiceResponse:
        return self.service.heartbeat_role(role_id, body, request_id, role_token=role_token)

    def get_inbox(self, role_id: str, request_id: str, role_token: str) -> ServiceResponse:
        return self.service.get_inbox(role_id, request_id, role_token=role_token)

    def ack_inbox(self, role_id: str, outbox_id: int, request_id: str, role_token: str) -> ServiceResponse:
        return self.service.ack_inbox(role_id, outbox_id, request_id, role_token=role_token)

    def accept_task(self, task_id: str, body: Any, role_id: str, role_token: str, request_id: str, idempotency_key: str) -> ServiceResponse:
        return self.service.accept_task(task_id, request_id, role_id=role_id, role_token=role_token, idempotency_key=idempotency_key, body=body)

    def heartbeat_task(self, task_id: str, body: Any, role_id: str, role_token: str, request_id: str, idempotency_key: str | None = None) -> ServiceResponse:
        return self.service.heartbeat_task(task_id, body, request_id, role_id=role_id, role_token=role_token, idempotency_key=idempotency_key)

    def submit_result(self, task_id: str, body: Any, role_id: str, role_token: str, request_id: str, idempotency_key: str) -> ServiceResponse:
        return self.service.submit_result(task_id, body, request_id, role_id=role_id, role_token=role_token, idempotency_key=idempotency_key)

    def create_children(self, parent_id: str, body: Any, role_id: str, role_token: str, request_id: str, idempotency_key: str) -> ServiceResponse:
        self.service._authenticate_role(role_id, role_token)
        parent_task = self.service._get_task_or_raise(parent_id)
        if parent_task.assigned_role_id != role_id:
            from .service import ForbiddenError
            raise ForbiddenError("parent task is not assigned to this role")
        return self.service.create_child_tasks(parent_id, body, request_id, idempotency_key=idempotency_key)
