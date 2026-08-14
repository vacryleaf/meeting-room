from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import Config, hash_token
from .db import Database
from .local_dispatch import (
    LocalDispatchError,
    LocalRoleDispatcher,
    build_role_provision_message,
    project_root_for_role,
    read_role_dir_text,
)
from .local_runner import LocalRoleRunner
from .models import Lease, Role, Room, RoomMember, Task, extract_conversation_id, extract_meeting_notes
from .repository import ConflictError, NotFoundError, Repository, dumps, request_hash
from .schemas import LaunchConfigSpec, ResultSpec, RoleRegistrationSpec, TaskSpec, ValidationError, ensure_object, json_object
from .session_dispatch import SessionDispatchError, SessionDispatcher
from .state_machine import (
    ACTIVE_LEASE_STATES,
    LEASE_OFFERED,
    ROOM_CLOSED,
    ROOM_DRAINING,
    ROOM_OPEN,
    ROLE_DRAINING,
    ROLE_IDLE,
    ROLE_OFFLINE,
    ROLE_STALE,
    TASK_ASSIGNED,
    TASK_CANCELLED,
    TASK_FAILED,
    TASK_NEW,
    TASK_READY,
    TASK_RUNNING,
    TASK_SUCCEEDED,
    TASK_WAITING_CHILDREN,
)


