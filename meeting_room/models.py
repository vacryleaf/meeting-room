from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any


def decode_json(value: str | None, default: Any) -> Any:
    if value is None:
        return default
    return json.loads(value)


_CONVERSATION_ID_KEYS = (
    "conversation_id",
    "conversationId",
    "dialog_id",
    "dialogId",
    "chat_id",
    "chatId",
    "thread_id",
    "threadId",
)
_CONVERSATION_CONTAINER_KEYS = ("conversation", "dialog", "chat", "thread", "data", "metadata", "result", "output")
_NOTES_CONTAINER_KEYS = ("data", "output", "result", "content", "metadata")
_MEETING_NOTES_KEYS = (
    "meeting_notes",
    "meetingNotes",
    "meeting_summary",
    "meetingSummary",
    "minutes",
    "summary",
    "notes",
    "纪要",
)


def _non_empty_identifier(value: Any) -> str | None:
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        text = str(value).strip()
        return text or None
    return None


def extract_conversation_id(*values: Any) -> str | None:
    """从任务 payload/result 的常见字段中读取对话标识，不改变原始 JSON。"""
    for value in values:
        if not isinstance(value, dict):
            continue
        for key in _CONVERSATION_ID_KEYS:
            identifier = _non_empty_identifier(value.get(key))
            if identifier is not None:
                return identifier
        for key in _CONVERSATION_CONTAINER_KEYS:
            identifier = extract_conversation_id(value.get(key))
            if identifier is not None:
                return identifier
    return None


def extract_meeting_notes(*values: Any) -> Any:
    """读取会议室 metadata 或任务结果中的纪要字段，兼容常见命名。"""
    for value in values:
        if not isinstance(value, dict):
            continue
        for key in _MEETING_NOTES_KEYS:
            notes = value.get(key)
            if notes not in (None, "", [], {}):
                return notes
        for key in _NOTES_CONTAINER_KEYS:
            notes = extract_meeting_notes(value.get(key))
            if notes not in (None, "", [], {}):
                return notes
    return None


def extract_task_name(payload: dict[str, Any]) -> str | None:
    """从任务 payload 中提取简短任务名称，兼容 prompt / 名称 常见命名。"""
    for key in ("task_name", "taskName", "name", "title"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:200]
    prompt = payload.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        text = prompt.strip().replace("\n", " ")
        return text[:200]
    return None


