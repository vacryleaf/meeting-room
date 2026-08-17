from __future__ import annotations

from typing import Any

from .service import MeetingRoomService, ServiceResponse


class ControlAPI:
    def __init__(self, service: MeetingRoomService) -> None:
        self.service = service

    def create_room(self, metadata: dict[str, Any], request_id: str) -> ServiceResponse:
        return self.service.create_room(metadata, request_id)

    def get_room(self, room_id: str, request_id: str) -> ServiceResponse:
        return self.service.get_room(room_id, request_id)

    def list_rooms(self, request_id: str) -> ServiceResponse:
        return self.service.list_rooms(request_id)

    def list_roles(self, request_id: str, authorization: str | None) -> ServiceResponse:
        # 角色只读列表对 looker 免 Token 可见；注册等写操作仍需 dispatcher Bearer。
        return self.service.list_roles(request_id)

    def get_role(self, role_id: str, request_id: str, authorization: str | None) -> ServiceResponse:
        return self.service.get_role(role_id, request_id)

    def register_role(self, body: Any, request_id: str, authorization: str | None) -> ServiceResponse:
        self.service._authenticate_dispatcher(authorization)
        return self.service.register_role_from_spec(body, request_id)

    def list_launch_configs(self, request_id: str, authorization: str | None) -> ServiceResponse:
        self.service._authenticate_dispatcher(authorization)
        return self.service.list_launch_configs(request_id)

    def get_launch_config(self, launch_config_id: str, request_id: str, authorization: str | None) -> ServiceResponse:
        self.service._authenticate_dispatcher(authorization)
        return self.service.get_launch_config(launch_config_id, request_id)

    def create_launch_config(self, body: Any, request_id: str, authorization: str | None) -> ServiceResponse:
        self.service._authenticate_dispatcher(authorization)
        return self.service.create_launch_config(body, request_id)

    def update_launch_config(self, launch_config_id: str, body: Any, request_id: str, authorization: str | None) -> ServiceResponse:
        self.service._authenticate_dispatcher(authorization)
        return self.service.update_launch_config(launch_config_id, body, request_id)

    def delete_launch_config(self, launch_config_id: str, request_id: str, authorization: str | None) -> ServiceResponse:
        self.service._authenticate_dispatcher(authorization)
        return self.service.delete_launch_config(launch_config_id, request_id)

    def set_default_launch_config(self, launch_config_id: str, request_id: str, authorization: str | None) -> ServiceResponse:
        self.service._authenticate_dispatcher(authorization)
        return self.service.set_default_launch_config(launch_config_id, request_id)

    def lookup_session(self, request_id: str, authorization: str | None, engine: str, chat_id: str) -> ServiceResponse:
        self.service._authenticate_dispatcher(authorization)
        return self.service.lookup_session(request_id, engine=engine, chat_id=chat_id)


    def list_room_members(self, room_id: str, request_id: str) -> ServiceResponse:
        return self.service.list_room_members(room_id, request_id)

    def invite_room_members(self, room_id: str, body: Any, request_id: str, idempotency_key: str) -> ServiceResponse:
        return self.service.invite_room_members(room_id, body, request_id, idempotency_key=idempotency_key)

    def create_task(self, room_id: str, body: Any, request_id: str, idempotency_key: str) -> ServiceResponse:
        return self.service.create_task(room_id, body, request_id, idempotency_key=idempotency_key)

    def get_task(self, task_id: str, request_id: str) -> ServiceResponse:
        return self.service.get_task(task_id, request_id)

    def cancel_task(self, task_id: str, request_id: str, idempotency_key: str) -> ServiceResponse:
        return self.service.cancel_task(task_id, request_id, idempotency_key=idempotency_key)

    def get_events(self, room_id: str, request_id: str, after: int = 0, limit: int = 100) -> ServiceResponse:
        return self.service._response(200, {"events": [item.to_dict() for item in self.service.repo.list_events(room_id, after=after, limit=limit)]}, request_id)

    def close_room(self, room_id: str, request_id: str, idempotency_key: str) -> ServiceResponse:
        return self.service.close_room(room_id, request_id, idempotency_key=idempotency_key)

    def archive_room(self, room_id: str, request_id: str, idempotency_key: str) -> ServiceResponse:
        return self.service.archive_room(room_id, request_id, idempotency_key=idempotency_key)
