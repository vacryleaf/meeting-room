from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class Config:
    db_path: Path | str = field(default_factory=lambda: Path.cwd() / "var" / "meeting_room.sqlite3")
    host: str = "127.0.0.1"
    port: int = 8080
    dispatcher_token: str = "dispatcher-dev-token"
    role_tokens: Mapping[str, str] = field(default_factory=dict)
    role_session_adapter_url: str = ""
    role_session_adapter_token: str = ""
    session_source_key: str = "agent:main:main"
    role_session_keys: Mapping[str, str] = field(default_factory=dict)
    role_definitions: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    session_dispatch_required: bool = True
    local_launch_enabled: bool = True
    role_auth_by_name: bool = False
    adapter_base_url: str | None = None
    session_send_timeout_seconds: float = 20.0
    lease_ttl_seconds: float = 30.0
    role_stale_after_seconds: float = 90.0
    outbox_claim_timeout_seconds: float = 30.0
    recovery_interval_seconds: float = 1.0
    dispatch_interval_seconds: float = 0.25
    close_timeout_seconds: float = 60.0
    role_provision_timeout_seconds: float = 300.0
    max_task_attempts: int = 3
    max_child_depth: int = 3
    max_children_per_task: int = 32
    max_inbox_items: int = 32
    http_max_body_bytes: int = 2 * 1024 * 1024

    def __post_init__(self) -> None:
        self.db_path = Path(self.db_path) if str(self.db_path) != ":memory:" else ":memory:"
        if self.port < 0 or self.port > 65535:
            raise ValueError("port must be between 0 and 65535")
        if self.lease_ttl_seconds <= 0:
            raise ValueError("lease_ttl_seconds must be positive")
        if self.role_stale_after_seconds <= 0:
            raise ValueError("role_stale_after_seconds must be positive")
        if self.max_task_attempts < 1:
            raise ValueError("max_task_attempts must be at least 1")
        if self.max_child_depth < 0:
            raise ValueError("max_child_depth must not be negative")
        if self.max_children_per_task < 1:
            raise ValueError("max_children_per_task must be at least 1")
        if self.session_send_timeout_seconds <= 0:
            raise ValueError("session_send_timeout_seconds must be positive")

    @property
    def dispatcher_token_hash(self) -> str:
        return hash_token(self.dispatcher_token)

    @classmethod
    def from_env(cls) -> "Config":
        raw_roles = os.environ.get("MEETING_ROOM_ROLE_TOKENS", "{}")
        try:
            role_tokens = json.loads(raw_roles)
        except json.JSONDecodeError as exc:
            raise ValueError("MEETING_ROOM_ROLE_TOKENS must be a JSON object") from exc
        if not isinstance(role_tokens, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in role_tokens.items()
        ):
            raise ValueError("MEETING_ROOM_ROLE_TOKENS must map role IDs to token strings")

        raw_sessions = os.environ.get("MEETING_ROOM_ROLE_SESSION_KEYS", "{}")
        try:
            role_session_keys = json.loads(raw_sessions)
        except json.JSONDecodeError as exc:
            raise ValueError("MEETING_ROOM_ROLE_SESSION_KEYS must be a JSON object") from exc
        if not isinstance(role_session_keys, dict) or not all(
            isinstance(key, str) and isinstance(value, str) and value.strip()
            for key, value in role_session_keys.items()
        ):
            raise ValueError("MEETING_ROOM_ROLE_SESSION_KEYS must map role IDs to session keys")

        raw_definitions = os.environ.get("MEETING_ROOM_ROLE_DEFINITIONS", "{}")
        try:
            role_definitions = json.loads(raw_definitions)
        except json.JSONDecodeError as exc:
            raise ValueError("MEETING_ROOM_ROLE_DEFINITIONS must be a JSON object") from exc
        if not isinstance(role_definitions, dict) or not all(
            isinstance(key, str) and isinstance(value, dict)
            for key, value in role_definitions.items()
        ):
            raise ValueError("MEETING_ROOM_ROLE_DEFINITIONS must map role IDs to objects")

        db_path = os.environ.get("MEETING_ROOM_DB_PATH")
        return cls(
            db_path=Path(db_path) if db_path else Path.cwd() / "var" / "meeting_room.sqlite3",
            host=os.environ.get("MEETING_ROOM_HOST", "127.0.0.1"),
            port=int(os.environ.get("MEETING_ROOM_PORT", "8080")),
            dispatcher_token=os.environ.get("MEETING_ROOM_DISPATCHER_TOKEN", "dispatcher-dev-token"),
            role_tokens=role_tokens,
            role_session_adapter_url=os.environ.get("MEETING_ROOM_ROLE_SESSION_ADAPTER_URL", ""),
            role_session_adapter_token=os.environ.get("MEETING_ROOM_ROLE_SESSION_ADAPTER_TOKEN", ""),
            session_source_key=os.environ.get("MEETING_ROOM_SESSION_SOURCE_KEY", "agent:main:main"),
            role_session_keys=role_session_keys,
            role_definitions=role_definitions,
            session_dispatch_required=os.environ.get("MEETING_ROOM_SESSION_DISPATCH_REQUIRED", "true").lower() in {"1", "true", "yes", "on"},
            local_launch_enabled=os.environ.get("MEETING_ROOM_LOCAL_LAUNCH_ENABLED", "1").lower() in {"1", "true", "yes", "on"},
            role_auth_by_name=os.environ.get("MEETING_ROOM_ROLE_AUTH_BY_NAME", "").lower() in {"1", "true", "yes", "on"},
            adapter_base_url=os.environ.get("MEETING_ROOM_ADAPTER_BASE_URL") or None,
            session_send_timeout_seconds=float(os.environ.get("MEETING_ROOM_SESSION_SEND_TIMEOUT", "20")),
            lease_ttl_seconds=float(os.environ.get("MEETING_ROOM_LEASE_TTL", "30")),
            role_stale_after_seconds=float(os.environ.get("MEETING_ROOM_ROLE_STALE_AFTER", "90")),
            outbox_claim_timeout_seconds=float(os.environ.get("MEETING_ROOM_OUTBOX_CLAIM_TIMEOUT", "30")),
            recovery_interval_seconds=float(os.environ.get("MEETING_ROOM_RECOVERY_INTERVAL", "1")),
            dispatch_interval_seconds=float(os.environ.get("MEETING_ROOM_DISPATCH_INTERVAL", "0.25")),
            close_timeout_seconds=float(os.environ.get("MEETING_ROOM_CLOSE_TIMEOUT", "60")),
            role_provision_timeout_seconds=float(os.environ.get("MEETING_ROOM_ROLE_PROVISION_TIMEOUT", "300")),
            max_task_attempts=int(os.environ.get("MEETING_ROOM_MAX_TASK_ATTEMPTS", "3")),
            max_child_depth=int(os.environ.get("MEETING_ROOM_MAX_CHILD_DEPTH", "3")),
            max_children_per_task=int(os.environ.get("MEETING_ROOM_MAX_CHILDREN", "32")),
            max_inbox_items=int(os.environ.get("MEETING_ROOM_MAX_INBOX_ITEMS", "32")),
        )