@dataclass(frozen=True)
class Project:
    project_id: str
    project_dir: str
    name: str
    created_at: float
    updated_at: float

    @classmethod
    def from_row(cls, row: Any) -> "Project":
        return cls(row["project_id"], row["project_dir"], row["name"], row["created_at"], row["updated_at"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "project_dir": self.project_dir,
            "name": self.name,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class Room:
    room_id: str
    status: str
    project_id: str | None
    metadata: dict[str, Any]
    initiated_chat_id: str | None
    created_at: float
    updated_at: float
    close_requested_at: float | None
    close_deadline: float | None

    @classmethod
    def from_row(cls, row: Any) -> "Room":
        return cls(row["room_id"], row["status"], row["project_id"], decode_json(row["metadata_json"], {}), row["initiated_chat_id"], row["created_at"], row["updated_at"], row["close_requested_at"], row["close_deadline"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "room_id": self.room_id,
            "status": self.status,
            "project_id": self.project_id,
            "metadata": self.metadata,
            "initiated_chat_id": self.initiated_chat_id,
            "meeting_notes": extract_meeting_notes(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "close_requested_at": self.close_requested_at,
            "close_deadline": self.close_deadline,
        }


@dataclass(frozen=True)
class Task:
    task_id: str
    room_id: str
    parent_id: str | None
    state: str
    payload: dict[str, Any]
    capabilities: tuple[str, ...]
    priority: int
    attempt: int
    max_attempts: int
    depth: int
    assigned_role_id: str | None
    initiated_role_id: str | None
    initiated_chat_id: str | None
    task_name: str | None
    session_key: str | None
    session_id: str | None
    conversation_id: str | None
    session_context: dict[str, Any] | None
    result: dict[str, Any] | None
    error: dict[str, Any] | None
    created_at: float
    updated_at: float
    waiting_since: float | None
    terminal_at: float | None

    @classmethod
    def from_row(cls, row: Any) -> "Task":
        return cls(
            row["task_id"], row["room_id"], row["parent_id"], row["state"],
            decode_json(row["payload_json"], {}), tuple(decode_json(row["capabilities_json"], [])),
            row["priority"], row["attempt"], row["max_attempts"], row["depth"], row["assigned_role_id"],
            row["initiated_role_id"], row["initiated_chat_id"], row["task_name"],
            row["session_key"], row["session_id"], row["conversation_id"], decode_json(row["session_context_json"], None),
            decode_json(row["result_json"], None), decode_json(row["error_json"], None),
            row["created_at"], row["updated_at"], row["waiting_since"], row["terminal_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "room_id": self.room_id,
            "parent_id": self.parent_id,
            "state": self.state,
            "payload": self.payload,
            "capabilities": list(self.capabilities),
            "priority": self.priority,
            "attempt": self.attempt,
            "max_attempts": self.max_attempts,
            "depth": self.depth,
            "assigned_role_id": self.assigned_role_id,
            "initiated_role_id": self.initiated_role_id,
            "initiated_chat_id": self.initiated_chat_id,
            "task_name": self.task_name,
            "session_key": self.session_key,
            "session_id": self.session_id,
            "conversation_id": self.conversation_id or extract_conversation_id(self.payload, self.result),
            "session_context": self.session_context,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "waiting_since": self.waiting_since,
            "terminal_at": self.terminal_at,
        }


@dataclass(frozen=True)
class Role:
    role_id: str
    role_name: str | None
    token_hash: str
    capabilities: tuple[str, ...]
    concurrency_limit: int
    status: str
    role_dir: str | None
    launch_config_id: str | None
    last_heartbeat: float | None
    last_assigned_at: float | None
    created_at: float
    updated_at: float

    @classmethod
    def from_row(cls, row: Any) -> "Role":
        return cls(row["role_id"], row["role_name"], row["token_hash"], tuple(decode_json(row["capabilities_json"], [])), row["concurrency_limit"], row["status"], row["role_dir"], row["launch_config_id"], row["last_heartbeat"], row["last_assigned_at"], row["created_at"], row["updated_at"])

    def to_dict(self, active_leases: int = 0) -> dict[str, Any]:
        return {
            "role_id": self.role_id,
            "role_name": self.role_name,
            "capabilities": list(self.capabilities),
            "concurrency_limit": self.concurrency_limit,
            "active_leases": active_leases,
            "status": self.status,
            "role_dir": self.role_dir,
            "launch_config_id": self.launch_config_id,
            "last_heartbeat": self.last_heartbeat,
            "last_assigned_at": self.last_assigned_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class RoomMember:
    room_id: str
    role_id: str
    status: str
    invitation_id: str
    invitation_payload: dict[str, Any]
    invited_at: float
    joined_at: float | None
    last_heartbeat: float | None
    session_key: str | None
    session_id: str | None
    conversation_id: str | None
    created_at: float
    updated_at: float

    @classmethod
    def from_row(cls, row: Any) -> "RoomMember":
        return cls(
            row["room_id"], row["role_id"], row["status"], row["invitation_id"],
            decode_json(row["invitation_payload_json"], {}), row["invited_at"], row["joined_at"],
            row["last_heartbeat"], row["session_key"], row["session_id"], row["conversation_id"],
            row["created_at"], row["updated_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "room_id": self.room_id,
            "role_id": self.role_id,
            "status": self.status,
            "invitation_id": self.invitation_id,
            "invitation_payload": self.invitation_payload,
            "invited_at": self.invited_at,
            "joined_at": self.joined_at,
            "last_heartbeat": self.last_heartbeat,
            "session_key": self.session_key,
            "session_id": self.session_id,
            "conversation_id": self.conversation_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class Lease:
    lease_id: str
    task_id: str
    room_id: str
    role_id: str
    state: str
    attempt: int
    offered_at: float
    accepted_at: float | None
    expires_at: float
    last_heartbeat: float | None
    released_at: float | None
    reason: str | None

    @classmethod
    def from_row(cls, row: Any) -> "Lease":
        return cls(row["lease_id"], row["task_id"], row["room_id"], row["role_id"], row["state"], row["attempt"], row["offered_at"], row["accepted_at"], row["expires_at"], row["last_heartbeat"], row["released_at"], row["reason"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "task_id": self.task_id,
            "room_id": self.room_id,
            "role_id": self.role_id,
            "state": self.state,
            "attempt": self.attempt,
            "offered_at": self.offered_at,
            "accepted_at": self.accepted_at,
            "expires_at": self.expires_at,
            "last_heartbeat": self.last_heartbeat,
            "released_at": self.released_at,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class Event:
    event_id: int
    room_id: str
    task_id: str | None
    event_type: str
    payload: dict[str, Any]
    request_id: str
    created_at: float

    @classmethod
    def from_row(cls, row: Any) -> "Event":
        return cls(row["event_id"], row["room_id"], row["task_id"], row["event_type"], decode_json(row["payload_json"], {}), row["request_id"], row["created_at"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "room_id": self.room_id,
            "task_id": self.task_id,
            "event_type": self.event_type,
            "payload": self.payload,
            "request_id": self.request_id,
            "created_at": self.created_at,
        }


def mask_secret(value: str | None) -> str | None:
    """api_key / token 脱敏展示：仅保留前 2 与后 4 位。"""
    if not value:
        return None
    if len(value) <= 8:
        return "****"
    return f"{value[:2]}****{value[-4:]}"


@dataclass(frozen=True)
class LaunchConfig:
    launch_config_id: str
    name: str
    launch_method: str
    model: str | None
    base_url: str | None
    api_key: str | None
    thinking_effort: str | None
    extra_args: tuple[str, ...]
    is_default: bool
    enabled: bool
    description: str | None
    created_at: float
    updated_at: float

    @classmethod
    def from_row(cls, row: Any) -> "LaunchConfig":
        return cls(
            row["launch_config_id"], row["name"], row["launch_method"], row["model"],
            row["base_url"], row["api_key"], row["thinking_effort"],
            tuple(decode_json(row["extra_args_json"], [])),
            bool(row["is_default"]), bool(row["enabled"]), row["description"],
            row["created_at"], row["updated_at"],
        )

    def to_dict(self, *, include_api_key: bool = False) -> dict[str, Any]:
        return {
            "launch_config_id": self.launch_config_id,
            "name": self.name,
            "launch_method": self.launch_method,
            "model": self.model,
            "base_url": self.base_url,
            "api_key": self.api_key if include_api_key else mask_secret(self.api_key),
            "thinking_effort": self.thinking_effort,
            "extra_args": list(self.extra_args),
            "is_default": self.is_default,
            "enabled": self.enabled,
            "description": self.description,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