class ServiceError(RuntimeError):
    status_code = 400
    code = "service_error"

    def __init__(self, message: str, *, code: str | None = None, status_code: int | None = None, details: Any = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        self.details = details


class UnauthorizedError(ServiceError):
    status_code = 401
    code = "unauthorized"


class ForbiddenError(ServiceError):
    status_code = 403
    code = "forbidden"


class NotFoundServiceError(ServiceError):
    status_code = 404
    code = "not_found"


class ConflictServiceError(ServiceError):
    status_code = 409
    code = "conflict"


class ValidationServiceError(ServiceError):
    status_code = 422
    code = "validation_error"


class IdempotencyConflictError(ServiceError):
    status_code = 409
    code = "idempotency_conflict"


class UnavailableError(ServiceError):
    status_code = 503
    code = "not_ready"


@dataclass(frozen=True)
class ServiceResponse:
    status: int
    body: dict[str, Any]


class MeetingRoomService:
    def __init__(self, config: Config | None = None, *, database: Database | None = None, clock: Callable[[], float] | None = None) -> None:
        self.config = config or Config()
        self.db = database or Database(self.config.db_path)
        self.repo = Repository(self.db)
        self.session_dispatcher = SessionDispatcher(self.config)
        self.local_dispatcher = LocalRoleDispatcher(self.config)
        self.clock = clock or time.time
        self._state_lock = threading.RLock()
        self._stop = threading.Event()
        self._drained = threading.Event()
        self._draining = False
        self._shutdown_requested = False
        self._threads: list[threading.Thread] = []
        self._registered_roles: set[str] = set()
        self._register_configured_roles()

    @property
    def is_draining(self) -> bool:
        return self._draining

    @property
    def is_shutdown_requested(self) -> bool:
        return self._shutdown_requested

    def start_background(self) -> None:
        with self._state_lock:
            if self._threads:
                return
            self._stop.clear()
            self._threads = [
                threading.Thread(target=self._dispatch_loop, name="meeting-room-dispatch", daemon=True),
                threading.Thread(target=self._recovery_loop, name="meeting-room-recovery", daemon=True),
            ]
            for thread in self._threads:
                thread.start()

    def stop_background(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=max(0.0, timeout))
        self._threads.clear()

    def close(self) -> None:
        self.stop_background()
        self.db.close()

    def register_role(self, role_id: str, token: str, capabilities: Iterable[str], concurrency_limit: int, *, role_name: str | None = None, role_dir: str | None = None, launch_config_id: str | None = None) -> dict[str, Any]:
        if not token:
            raise ValidationServiceError("role token must not be empty")
        if concurrency_limit < 1:
            raise ValidationServiceError("concurrency_limit must be at least 1")
        if launch_config_id is not None:
            try:
                self.repo.get_launch_config(launch_config_id)
            except NotFoundError as exc:
                raise ValidationServiceError(f"launch_config not found: {launch_config_id}") from exc
        role = self.repo.upsert_role(role_id, hash_token(token), capabilities, concurrency_limit, self.clock(), role_name=role_name, role_dir=role_dir, launch_config_id=launch_config_id)
        self._registered_roles.add(role_id)
        return role.to_dict(self.repo.active_lease_count(role_id))

    def register_role_from_spec(self, body: Any, request_id: str) -> ServiceResponse:
        try:
            spec = RoleRegistrationSpec.from_payload(body)
        except ValidationError as exc:
            raise ValidationServiceError(str(exc)) from exc
        role = self.register_role(
            spec.role_id,
            spec.token,
            spec.capabilities,
            spec.concurrency_limit,
            role_name=spec.role_name,
            role_dir=spec.role_dir,
            launch_config_id=spec.launch_config_id,
        )
        return self._response(201, {"role": role}, request_id)

    def _register_configured_roles(self) -> None:
        for role_id, definition in self.config.role_definitions.items():
            token = definition.get("token")
            capabilities = definition.get("capabilities", [])
            concurrency_limit = definition.get("concurrency_limit", 1)
            if not isinstance(token, str) or not token:
                raise ValueError(f"configured role {role_id} must define a non-empty token")
            if not isinstance(capabilities, list) or not all(isinstance(item, str) and item.strip() for item in capabilities):
                raise ValueError(f"configured role {role_id} must define capabilities as a string array")
            if isinstance(concurrency_limit, bool) or not isinstance(concurrency_limit, int) or concurrency_limit < 1:
                raise ValueError(f"configured role {role_id} concurrency_limit must be positive")
            role_name = definition.get("role_name")
            role_dir = definition.get("role_dir")
            launch_config_id = definition.get("launch_config_id")
            if role_name is not None and not isinstance(role_name, str):
                raise ValueError(f"configured role {role_id} role_name must be a string")
            if role_dir is not None and not isinstance(role_dir, str):
                raise ValueError(f"configured role {role_id} role_dir must be a string")
            if launch_config_id is not None and not isinstance(launch_config_id, str):
                raise ValueError(f"configured role {role_id} launch_config_id must be a string")
            self.register_role(role_id, token, capabilities, concurrency_limit, role_name=role_name, role_dir=role_dir, launch_config_id=launch_config_id)

    def create_room(self, metadata: dict[str, Any], request_id: str) -> ServiceResponse:
        self._ensure_available_for_root()
        initiated_chat_id = metadata.get("initiated_chat_id")
        if initiated_chat_id is not None and (not isinstance(initiated_chat_id, str) or not initiated_chat_id.strip()):
            raise ValidationServiceError("initiated_chat_id must be a non-empty string")
        room_metadata = {key: value for key, value in metadata.items() if key != "initiated_chat_id"}
        try:
            room = self.repo.create_room(room_metadata, request_id, self.clock(), initiated_chat_id=initiated_chat_id)
        except (ConflictError, ValueError) as exc:
            raise ConflictServiceError(str(exc)) from exc
        return self._response(201, {"room": room.to_dict()}, request_id)

    def get_room(self, room_id: str, request_id: str) -> ServiceResponse:
        try:
            room = self.repo.get_room(room_id)
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        tasks = self.repo.list_tasks(room_id)
        task_dicts = [task.to_dict() for task in tasks]
        latest_first = sorted(tasks, key=lambda task: task.updated_at, reverse=True)
        meeting_notes = extract_meeting_notes(
            *(task.result for task in latest_first),
            *(task.payload for task in latest_first),
            room.metadata,
        )
        return self._response(
            200,
            {
                "room": room.to_dict(),
                "members": [member.to_dict() for member in self.repo.list_room_members(room_id)],
                "tasks": task_dicts,
                "meeting_notes": meeting_notes,
                "task_leaderboard": self._task_leaderboard(task_dicts),
                "role_leaderboard": self._role_leaderboard(task_dicts),
            },
            request_id,
        )

    def list_rooms(self, request_id: str) -> ServiceResponse:
        rooms = self.repo.list_rooms()
        result = []
        for room in rooms:
            tasks = self.repo.list_tasks(room.room_id)
            result.append({
                **room.to_dict(),
                "task_counts": self._task_counts(tasks),
                "member_counts": self._member_counts(self.repo.list_room_members(room.room_id)),
            })
        return self._response(200, {"rooms": result}, request_id)

    def list_roles(self, request_id: str) -> ServiceResponse:
        roles = self.repo.list_roles()
        return self._response(
            200,
            {"roles": [role.to_dict(self.repo.active_lease_count(role.role_id)) for role in roles]},
            request_id,
        )

    def get_role(self, role_id: str, request_id: str) -> ServiceResponse:
        try:
            role = self.repo.get_role(role_id)
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        launch_config = None
        if role.launch_config_id is not None:
            try:
                launch_config = self.repo.get_launch_config(role.launch_config_id).to_dict()
            except NotFoundError:
                launch_config = None
        return self._response(
            200,
            {
                "role": role.to_dict(self.repo.active_lease_count(role.role_id)),
                "launch_config": launch_config,
                "active_leases": [lease.to_dict() for lease in self.repo.list_active_leases_for_role(role_id)],
                "memberships": [member.to_dict() for member in self.repo.list_role_members(role_id)],
            },
            request_id,
        )

    def create_launch_config(self, body: Any, request_id: str) -> ServiceResponse:
        try:
            spec = LaunchConfigSpec.from_payload(body)
        except ValidationError as exc:
            raise ValidationServiceError(str(exc)) from exc
        if not spec.name or not spec.launch_method:
            raise ValidationServiceError("name and launch_method are required")
        config = self.repo.create_launch_config(
            name=spec.name,
            launch_method=spec.launch_method,
            model=spec.model,
            base_url=spec.base_url,
            api_key=spec.api_key,
            thinking_effort=spec.thinking_effort,
            extra_args=spec.extra_args,
            is_default=spec.is_default,
            enabled=spec.enabled,
            description=spec.description,
            timestamp=self.clock(),
        )
        return self._response(201, {"launch_config": config.to_dict()}, request_id)

    def list_launch_configs(self, request_id: str) -> ServiceResponse:
        configs = self.repo.list_launch_configs()
        return self._response(200, {"launch_configs": [config.to_dict() for config in configs]}, request_id)

    def get_launch_config(self, launch_config_id: str, request_id: str) -> ServiceResponse:
        try:
            config = self.repo.get_launch_config(launch_config_id)
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        return self._response(200, {"launch_config": config.to_dict()}, request_id)

    def update_launch_config(self, launch_config_id: str, body: Any, request_id: str) -> ServiceResponse:
        try:
            spec = LaunchConfigSpec.from_payload(body, partial=True)
        except ValidationError as exc:
            raise ValidationServiceError(str(exc)) from exc
        try:
            config = self.repo.update_launch_config(
                launch_config_id,
                name=spec.name,
                launch_method=spec.launch_method or None,
                model=spec.model,
                base_url=spec.base_url,
                api_key=spec.api_key,
                thinking_effort=spec.thinking_effort,
                extra_args=spec.extra_args if spec.extra_args else None,
                enabled=spec.enabled,
                description=spec.description,
                is_default=spec.is_default,
                timestamp=self.clock(),
            )
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        return self._response(200, {"launch_config": config.to_dict()}, request_id)

    def delete_launch_config(self, launch_config_id: str, request_id: str) -> ServiceResponse:
        try:
            self.repo.delete_launch_config(launch_config_id)
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        return self._response(200, {"launch_config_id": launch_config_id, "deleted": True}, request_id)

    def set_default_launch_config(self, launch_config_id: str, request_id: str) -> ServiceResponse:
        try:
            config = self.repo.set_default_launch_config(launch_config_id, self.clock())
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        return self._response(200, {"launch_config": config.to_dict()}, request_id)

    def lookup_session(self, request_id: str, *, engine: str, chat_id: str) -> ServiceResponse:
        from .session_records import SessionRecordError, lookup_session
        if engine not in {"claude", "codex"}:
            raise ValidationServiceError("engine must be claude or codex")
        if not chat_id:
            raise ValidationServiceError("chat_id must be a non-empty string")
        try:
            records = lookup_session(chat_id, engine=engine)
        except SessionRecordError as exc:
            return self._response(200, {"engine": engine, "chat_id": chat_id, "found": False, "error": str(exc), "messages": [], "session": None}, request_id)
        return self._response(200, {"engine": engine, "chat_id": chat_id, "found": bool(records), "messages": records, "session": None}, request_id)

    @staticmethod
    def _task_leaderboard(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按优先级、状态和最近更新时间生成可解释的任务榜，不引入新的持久化字段。"""
        state_order = {
            "RUNNING": 0,
            "ASSIGNED": 1,
            "READY": 2,
            "WAITING_CHILDREN": 3,
            "SUCCEEDED": 4,
            "FAILED": 5,
            "CANCELLED": 6,
        }
        ranked = sorted(
            tasks,
            key=lambda task: (
                -int(task.get("priority", 0)),
                state_order.get(str(task.get("state")), 99),
                -float(task.get("updated_at", 0)),
                str(task.get("task_id", "")),
            ),
        )
        return [
            {
                "rank": index,
                "task_id": task.get("task_id"),
                "state": task.get("state"),
                "priority": task.get("priority", 0),
                "assigned_role_id": task.get("assigned_role_id"),
                "conversation_id": task.get("conversation_id"),
                "attempt": task.get("attempt", 0),
                "max_attempts": task.get("max_attempts"),
                "parent_id": task.get("parent_id"),
                "updated_at": task.get("updated_at"),
            }
            for index, task in enumerate(ranked, start=1)
        ]

    @staticmethod
    def _role_leaderboard(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """按成功数和完成数汇总角色任务表现，供管理页扩展使用。"""
        by_role: dict[str, dict[str, Any]] = {}
        for task in tasks:
            role_id = task.get("assigned_role_id")
            if not role_id:
                continue
            item = by_role.setdefault(
                role_id,
                {
                    "role_id": role_id,
                    "total_tasks": 0,
                    "completed_tasks": 0,
                    "succeeded_tasks": 0,
                    "failed_tasks": 0,
                    "cancelled_tasks": 0,
                    "running_tasks": 0,
                },
            )
            item["total_tasks"] += 1
            state = task.get("state")
            if state in {"SUCCEEDED", "FAILED", "CANCELLED"}:
                item["completed_tasks"] += 1
            if state == "SUCCEEDED":
                item["succeeded_tasks"] += 1
            elif state == "FAILED":
                item["failed_tasks"] += 1
            elif state == "CANCELLED":
                item["cancelled_tasks"] += 1
            elif state in {"ASSIGNED", "RUNNING", "WAITING_CHILDREN"}:
                item["running_tasks"] += 1
        result = list(by_role.values())
        for item in result:
            completed = item["completed_tasks"]
            item["success_rate"] = round(item["succeeded_tasks"] / completed * 100, 1) if completed else None
        result.sort(key=lambda item: (-item["succeeded_tasks"], -item["completed_tasks"], item["role_id"]))
        for index, item in enumerate(result, start=1):
            item["rank"] = index
        return result

    @staticmethod
    def _member_counts(members: Iterable[RoomMember]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for member in members:
            counts[member.status] = counts.get(member.status, 0) + 1
        return counts

    @staticmethod
    def _task_counts(tasks: Iterable[Any]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for task in tasks:
            counts[task.state] = counts.get(task.state, 0) + 1
        return counts

    def list_room_members(self, room_id: str, request_id: str) -> ServiceResponse:
        try:
            self.repo.get_room(room_id)
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        return self._response(200, {"members": [member.to_dict() for member in self.repo.list_room_members(room_id)]}, request_id)

    def invite_room_members(self, room_id: str, body: Any, request_id: str, *, idempotency_key: str) -> ServiceResponse:
        data = ensure_object(body)
        raw_roles = data.get("role_ids", data.get("roleIds", []))
        if not isinstance(raw_roles, list) or not raw_roles:
            raise ValidationServiceError("role_ids must be a non-empty JSON array")
        role_ids = sorted({item.strip() for item in raw_roles if isinstance(item, str) and item.strip()})
        if len(role_ids) != len(raw_roles):
            raise ValidationServiceError("role_ids must contain non-empty strings")
        return self._idempotent(
            route=f"POST:/v1/rooms/{room_id}/members/invite",
            key=idempotency_key,
            body=body,
            request_id=request_id,
            operation=lambda: self._invite_room_members_response(room_id, role_ids, data.get("context", {}), request_id),
        )

    def join_room(self, room_id: str, body: Any, request_id: str, *, role_id: str, role_token: str, idempotency_key: str) -> ServiceResponse:
        self._authenticate_role(role_id, role_token)
        data = ensure_object(body)
        invitation_id = data.get("invitation_id", data.get("invitationId"))
        if not isinstance(invitation_id, str) or not invitation_id.strip():
            raise ValidationServiceError("invitation_id must be a non-empty string")
        session_key = data.get("session_key", data.get("sessionKey"))
        session_id = data.get("session_id", data.get("sessionId"))
        conversation_id = data.get("conversation_id", data.get("conversationId"))
        for name, value in (("session_key", session_key), ("session_id", session_id), ("conversation_id", conversation_id)):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValidationServiceError(f"{name} must be a non-empty string")
        body_data = {"room_id": room_id, "role_id": role_id, **data}
        return self._idempotent(
            route=f"POST:/v1/adapter/rooms/{room_id}/join",
            key=idempotency_key,
            body=body_data,
            request_id=request_id,
            operation=lambda: self._join_room_response(room_id, role_id, invitation_id.strip(), session_key, session_id, conversation_id, request_id),
        )

    def heartbeat_room_membership(self, room_id: str, body: Any, request_id: str, *, role_id: str, role_token: str) -> ServiceResponse:
        self._authenticate_role(role_id, role_token)
        data = ensure_object(body)
        try:
            member = self.repo.heartbeat_room_member(
                room_id,
                role_id,
                request_id,
                self.clock(),
                session_key=data.get("session_key", data.get("sessionKey")),
                session_id=data.get("session_id", data.get("sessionId")),
                conversation_id=data.get("conversation_id", data.get("conversationId")),
            )
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        except ConflictError as exc:
            raise ConflictServiceError(str(exc)) from exc
        return self._response(200, {"member": member.to_dict()}, request_id)

    def create_task(self, room_id: str, body: Any, request_id: str, *, idempotency_key: str | None = None) -> ServiceResponse:
        spec = self._task_spec(body)
        self._ensure_available_for_root()
        self._ensure_session_dispatch_ready()
        initiated_role_id, initiated_chat_id = self._initiator_from_body(body)
        if idempotency_key is not None:
            return self._idempotent(
                route=f"POST:/v1/rooms/{room_id}/tasks",
                key=idempotency_key,
                body=body,
                request_id=request_id,
                operation=lambda: self._create_task_response(room_id, None, spec, request_id, initiated_role_id=initiated_role_id, initiated_chat_id=initiated_chat_id),
            )
        return self._create_task_response(room_id, None, spec, request_id, initiated_role_id=initiated_role_id, initiated_chat_id=initiated_chat_id)

    @staticmethod
    def _initiator_from_body(body: Any) -> tuple[str | None, str | None]:
        data = body if isinstance(body, dict) else {}
        initiated_role_id = data.get("initiated_role_id", data.get("initiatedRoleId"))
        initiated_chat_id = data.get("initiated_chat_id", data.get("initiatedChatId"))
        for name, value in (("initiated_role_id", initiated_role_id), ("initiated_chat_id", initiated_chat_id)):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValidationServiceError(f"{name} must be a non-empty string")
        return (initiated_role_id.strip() if isinstance(initiated_role_id, str) else None,
                initiated_chat_id.strip() if isinstance(initiated_chat_id, str) else None)

    def create_child_tasks(self, parent_id: str, body: Any, request_id: str, *, idempotency_key: str) -> ServiceResponse:
        data = ensure_object(body)
        raw_children = data.get("children")
        if not isinstance(raw_children, list) or not raw_children:
            raise ValidationServiceError("children must be a non-empty JSON array")
        if len(raw_children) > self.config.max_children_per_task:
            raise ValidationServiceError("children fan-out limit exceeded")
        parent = self._get_task_or_raise(parent_id)
        self._ensure_available_for_child(parent)
        self._ensure_session_dispatch_ready()
        if parent.depth >= self.config.max_child_depth:
            raise ValidationServiceError("child depth limit exceeded")
        specs = [self._task_spec(child) for child in raw_children]
        return self._idempotent(
            route=f"POST:/v1/adapter/tasks/{parent_id}/children",
            key=idempotency_key,
            body=body,
            request_id=request_id,
            operation=lambda: self._create_children_response(parent, specs, request_id),
        )

    def get_task(self, task_id: str, request_id: str) -> ServiceResponse:
        task = self._get_task_or_raise(task_id)
        children = self.repo.list_tasks(task.room_id, parent_id=task.task_id)
        lease = self.repo.get_active_lease_for_task(task_id)
        body = {"task": task.to_dict(), "children": [child.to_dict() for child in children], "lease": lease.to_dict() if lease else None}
        return self._response(200, body, request_id)

    def cancel_task(self, task_id: str, request_id: str, *, idempotency_key: str | None = None) -> ServiceResponse:
        task = self._get_task_or_raise(task_id)
        operation = lambda: self._cancel_task_response(task_id, request_id)
        if idempotency_key is not None:
            return self._idempotent(route=f"POST:/v1/tasks/{task_id}/cancel", key=idempotency_key, body={}, request_id=request_id, operation=operation)
        return operation()

    def close_room(self, room_id: str, request_id: str, *, idempotency_key: str) -> ServiceResponse:
        return self._idempotent(
            route=f"POST:/v1/rooms/{room_id}/close",
            key=idempotency_key,
            body={},
            request_id=request_id,
            operation=lambda: self._close_room_response(room_id, request_id),
        )

    def heartbeat_role(self, role_id: str, body: Any, request_id: str, *, role_token: str) -> ServiceResponse:
        self._authenticate_role(role_id, role_token)
        data = ensure_object(body)
        capabilities = data.get("capabilities")
        if capabilities is not None:
            if not isinstance(capabilities, list) or not all(isinstance(item, str) and item.strip() for item in capabilities):
                raise ValidationServiceError("capabilities must be a string array")
        limit = data.get("concurrency_limit")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
            raise ValidationServiceError("concurrency_limit must be a positive integer")
        try:
            role = self.repo.heartbeat_role(role_id, capabilities, limit, self.clock())
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        return self._response(200, {"role": role.to_dict(self.repo.active_lease_count(role_id))}, request_id)

    def get_inbox(self, role_id: str, request_id: str, *, role_token: str) -> ServiceResponse:
        self._authenticate_role(role_id, role_token)
        items = self.repo.claim_outbox_for_role(role_id, self.config.max_inbox_items, self.clock(), self.config.outbox_claim_timeout_seconds)
        for item in items:
            item["delivery"] = {"ack_required": True, "ack_endpoint": f"/v1/adapter/roles/{role_id}/inbox/{item['outbox_id']}/ack"}
        return self._response(200, {"items": items}, request_id)

    def ack_inbox(self, role_id: str, outbox_id: int, request_id: str, *, role_token: str) -> ServiceResponse:
        self._authenticate_role(role_id, role_token)
        try:
            self.repo.ack_outbox_for_role(outbox_id, role_id, self.clock())
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        return self._response(200, {"outbox_id": outbox_id, "status": "DELIVERED"}, request_id)

    def accept_task(self, task_id: str, request_id: str, *, role_id: str, role_token: str, idempotency_key: str, body: Any | None = None) -> ServiceResponse:
        self._authenticate_role(role_id, role_token)
        data = ensure_object(body)
        return self._idempotent(
            route=f"POST:/v1/adapter/tasks/{task_id}/accept",
            key=idempotency_key,
            body={"role_id": role_id, **data},
            request_id=request_id,
            operation=lambda: self._accept_task_response(task_id, role_id, data, request_id),
        )

    def heartbeat_task(self, task_id: str, body: Any, request_id: str, *, role_id: str, role_token: str, idempotency_key: str | None = None) -> ServiceResponse:
        self._authenticate_role(role_id, role_token)
        data = ensure_object(body)
        if idempotency_key is None:
            return self._heartbeat_task_response(task_id, data, role_id, request_id)
        return self._idempotent(route=f"POST:/v1/adapter/tasks/{task_id}/heartbeat", key=idempotency_key, body=body, request_id=request_id, operation=lambda: self._heartbeat_task_response(task_id, data, role_id, request_id))

    def submit_result(self, task_id: str, body: Any, request_id: str, *, role_id: str, role_token: str, idempotency_key: str) -> ServiceResponse:
        self._authenticate_role(role_id, role_token)
        spec = self._result_spec(body)
        return self._idempotent(
            route=f"POST:/v1/adapter/tasks/{task_id}/result",
            key=idempotency_key,
            body=body,
            request_id=request_id,
            operation=lambda: self._submit_result_response(task_id, spec, role_id, request_id),
        )

    def drain(self, request_id: str) -> ServiceResponse:
        with self._state_lock:
            self._draining = True
        self.repo.drain_open_rooms(request_id, self.clock() + self.config.close_timeout_seconds, self.clock())
        self.recover_once()
        return self._response(200, {"status": "DRAINING"}, request_id)

    def shutdown(self, request_id: str, *, timeout: float | None = None) -> ServiceResponse:
        self.drain(request_id)
        self._shutdown_requested = True
        if timeout is not None and timeout <= 0:
            raise ValidationServiceError("timeout must be positive")
        return self._response(202, {"status": "DRAINING", "shutdown_requested": True}, request_id)

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "draining": self._draining,
            "shutdown_requested": self._shutdown_requested,
            "session_dispatch": {
                "required": self.config.session_dispatch_required,
                "configured": self.session_dispatcher.is_configured(),
                "local_launch_enabled": self.config.local_launch_enabled,
                "roles": sorted(self.config.role_session_keys),
            },
        }

    def ready(self) -> dict[str, Any]:
        if self._shutdown_requested:
            return {"status": "not_ready", "reason": "shutdown_requested"}
        if self.config.session_dispatch_required and not (
            self.session_dispatcher.is_configured() or self.local_dispatcher.is_configured()
        ):
            return {"status": "not_ready", "reason": "session_dispatch_not_configured"}
        return {"status": "ready", "draining": self._draining}

    def wait_for_drain(self, timeout: float | None = None) -> bool:
        return self._drained.wait(timeout)

    def recover_once(self) -> dict[str, int]:
        timestamp = self.clock()
        outbox = self.repo.recover_outbox(timestamp, self.config.outbox_claim_timeout_seconds)
        leases = 0
        roles = 0
        closed = 0
        for lease in self._expired_leases(timestamp):
            self._recover_expired_lease(lease, timestamp)
            leases += 1
        for role in self.repo.list_roles():
            if role.status in {ROLE_IDLE, "BUSY"} and role.last_heartbeat is not None and timestamp - role.last_heartbeat > self.config.role_stale_after_seconds:
                self.repo.set_role_status(role.role_id, ROLE_STALE, timestamp)
                roles += 1
        provisions = self._recover_stale_provisions(timestamp)
        for room in self._draining_rooms():
            if self._close_room_if_ready(room, timestamp):
                closed += 1
        if self._draining and self._all_drained(timestamp):
            self._drained.set()
        return {"outbox": outbox, "leases": leases, "roles": roles, "provisions": provisions, "rooms_closed": closed}

    def _recover_stale_provisions(self, timestamp: float) -> int:
        """委托会话因服务崩溃等原因迟迟未 finalize 时，超时收尾：相关覆盖任务 FAILED，outbox 置 DELIVERED。"""
        recovered = 0
        with self.db.transaction() as conn:
            rows = conn.execute(
                """SELECT * FROM outbox WHERE kind='ROLE_PROVISION' AND status IN ('PENDING','PROCESSING') AND created_at < ?""",
                (timestamp - self.config.role_provision_timeout_seconds,),
            ).fetchall()
            for row in rows:
                payload = json.loads(row["payload_json"])
                request_id = f"recovery:provision:{row['outbox_id']}"
                self.repo._event(
                    conn, row["room_id"], row["aggregate_id"], "ROLE_PROVISION_TIMEOUT",
                    {"role_id": payload.get("target_role_id")}, request_id, timestamp,
                )
                self._fail_tasks_covered_by_tx(
                    conn, list(payload.get("capabilities") or []),
                    {"code": "role_provision_timeout", "message": "role provisioning timed out"}, timestamp, request_id,
                )
                conn.execute(
                    "UPDATE outbox SET status='DELIVERED', delivered_at=COALESCE(delivered_at,?), updated_at=? WHERE outbox_id=?",
                    (timestamp, timestamp, row["outbox_id"]),
                )
                recovered += 1
        return recovered

    def dispatch_once(self) -> int:
        if self._draining:
            return 0
        assigned = 0
        while True:
            result = self._dispatch_one()
            if not result:
                self.dispatch_session_once()
                return assigned
            assigned += 1

    def dispatch_session_once(self) -> int:
        """把已分配任务投递给角色会话：优先本地 CLI 拉起，其次外部角色会话适配器。"""
        if not (self.session_dispatcher.is_configured() or self.local_dispatcher.is_configured()):
            return 0
        role_ids = {role.role_id for role in self.repo.list_roles()}
        role_ids.update(self.config.role_session_keys)
        dispatched = 0
        timestamp = self.clock()
        for role_id in sorted(role_ids):
            if not (self.session_dispatcher.can_dispatch(role_id) or self.local_dispatcher.can_dispatch(role_id)):
                continue
            try:
                items = self.repo.claim_outbox_for_role(
                    role_id,
                    self.config.max_inbox_items,
                    timestamp,
                    self.config.outbox_claim_timeout_seconds,
                )
            except Exception:
                continue
            for item in items:
                try:
                    kind = item["kind"]
                    ack_after_dispatch = True
                    if kind == "ROOM_INVITATION":
                        if not self.session_dispatcher.can_dispatch(role_id):
                            raise SessionDispatchError(f"role session adapter is not configured for role: {role_id}")
                        result = self.session_dispatcher.send_room_invitation(
                            role_id,
                            item["payload"]["room"],
                            item["payload"]["member"],
                        )
                        event_type = "ROOM_INVITATION_DISPATCHED"
                    elif kind == "TASK_OFFER":
                        result, event_type = self._dispatch_task_offer(item, role_id)
                    elif kind == "ROLE_PROVISION":
                        result, event_type = self._dispatch_role_provision(item, role_id)
                        ack_after_dispatch = False
                    else:
                        raise SessionDispatchError(f"unsupported outbox kind: {kind}")
                    self._record_dispatch_result(
                        item,
                        role_id,
                        result,
                        event_type,
                    )
                    if ack_after_dispatch:
                        self.repo.ack_outbox_for_role(item["outbox_id"], role_id, self.clock())
                    self.repo.record_event(
                        item["room_id"],
                        item["aggregate_id"] if kind == "TASK_OFFER" else None,
                        event_type,
                        {
                            "role_id": role_id,
                            "session_key": item["payload"].get("member", {}).get("session_key") or self.session_dispatcher.session_key_for(role_id),
                            "session_id": result.get("session_id") or result.get("sessionId"),
                            "conversation_id": result.get("conversation_id") or result.get("conversationId"),
                            "outbox_id": item["outbox_id"],
                        },
                        f"session-dispatch:{item['outbox_id']}",
                        self.clock(),
                    )
                    dispatched += 1
                except (SessionDispatchError, LocalDispatchError) as exc:
                    self.repo.fail_outbox_for_role(
                        item["outbox_id"],
                        role_id,
                        str(exc),
                        self.clock(),
                        self.clock() + self.config.dispatch_interval_seconds,
                    )
                    self.repo.record_event(
                        item["room_id"],
                        item["aggregate_id"],
                        "SESSION_DISPATCH_FAILED",
                        {
                            "role_id": role_id,
                            "session_key": self.session_dispatcher.session_key_for(role_id),
                            "outbox_id": item["outbox_id"],
                            "error": str(exc),
                        },
                        f"session-dispatch-failed:{item['outbox_id']}",
                        self.clock(),
                    )
        return dispatched

    def _dispatch_task_offer(self, item: dict[str, Any], role_id: str) -> tuple[dict[str, Any], str]:
        """投递 TASK_OFFER：优先按 launch_config 本地拉起角色会话，否则交给会话适配器。"""
        if self.local_dispatcher.can_dispatch(role_id):
            role = self.repo.get_role(role_id)
            try:
                launch_config = self.repo.get_launch_config(role.launch_config_id) if role.launch_config_id else None
            except NotFoundError:
                launch_config = None
            if launch_config is None:
                raise LocalDispatchError(f"role {role_id} has no launch_config for local dispatch")
            task = item["payload"]["task"]
            prompt = (task.get("payload") or {}).get("prompt", "")
            result = self.local_dispatcher.launch_offer(
                role,
                launch_config,
                task=task,
                lease=item["payload"]["lease"],
                context=item["payload"].get("context") or {},
                prompt=prompt,
            )
            if result.get("process") is not None:
                threading.Thread(
                    target=self._finalize_local_session_after_exit,
                    args=(item, role_id, result),
                    daemon=True,
                ).start()
            return result, "LOCAL_SESSION_LAUNCHED"
        return self.session_dispatcher.send_task_offer(
            role_id,
            item["payload"]["task"],
            item["payload"]["lease"],
        ), "SESSION_DISPATCHED"

    def _finalize_local_session_after_exit(self, item: dict[str, Any], role_id: str, result: dict[str, Any]) -> None:
        """本地 CLI 会话是无状态单发执行器：运行即退出，由服务在退出后代表该角色会话完成 accept/result 收尾。"""
        process = result.get("process")
        if process is None:
            return
        task = item["payload"]["task"]
        task_id = task["task_id"]
        lease = item["payload"]["lease"]
        lease_id = lease["lease_id"]
        request_id = f"local-finalize:{task_id[:12]}"
        prompt = (task.get("payload") or {}).get("prompt", "")
        timeout = self.config.lease_ttl_seconds + 30.0
        try:
            returncode, stdout, stderr = LocalRoleRunner.wait_capture(process, input_prompt=prompt or None, timeout=timeout)
        except Exception:
            return
        current_task = self.repo.get_task(task_id)
        current_lease = self.repo.get_lease(lease_id)
        if current_task is None or current_task.state not in {TASK_ASSIGNED, TASK_RUNNING}:
            return
        if current_lease is None or current_lease.state not in ACTIVE_LEASE_STATES:
            return
        token = self.config.role_auth_by_name and None or self.config.role_tokens.get(role_id)
        summary = (stdout or "").strip() or (stderr or "").strip()
        lines = summary.splitlines()
        failed_declared = lines and lines[0].strip().upper().startswith("STATUS: FAILED")
        if returncode == 0 and summary and not failed_declared:
            clean = "\n".join(lines[1:]).strip() if lines and lines[0].strip().upper().startswith("STATUS:") else summary
            body = {"status": "SUCCEEDED", "result": {"summary": clean[:6000]}}
        elif returncode != 0:
            detail = summary or f"local CLI exited with code {returncode}"
            body = {
                "status": "FAILED",
                "result": {"summary": detail[:3000], "error": {"code": "local_cli_error", "message": detail[:500]}},
                "retryable": True,
            }
        else:
            body = {
                "status": "FAILED",
                "result": {"summary": summary[:3000], "error": {"code": "local_cli_failed", "message": (lines[1:] and "\n".join(lines[1:]).strip()[:500]) or "session declared failure"}},
                "retryable": False,
            }
        try:
            if current_lease.state == LEASE_OFFERED:
                self.accept_task(
                    task_id,
                    request_id,
                    role_id=role_id,
                    role_token=token,
                    idempotency_key=f"finalize-accept-{lease_id[:12]}",
                    body={},
                )
            self.submit_result(
                task_id,
                body,
                request_id,
                role_id=role_id,
                role_token=token,
                idempotency_key=f"finalize-result-{lease_id[:12]}",
            )
        except Exception:
            return

    def _record_dispatch_result(self, item: dict[str, Any], role_id: str, result: dict[str, Any], event_type: str) -> None:
        session_key = result.get("session_key", result.get("sessionKey"))
        session_id = result.get("session_id", result.get("sessionId"))
        conversation_id = result.get("conversation_id", result.get("conversationId"))
        if item["kind"] == "TASK_OFFER":
            adapter_context = result.get("context") if isinstance(result.get("context"), dict) else {}
            offer_context = item["payload"].get("context") if isinstance(item["payload"].get("context"), dict) else {}
            merged_context = {**offer_context, **adapter_context}
            self.repo.update_task_session(
                item["aggregate_id"],
                f"session-result:{item['outbox_id']}",
                session_key=session_key or self.session_dispatcher.session_key_for(role_id),
                session_id=session_id,
                conversation_id=conversation_id,
                session_context=merged_context or None,
                timestamp=self.clock(),
            )
        elif item["kind"] == "ROOM_INVITATION":
            member = item["payload"]["member"]
            self.repo.update_room_member_session(
                item["room_id"],
                role_id,
                session_key=session_key or member.get("session_key") or self.session_dispatcher.session_key_for(role_id),
                session_id=session_id,
                conversation_id=conversation_id,
                timestamp=self.clock(),
            )

    def _dispatch_one(self) -> bool:
        timestamp = self.clock()
        with self.db.transaction() as conn:
            rows = conn.execute(
                """SELECT t.* FROM tasks t JOIN rooms r ON r.room_id=t.room_id
                WHERE t.state='READY' AND r.status='OPEN'
                ORDER BY t.priority DESC, t.created_at, t.task_id""",
            ).fetchall()
            for row in rows:
                task = Task.from_row(row)
                role = self._select_role(task, conn, timestamp)
                if role is None:
                    if self._provision_for_task(conn, task, timestamp) == "direct":
                        role = self._select_role(task, conn, timestamp)
                if role is None:
                    continue
                lease = self.repo.create_lease_tx(conn, task.task_id, task.room_id, role.role_id, task.attempt + 1, timestamp + self.config.lease_ttl_seconds, f"dispatch:{uuid.uuid4().hex}", timestamp)
                conn.execute(
                    "UPDATE tasks SET state='ASSIGNED', attempt=attempt+1, assigned_role_id=?, updated_at=? WHERE task_id=?",
                    (role.role_id, timestamp, task.task_id),
                )
                assigned_task = self.repo.get_task(task.task_id, conn)
                self.repo._event(conn, task.room_id, task.task_id, "TASK_ASSIGNED", {"role_id": role.role_id, "lease_id": lease.lease_id, "attempt": task.attempt + 1}, f"dispatch:{lease.lease_id}", timestamp)
                conn.execute("UPDATE roles SET status='BUSY', last_assigned_at=?, updated_at=? WHERE role_id=?", (timestamp, timestamp, role.role_id))
                member_row = conn.execute("SELECT * FROM room_members WHERE room_id=? AND role_id=?", (task.room_id, role.role_id)).fetchone()
                member = RoomMember.from_row(member_row) if member_row is not None else None
                session_context = {
                    "type": "meeting_room.task_context",
                    "room_id": task.room_id,
                    "task_id": task.task_id,
                    "lease_id": lease.lease_id,
                    "role_id": role.role_id,
                    "session_key": (member.session_key if member else None) or self.session_dispatcher.session_key_for(role.role_id),
                    "session_id": member.session_id if member else None,
                    "conversation_id": (assigned_task.conversation_id if assigned_task.conversation_id else (member.conversation_id if member else None)),
                    "adapter_base_url": self.config.adapter_base_url or f"http://{self.config.host}:{self.config.port}",
                }
                conn.execute(
                    "UPDATE tasks SET session_key=?, session_id=?, conversation_id=COALESCE(conversation_id,?), session_context_json=?, updated_at=? WHERE task_id=?",
                    (session_context["session_key"], session_context["session_id"], session_context["conversation_id"], dumps(session_context), timestamp, task.task_id),
                )
                assigned_task = self.repo.get_task(task.task_id, conn)
                self.repo.insert_outbox_tx(
                    conn,
                    dedupe_key=f"lease:{lease.lease_id}",
                    kind="TASK_OFFER",
                    room_id=task.room_id,
                    target_role_id=role.role_id,
                    aggregate_id=task.task_id,
                    payload={"task": assigned_task.to_dict(), "lease": lease.to_dict(), "context": session_context},
                    timestamp=timestamp,
                )
                return True
        return False

    def _select_role(self, task: Task, conn: Any, timestamp: float) -> Role | None:
        status_clause = "" if self.config.session_dispatch_required else " AND r.status IN ('IDLE','BUSY')"
        rows = conn.execute(
            f"SELECT r.* FROM roles r JOIN room_members m ON m.role_id=r.role_id AND m.room_id=? AND m.status='JOINED' WHERE 1=1{status_clause} ORDER BY COALESCE(r.last_assigned_at, 0), r.role_id",
            (task.room_id,),
        ).fetchall()
        for row in rows:
            role = Role.from_row(row)
            dispatchable = self.session_dispatcher.can_dispatch(role.role_id) or self.local_dispatcher.can_dispatch(role.role_id)
            if self.config.session_dispatch_required and not dispatchable:
                continue
            if role.last_heartbeat is None or timestamp - role.last_heartbeat > self.config.role_stale_after_seconds:
                if not (self.config.session_dispatch_required and dispatchable):
                    continue
            if not set(task.capabilities).issubset(set(role.capabilities)):
                continue
            if self.repo.active_lease_count(role.role_id, conn) >= role.concurrency_limit:
                continue
            return role
        return None

    def _provision_for_task(self, conn: Any, task: Task, timestamp: float) -> str:
        """任务 capabilities 无任何角色覆盖时的开通决策：优先委托给项目话事人，不可委托才直接创建。

        返回状态仅用于可观测性（扫描循环不据此中断）：
        - skip：已被覆盖 / 无法开通，任务保持 READY 不阻塞队列
        - waiting：委托已 in-flight，去重不重复发
        - delegated：已创建 ROLE_PROVISION 委托 outbox
        - direct：回退直接创建空壳角色（多 cap / 无 dispatcher / 全局 cap 场景）
        """
        caps = sorted(set(task.capabilities))
        if not caps:
            return "skip"
        for role in self.repo.list_roles(conn=conn):
            if set(caps).issubset(set(role.capabilities)):
                return "skip"
        role_id = "_".join(c.replace(":", "_") for c in caps)
        if len(caps) == 1:
            project, _, sub = caps[0].partition(":")
            if project and sub:
                dispatcher_id = f"{project}_dispatcher"
                launch_config_id = self._launch_config_for_provision(conn)
                if launch_config_id is not None and self._dispatcher_dispatchable(dispatcher_id):
                    if self._has_inflight_provision(conn, role_id):
                        return "waiting"
                    self._delegate_provision_tx(conn, task, timestamp, role_id=role_id, dispatcher_id=dispatcher_id, project=project, sub=sub, capabilities=caps, launch_config_id=launch_config_id)
                    return "delegated"
        return "direct" if self._auto_provision_role_for_task(conn, task, timestamp) else "skip"

    def _dispatcher_dispatchable(self, dispatcher_id: str) -> bool:
        try:
            role = self.repo.get_role(dispatcher_id)
        except NotFoundError:
            return False
        return role.launch_config_id is not None and self.local_dispatcher.can_dispatch(dispatcher_id)

    def _has_inflight_provision(self, conn: Any, role_id: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM outbox WHERE kind='ROLE_PROVISION' AND dedupe_key=? AND status IN ('PENDING','PROCESSING')",
            (f"role-provision:{role_id}",),
        ).fetchone()
        return row is not None

    def _delegate_provision_tx(
        self,
        conn: Any,
        task: Task,
        timestamp: float,
        *,
        role_id: str,
        dispatcher_id: str,
        project: str,
        sub: str,
        capabilities: list[str],
        launch_config_id: str,
    ) -> None:
        """在调用方事务（conn）内登记对项目话事人的角色开通委托，幂等（dedupe_key 唯一）。"""
        payload = {
            "type": "role_provision_request",
            "target_role_id": role_id,
            "role_name": sub,
            "capabilities": capabilities,
            "role_dir": str(Path.home() / "workspace" / project / ".role" / sub),
            "launch_config_id": launch_config_id,
            "dispatcher_role_id": dispatcher_id,
            "project": project,
            "sub": sub,
            "room_id": task.room_id,
            "source_task_id": task.task_id,
        }
        inserted = self.repo.insert_outbox_tx(
            conn,
            dedupe_key=f"role-provision:{role_id}",
            kind="ROLE_PROVISION",
            room_id=task.room_id,
            target_role_id=dispatcher_id,
            aggregate_id=task.task_id,
            payload=payload,
            timestamp=timestamp,
        )
        if inserted:
            self.repo._event(conn, task.room_id, task.task_id, "ROLE_PROVISION_DELEGATED", payload, f"provision:{role_id}", timestamp)

    def _dispatch_role_provision(self, item: dict[str, Any], dispatcher_id: str) -> tuple[dict[str, Any], str]:
        """拉起项目话事人会话执行角色开通：创建 .role/<sub>/ 契约并注册目标角色。"""
        if not self.local_dispatcher.can_dispatch(dispatcher_id):
            raise LocalDispatchError(f"dispatcher role has no local launch path: {dispatcher_id}")
        role = self.repo.get_role(dispatcher_id)
        try:
            launch_config = self.repo.get_launch_config(role.launch_config_id) if role.launch_config_id else None
        except NotFoundError:
            launch_config = None
        if launch_config is None:
            raise LocalDispatchError(f"dispatcher role {dispatcher_id} has no launch_config for role provisioning")
        payload = item["payload"]
        message = build_role_provision_message(
            adapter_base=self.config.adapter_base_url or f"http://{self.config.host}:{self.config.port}",
            dispatcher_role_id=dispatcher_id,
            target_role_id=payload["target_role_id"],
            role_name=payload.get("role_name") or payload.get("sub") or payload["target_role_id"],
            capabilities=list(payload.get("capabilities") or []),
            role_dir=payload.get("role_dir") or "",
            launch_config_id=payload.get("launch_config_id") or launch_config.launch_config_id,
            project=payload.get("project") or "",
            sub=payload.get("sub") or "",
        )
        payload["prompt"] = message
        role_dir_text = read_role_dir_text(role.role_dir) if role.role_dir else None
        project_root = project_root_for_role(role.role_dir)
        launched = self.local_dispatcher.runner.run_issued(
            launch_config,
            prompt=message,
            chat_id=None,
            role_dir_text=role_dir_text,
            executable_env={"MEETING_ROOM_ROLE_ID": dispatcher_id, "MEETING_ROOM_DISPATCHER_TOKEN": self.config.dispatcher_token},
            cwd=project_root,
            add_dirs=[project_root] if project_root else None,
        )
        if launched.get("process") is not None:
            threading.Thread(
                target=self._finalize_role_provision_after_exit,
                args=(item, dispatcher_id, launched),
                daemon=True,
            ).start()
        return {"session_id": launched["session_id"], "pid": launched["pid"], "conversation_id": None}, "ROLE_PROVISION_LAUNCHED"

    def _finalize_role_provision_after_exit(self, item: dict[str, Any], dispatcher_id: str, result: dict[str, Any]) -> None:
        """本地 CLI 委托会话退出后收尾：成功则注册角色并接入有匹配任务的房间，失败则让覆盖任务 FAILED。"""
        process = result.get("process")
        if process is None:
            return
        payload = item["payload"]
        target = payload["target_role_id"]
        try:
            returncode, stdout, stderr = LocalRoleRunner.wait_capture(
                process, input_prompt=payload.get("prompt") or None, timeout=self.config.role_provision_timeout_seconds
            )
        except Exception:
            return
        summary = (stdout or "").strip() or (stderr or "").strip()
        lines = summary.splitlines()
        failed_declared = lines and lines[0].strip().upper().startswith("STATUS: FAILED")
        succeeded = returncode == 0 and summary and not failed_declared
        timestamp = self.clock()
        request_id = f"role-provision:{target[:12]}:{item['outbox_id']}"
        with self.db.transaction() as conn:
            outbox_row = conn.execute("SELECT status FROM outbox WHERE outbox_id=?", (item["outbox_id"],)).fetchone()
            if outbox_row is None or outbox_row["status"] not in {"PENDING", "PROCESSING"}:
                return
            capabilities = list(payload.get("capabilities") or [])
            if succeeded:
                self.repo.provision_role(
                    conn,
                    role_id=target,
                    token_hash=hash_token(f"provisioned:{target}"),
                    capabilities=capabilities,
                    concurrency_limit=1,
                    timestamp=timestamp,
                    role_name=payload.get("role_name"),
                    role_dir=payload.get("role_dir"),
                    launch_config_id=payload.get("launch_config_id"),
                )
                for room_id in self._rooms_with_matching_ready_tasks(conn, capabilities):
                    self.repo.ensure_joined_member(
                        conn,
                        room_id,
                        target,
                        {
                            "type": "meeting_room.room_invitation",
                            "room_id": room_id,
                            "role_id": target,
                            "invitation_id": f"invite_provision_{uuid.uuid4().hex}",
                            "capabilities": capabilities,
                            "session_key": f"agent:{target}:main",
                        },
                        session_key=f"agent:{target}:main",
                        session_id=str(uuid.uuid4()),
                        conversation_id=str(uuid.uuid4()),
                        timestamp=timestamp,
                    )
                self.repo._event(
                    conn, payload.get("room_id"), payload.get("source_task_id"), "ROLE_PROVISION_SUCCEEDED",
                    {"role_id": target, "dispatcher_role_id": dispatcher_id, "role_dir": payload.get("role_dir")},
                    request_id, timestamp,
                )
            else:
                detail = ((lines[1:] and "\n".join(lines[1:]).strip()[:500]) or "role provision session declared failure")
                self._fail_tasks_covered_by_tx(conn, capabilities, {"code": "role_provision_failed", "message": detail}, timestamp, request_id)
                self.repo._event(
                    conn, payload.get("room_id"), payload.get("source_task_id"), "ROLE_PROVISION_FAILED",
                    {"role_id": target, "dispatcher_role_id": dispatcher_id, "error": detail},
                    request_id, timestamp,
                )
            conn.execute(
                "UPDATE outbox SET status='DELIVERED', delivered_at=COALESCE(delivered_at,?), updated_at=? WHERE outbox_id=?",
                (timestamp, timestamp, item["outbox_id"]),
            )

    def _rooms_with_matching_ready_tasks(self, conn: Any, capabilities: list[str]) -> list[str]:
        """open 房间里存在 capabilities 被给定能力集合覆盖的 READY 任务的房间列表。"""
        role_caps = set(capabilities)
        rows = conn.execute(
            """SELECT DISTINCT t.room_id FROM tasks t JOIN rooms r ON r.room_id=t.room_id
            WHERE t.state='READY' AND r.status='OPEN'""",
        ).fetchall()
        result = []
        for row in rows:
            room_id = row["room_id"]
            task_rows = conn.execute("SELECT * FROM tasks WHERE room_id=? AND state='READY'", (room_id,)).fetchall()
            if any(set(Task.from_row(tr).capabilities).issubset(role_caps) for tr in task_rows):
                result.append(room_id)
        return result

    def _fail_tasks_covered_by_tx(self, conn: Any, capabilities: list[str], error: dict[str, Any], timestamp: float, request_id: str) -> int:
        """把所有 open 房间内 capabilities 被给定能力集合覆盖的 READY 任务置 FAILED。"""
        role_caps = set(capabilities)
        failed = 0
        rows = conn.execute(
            """SELECT t.* FROM tasks t JOIN rooms r ON r.room_id=t.room_id
            WHERE t.state='READY' AND r.status='OPEN'""",
        ).fetchall()
        for row in rows:
            task = Task.from_row(row)
            if not set(task.capabilities).issubset(role_caps):
                continue
            conn.execute(
                "UPDATE tasks SET state='FAILED', error_json=?, updated_at=?, terminal_at=? WHERE task_id=?",
                (dumps(error), timestamp, timestamp, task.task_id),
            )
            self.repo._event(conn, task.room_id, task.task_id, "TASK_FAILED", {"reason": "role_provision_failed"}, request_id, timestamp)
            failed += 1
        return failed

    def _auto_provision_role_for_task(self, conn: Any, task: Task, timestamp: float) -> bool:
        """任务 capabilities 无任何角色覆盖时，自动创建匹配角色并入房，使任务可被派发。

        仅当出现能力缺口（已有角色 capability 无法覆盖任务能力）才创建，防止对
        已规划角色自动扩权；创建动作全部在调用方事务（conn）内执行。
        """
        caps = sorted(set(task.capabilities))
        if not caps:
            return False
        for role in self.repo.list_roles(conn=conn):
            if set(caps).issubset(set(role.capabilities)):
                return False
        role_id = "_".join(c.replace(":", "_") for c in caps)
        if not (self.session_dispatcher.can_dispatch(role_id) or self.local_dispatcher.can_dispatch(role_id)):
            return False
        role_dir = None
        if len(caps) == 1 and ":" in caps[0]:
            project, _, sub = caps[0].partition(":")
            candidate = Path.home() / "workspace" / project / ".role" / sub
            if candidate.is_dir():
                role_dir = str(candidate)
        launch_config_id = self._launch_config_for_provision(conn)
        session_token = str(uuid.uuid4())
        self.repo.provision_role(
            conn,
            role_id=role_id,
            token_hash=hash_token(f"provisioned:{role_id}"),
            capabilities=caps,
            concurrency_limit=1,
            timestamp=timestamp,
            role_name=role_id,
            role_dir=role_dir,
            launch_config_id=launch_config_id,
        )
        self.repo.ensure_joined_member(
            conn,
            task.room_id,
            role_id,
            {
                "type": "meeting_room.room_invitation",
                "room_id": task.room_id,
                "role_id": role_id,
                "invitation_id": f"invite_provision_{uuid.uuid4().hex}",
                "capabilities": caps,
                "session_key": f"agent:{role_id}:main",
            },
            session_key=f"agent:{role_id}:main",
            session_id=session_token,
            conversation_id=session_token,
            timestamp=timestamp,
        )
        self.repo._event(
            conn,
            task.room_id,
            task.task_id,
            "ROLE_AUTO_PROVISIONED",
            {"role_id": role_id, "capabilities": caps, "launch_config_id": launch_config_id},
            f"provision:{role_id}",
            timestamp,
        )
        return True

    def _launch_config_for_provision(self, conn: Any) -> str | None:
        default = self.repo.get_default_launch_config(conn=conn)
        if default is not None:
            return default.launch_config_id
        for config in self.repo.list_launch_configs(conn=conn):
            if config.enabled and (config.launch_method or "").lower() == "claude":
                return config.launch_config_id
        return None

    def _expired_leases(self, timestamp: float) -> list[Lease]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM leases WHERE state IN ('OFFERED','ACCEPTED') AND expires_at<=? ORDER BY expires_at", (timestamp,)).fetchall()
        return [Lease.from_row(row) for row in rows]

    def _recover_expired_lease(self, lease: Lease, timestamp: float) -> None:
        request_id = f"recovery:{lease.lease_id}"
        with self.db.transaction() as conn:
            current = self.repo.get_lease(lease.lease_id, conn)
            if current.state not in ACTIVE_LEASE_STATES:
                return
            task = self.repo.get_task(current.task_id, conn)
            conn.execute("UPDATE leases SET state='EXPIRED', released_at=?, reason=? WHERE lease_id=?", (timestamp, "lease_timeout", current.lease_id))
            self.repo._event(conn, task.room_id, task.task_id, "LEASE_EXPIRED", {"lease_id": current.lease_id, "reason": "lease_timeout"}, request_id, timestamp)
            if task.state in {TASK_ASSIGNED, TASK_RUNNING}:
                if task.attempt < task.max_attempts:
                    conn.execute("UPDATE tasks SET state='READY', assigned_role_id=NULL, updated_at=? WHERE task_id=?", (timestamp, task.task_id))
                    self.repo._event(conn, task.room_id, task.task_id, "TASK_READY", {"reason": "lease_timeout", "attempt": task.attempt}, request_id, timestamp)
                else:
                    conn.execute("UPDATE tasks SET state='FAILED', assigned_role_id=NULL, error_json=?, updated_at=?, terminal_at=? WHERE task_id=?", (dumps({"code": "lease_timeout", "message": "lease expired too many times"}), timestamp, timestamp, task.task_id))
                    self.repo._event(conn, task.room_id, task.task_id, "TASK_FAILED", {"reason": "lease_timeout"}, request_id, timestamp)
            count = self.repo.active_lease_count(current.role_id, conn)
            conn.execute("UPDATE roles SET status=?, updated_at=? WHERE role_id=?", ("BUSY" if count else "IDLE", timestamp, current.role_id))

    def _close_room_if_ready(self, room: Room, timestamp: float) -> bool:
        if room.status != ROOM_DRAINING:
            return False
        active_leases = self._active_leases_for_room(room.room_id)
        pending_outbox = self.repo.pending_outbox_count(room.room_id)
        if active_leases or pending_outbox:
            if room.close_deadline is not None and timestamp >= room.close_deadline:
                self._fail_room_tasks(room.room_id, timestamp)
                active_leases = self._active_leases_for_room(room.room_id)
                pending_outbox = self.repo.pending_outbox_count(room.room_id)
            if active_leases or pending_outbox:
                return False
        self.repo.mark_room_closed(room.room_id, f"recovery:close:{room.room_id}", "drain_complete", timestamp)
        return True

    def _fail_room_tasks(self, room_id: str, timestamp: float) -> None:
        with self.db.transaction() as conn:
            rows = conn.execute("SELECT * FROM tasks WHERE room_id=? AND state NOT IN ('SUCCEEDED','FAILED','CANCELLED')", (room_id,)).fetchall()
            for row in rows:
                task = Task.from_row(row)
                conn.execute("UPDATE tasks SET state='FAILED', assigned_role_id=NULL, error_json=?, updated_at=?, terminal_at=? WHERE task_id=?", (dumps({"code": "room_close_timeout", "message": "room drain timed out"}), timestamp, timestamp, task.task_id))
                self.repo._event(conn, room_id, task.task_id, "TASK_FAILED", {"reason": "room_close_timeout"}, f"recovery:close:{room_id}", timestamp)
            conn.execute("UPDATE leases SET state='EXPIRED', released_at=?, reason=? WHERE room_id=? AND state IN ('OFFERED','ACCEPTED')", (timestamp, "room_close_timeout", room_id))
            conn.execute("UPDATE outbox SET status='DELIVERED', delivered_at=?, updated_at=? WHERE room_id=? AND status IN ('PENDING','PROCESSING')", (timestamp, timestamp, room_id))

    def _active_leases_for_room(self, room_id: str) -> list[Lease]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM leases WHERE room_id=? AND state IN ('OFFERED','ACCEPTED')", (room_id,)).fetchall()
        return [Lease.from_row(row) for row in rows]

    def _draining_rooms(self) -> list[Room]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM rooms WHERE status='DRAINING'").fetchall()
        return [Room.from_row(row) for row in rows]

    def _all_drained(self, timestamp: float) -> bool:
        if self._draining_rooms():
            return False
        return self.repo.pending_outbox_count() == 0 and not self._expired_leases(timestamp)

    def _invite_room_members_response(self, room_id: str, role_ids: list[str], context: Any, request_id: str) -> ServiceResponse:
        if not isinstance(context, dict):
            raise ValidationServiceError("context must be a JSON object")
        timestamp = self.clock()
        invitations = []
        for role_id in role_ids:
            try:
                role = self.repo.get_role(role_id)
            except NotFoundError as exc:
                raise NotFoundServiceError(str(exc)) from exc
            invitation_id = f"invite_{uuid.uuid4().hex}"
            invitations.append({
                "role_id": role_id,
                "invitation_id": invitation_id,
                "session_key": self.session_dispatcher.session_key_for(role_id),
                "invitation_payload": {
                    "type": "meeting_room.room_invitation",
                    "room_id": room_id,
                    "role_id": role_id,
                    "invitation_id": invitation_id,
                    "context": context,
                    "capabilities": list(role.capabilities),
                    "session_key": self.session_dispatcher.session_key_for(role_id),
                },
            })
        try:
            dispatch_to_role_ids = {role_id for role_id in role_ids if self.session_dispatcher.can_dispatch(role_id)}
            members = self.repo.create_room_invitations(room_id, invitations, request_id, timestamp, dispatch_to_role_ids=dispatch_to_role_ids)
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        except ConflictError as exc:
            raise ConflictServiceError(str(exc)) from exc
        return self._response(201, {"members": [member.to_dict() for member in members]}, request_id)

    def _join_room_response(self, room_id: str, role_id: str, invitation_id: str, session_key: Any, session_id: Any, conversation_id: Any, request_id: str) -> ServiceResponse:
        try:
            member = self.repo.join_room_member(
                room_id,
                role_id,
                invitation_id,
                request_id,
                self.clock(),
                session_key=session_key,
                session_id=session_id,
                conversation_id=conversation_id,
            )
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        except ConflictError as exc:
            raise ConflictServiceError(str(exc)) from exc
        return self._response(200, {"member": member.to_dict()}, request_id)

    def _create_task_response(self, room_id: str, parent_id: str | None, spec: TaskSpec, request_id: str, *, initiated_role_id: str | None = None, initiated_chat_id: str | None = None) -> ServiceResponse:
        try:
            task = self.repo.create_task(room_id, parent_id, spec.payload, spec.capabilities, spec.priority, spec.max_attempts or self.config.max_task_attempts, 0 if parent_id is None else self._get_task_or_raise(parent_id).depth + 1, request_id, self.clock(), initiated_role_id=initiated_role_id, initiated_chat_id=initiated_chat_id)
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        except (ConflictError, ValueError) as exc:
            raise ConflictServiceError(str(exc)) from exc
        return self._response(201, {"task": task.to_dict()}, request_id)

    def _create_children_response(self, parent: Task, specs: list[TaskSpec], request_id: str) -> ServiceResponse:
        created: list[Task] = []
        with self.db.transaction() as conn:
            room = self.repo.get_room(parent.room_id, conn)
            if room.status != ROOM_OPEN:
                raise ConflictServiceError(f"room is {room.status}; child tasks are not accepted")
            current_parent = self.repo.get_task(parent.task_id, conn)
            if current_parent.state not in {TASK_RUNNING, TASK_ASSIGNED}:
                raise ConflictServiceError("only assigned or running parent tasks may create children")
            existing = self.repo.list_tasks(parent.room_id, parent_id=parent.task_id, conn=conn)
            if existing:
                return self._response(200, {"tasks": [item.to_dict() for item in existing], "parent": current_parent.to_dict()}, request_id)
            timestamp = self.clock()
            from .models import extract_task_name
            for spec in specs:
                task_id = f"task_{uuid.uuid4().hex}"
                conn.execute(
                    """INSERT INTO tasks(task_id,room_id,parent_id,state,payload_json,capabilities_json,priority,attempt,max_attempts,depth,task_name,initiated_role_id,initiated_chat_id,conversation_id,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (task_id, parent.room_id, parent.task_id, TASK_NEW, dumps(spec.payload), dumps(list(spec.capabilities)), spec.priority, 0, spec.max_attempts or self.config.max_task_attempts, parent.depth + 1,
                     extract_task_name(spec.payload), current_parent.assigned_role_id, current_parent.conversation_id, extract_conversation_id(spec.payload), timestamp, timestamp),
                )
                self.repo._event(conn, parent.room_id, task_id, "TASK_CREATED", {"parent_id": parent.task_id, "depth": parent.depth + 1}, request_id, timestamp)
                conn.execute("UPDATE tasks SET state='READY', updated_at=? WHERE task_id=?", (timestamp, task_id))
                self.repo._event(conn, parent.room_id, task_id, "TASK_READY", {}, request_id, timestamp)
                created.append(self.repo.get_task(task_id, conn))
            conn.execute("UPDATE tasks SET state='WAITING_CHILDREN', waiting_since=?, updated_at=? WHERE task_id=?", (timestamp, timestamp, parent.task_id))
            self.repo._event(conn, parent.room_id, parent.task_id, "TASK_WAITING_CHILDREN", {"child_count": len(created)}, request_id, timestamp)
            active_leases = conn.execute(
                "SELECT lease_id, role_id FROM leases WHERE task_id=? AND state IN ('OFFERED','ACCEPTED')",
                (parent.task_id,),
            ).fetchall()
            for lease_row in active_leases:
                conn.execute(
                    "UPDATE leases SET state='RELEASED', released_at=?, reason=? WHERE lease_id=?",
                    (timestamp, "parent_waiting_children", lease_row["lease_id"]),
                )
                self.repo._event(
                    conn,
                    parent.room_id,
                    parent.task_id,
                    "LEASE_RELEASED",
                    {"lease_id": lease_row["lease_id"], "reason": "parent_waiting_children"},
                    request_id,
                    timestamp,
                )
                active_count = self.repo.active_lease_count(lease_row["role_id"], conn)
                conn.execute(
                    "UPDATE roles SET status=?, updated_at=? WHERE role_id=?",
                    ("BUSY" if active_count else "IDLE", timestamp, lease_row["role_id"]),
                )
        return self._response(201, {"parent": self._get_task_or_raise(parent.task_id).to_dict(), "tasks": [item.to_dict() for item in created]}, request_id)

    def _cancel_task_response(self, task_id: str, request_id: str) -> ServiceResponse:
        try:
            task = self.repo.get_task(task_id)
            if task.state == TASK_CANCELLED:
                return self._response(200, {"task": task.to_dict()}, request_id)
            if task.state in {TASK_SUCCEEDED, TASK_FAILED}:
                raise ConflictServiceError(f"terminal task cannot be cancelled: {task.state}")
            with self.db.transaction() as conn:
                current = self.repo.get_task(task_id, conn)
                conn.execute("UPDATE tasks SET state='CANCELLED', assigned_role_id=NULL, updated_at=?, terminal_at=? WHERE task_id=?", (self.clock(), self.clock(), task_id))
                self.repo._event(conn, current.room_id, task_id, "TASK_CANCELLED", {"reason": "requested"}, request_id, self.clock())
                conn.execute("UPDATE leases SET state='RELEASED', released_at=?, reason=? WHERE task_id=? AND state IN ('OFFERED','ACCEPTED')", (self.clock(), "task_cancelled", task_id))
            return self._response(200, {"task": self._get_task_or_raise(task_id).to_dict()}, request_id)
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc

    def _close_room_response(self, room_id: str, request_id: str) -> ServiceResponse:
        try:
            room = self.repo.close_room(room_id, request_id, self.clock() + self.config.close_timeout_seconds, self.clock())
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        except (ConflictError, ValueError) as exc:
            raise ConflictServiceError(str(exc)) from exc
        self.recover_once()
        return self._response(202 if room.status != ROOM_CLOSED else 200, {"room": self.repo.get_room(room_id).to_dict()}, request_id)

    def _accept_task_response(self, task_id: str, role_id: str, data: dict[str, Any], request_id: str) -> ServiceResponse:
        try:
            lease = self.repo.accept_lease(task_id, role_id, request_id, self.clock())
            task = self.repo.get_task(task_id)
            if task.state == TASK_ASSIGNED:
                self.repo.transition_task(task_id, TASK_RUNNING, request_id, assigned_role_id=role_id, timestamp=self.clock(), event_payload={"role_id": role_id})
            self.repo.update_task_session(
                task_id,
                request_id,
                session_key=data.get("session_key", data.get("sessionKey")),
                session_id=data.get("session_id", data.get("sessionId")),
                conversation_id=data.get("conversation_id", data.get("conversationId")),
                session_context=data.get("session_context", data.get("sessionContext")) if isinstance(data.get("session_context", data.get("sessionContext")), dict) else None,
                timestamp=self.clock(),
            )
            return self._response(200, {"task": self._get_task_or_raise(task_id).to_dict(), "lease": lease.to_dict()}, request_id)
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        except (ConflictError, ValueError) as exc:
            raise ConflictServiceError(str(exc)) from exc

    def _heartbeat_task_response(self, task_id: str, data: dict[str, Any], role_id: str, request_id: str) -> ServiceResponse:
        try:
            lease = self.repo.get_active_lease_for_task(task_id)
            if lease is None or lease.role_id != role_id:
                raise ForbiddenError("task is not assigned to this role")
            ttl = data.get("ttl_seconds", self.config.lease_ttl_seconds)
            if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl <= 0:
                raise ValidationServiceError("ttl_seconds must be positive")
            updated = self.repo.heartbeat_lease(task_id, role_id, request_id, self.clock() + float(ttl), self.clock())
            return self._response(200, {"lease": updated.to_dict()}, request_id)
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc

    def _submit_result_response(self, task_id: str, spec: ResultSpec, role_id: str, request_id: str) -> ServiceResponse:
        try:
            task = self.repo.get_task(task_id)
            lease = self.repo.get_active_lease_for_task(task_id)
            if lease is None or lease.role_id != role_id:
                raise ForbiddenError("task is not assigned to this role")
            if task.state not in {TASK_RUNNING, TASK_ASSIGNED}:
                if task.state in {TASK_SUCCEEDED, TASK_FAILED, TASK_CANCELLED, TASK_WAITING_CHILDREN}:
                    return self._response(200, {"task": task.to_dict()}, request_id)
                raise ConflictServiceError(f"task cannot accept result in {task.state}")
            self.repo.update_task_session(
                task_id,
                request_id,
                session_key=spec.session_key,
                session_id=spec.session_id,
                conversation_id=spec.conversation_id,
                session_context=spec.session_context or {"type": "meeting_room.task_context", "task_id": task_id, "role_id": role_id},
                timestamp=self.clock(),
            )
            if spec.status == "FAILED" and spec.retryable and task.attempt < task.max_attempts:
                updated = self.repo.transition_task(task_id, TASK_READY, request_id, timestamp=self.clock(), error=spec.error or {"code": "task_failed"}, clear_assigned_role=True, event_type="TASK_RETRY", event_payload={"retryable": True, "attempt": task.attempt})
            else:
                target = TASK_SUCCEEDED if spec.status == "SUCCEEDED" else TASK_FAILED
                updated = self.repo.transition_task(task_id, target, request_id, timestamp=self.clock(), result=spec.result, error=spec.error, clear_assigned_role=True, terminal=True, event_payload={"role_id": role_id})
            self.repo.release_lease(lease.lease_id, request_id, "result_submitted", self.clock())
            self._aggregate_parent_if_ready(updated.parent_id, request_id)
            return self._response(200, {"task": self._get_task_or_raise(task_id).to_dict()}, request_id)
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc

    def _aggregate_parent_if_ready(self, parent_id: str | None, request_id: str) -> None:
        if parent_id is None:
            return
        with self.db.transaction() as conn:
            parent = self.repo.get_task(parent_id, conn)
            if parent.state != TASK_WAITING_CHILDREN:
                return
            rows = conn.execute("SELECT * FROM tasks WHERE parent_id=? ORDER BY created_at, task_id", (parent_id,)).fetchall()
            children = [Task.from_row(row) for row in rows]
            if not children or any(child.state not in {TASK_SUCCEEDED, TASK_FAILED, TASK_CANCELLED} for child in children):
                return
            failures = [child for child in children if child.state != TASK_SUCCEEDED]
            aggregate = {"children": [{"task_id": child.task_id, "state": child.state, "result": child.result, "error": child.error} for child in children]}
            if failures:
                conn.execute("UPDATE tasks SET state='FAILED', result_json=?, error_json=?, updated_at=?, terminal_at=? WHERE task_id=?", (dumps(aggregate), dumps({"code": "child_failed", "failed_task_ids": [child.task_id for child in failures]}), self.clock(), self.clock(), parent_id))
                self.repo._event(conn, parent.room_id, parent_id, "TASK_FAILED", {"reason": "child_failed", "failed_task_ids": [child.task_id for child in failures]}, request_id, self.clock())
            else:
                conn.execute("UPDATE tasks SET state='SUCCEEDED', result_json=?, updated_at=?, terminal_at=? WHERE task_id=?", (dumps(aggregate), self.clock(), self.clock(), parent_id))
                self.repo._event(conn, parent.room_id, parent_id, "TASK_SUCCEEDED", {"reason": "children_complete"}, request_id, self.clock())

    def _idempotent(self, *, route: str, key: str, body: Any, request_id: str, operation: Callable[[], ServiceResponse]) -> ServiceResponse:
        if not key or len(key) > 256:
            raise ValidationServiceError("Idempotency-Key must be a non-empty string")
        body_digest = request_hash(body)
        existing = self.repo.get_idempotency(route, key)
        if existing is not None:
            if existing["request_hash"] != body_digest:
                raise IdempotencyConflictError("Idempotency-Key was already used with a different request")
            response_body = json.loads(existing["response_json"])
            response_body.setdefault("request_id", request_id)
            return ServiceResponse(existing["response_status"], response_body)
        response = operation()
        timestamp = self.clock()
        try:
            with self.db.transaction() as conn:
                existing = self.repo.get_idempotency(route, key, conn)
                if existing is not None:
                    if existing["request_hash"] != body_digest:
                        raise IdempotencyConflictError("Idempotency-Key was already used with a different request")
                    return ServiceResponse(existing["response_status"], json.loads(existing["response_json"]))
                self.repo.save_idempotency_tx(conn, route, key, body_digest, response.status, response.body, request_id, timestamp)
        except IdempotencyConflictError:
            raise
        return response

    def _task_spec(self, body: Any) -> TaskSpec:
        try:
            return TaskSpec.from_payload(body, default_max_attempts=self.config.max_task_attempts)
        except ValidationError as exc:
            raise ValidationServiceError(str(exc)) from exc

    def _result_spec(self, body: Any) -> ResultSpec:
        try:
            return ResultSpec.from_payload(body)
        except ValidationError as exc:
            raise ValidationServiceError(str(exc)) from exc

    def _get_task_or_raise(self, task_id: str) -> Task:
        try:
            return self.repo.get_task(task_id)
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc

    def _authenticate_dispatcher(self, token: str | None) -> None:
        if not token or hash_token(token) != self.config.dispatcher_token_hash:
            raise UnauthorizedError("dispatcher authorization failed")

    def _authenticate_role(self, role_id: str, token: str | None) -> Role:
        if self.config.role_auth_by_name:
            try:
                return self.repo.get_role(role_id)
            except NotFoundError as exc:
                raise UnauthorizedError("role authorization failed") from exc
        if not token:
            raise UnauthorizedError("role authorization failed")
        try:
            role = self.repo.get_role(role_id)
        except NotFoundError as exc:
            raise UnauthorizedError("role authorization failed") from exc
        if hash_token(token) != role.token_hash:
            raise UnauthorizedError("role authorization failed")
        return role

    def _ensure_available_for_root(self) -> None:
        if self._draining:
            raise UnavailableError("service is draining")

    def _ensure_session_dispatch_ready(self) -> None:
        if self.config.session_dispatch_required and not (
            self.session_dispatcher.is_configured() or self.local_dispatcher.is_configured()
        ):
            raise UnavailableError("session dispatch is not configured")

    def _ensure_available_for_child(self, parent: Task) -> None:
        self._ensure_available_for_root()
        try:
            room = self.repo.get_room(parent.room_id)
        except NotFoundError as exc:
            raise NotFoundServiceError(str(exc)) from exc
        if room.status != ROOM_OPEN:
            raise UnavailableError("room is draining")

    @staticmethod
    def _response(status: int, body: dict[str, Any], request_id: str) -> ServiceResponse:
        result = dict(body)
        result["request_id"] = request_id
        return ServiceResponse(status, result)

    def _dispatch_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.dispatch_once()
            except Exception:
                pass
            self._stop.wait(self.config.dispatch_interval_seconds)

    def _recovery_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.recover_once()
            except Exception:
                pass
            self._stop.wait(self.config.recovery_interval_seconds)
