from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable


class ValidationError(ValueError):
    pass


LAUNCH_METHODS = {"codex", "claude"}


@dataclass(frozen=True)
class LaunchConfigSpec:
    name: str
    launch_method: str
    model: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    thinking_effort: str | None = None
    extra_args: tuple[str, ...] = ()
    is_default: bool = False
    enabled: bool = True
    description: str | None = None

    @classmethod
    def from_payload(cls, value: Any, *, partial: bool = False) -> "LaunchConfigSpec":
        data = ensure_object(value)
        name = optional_string(data, "name", max_length=128)
        launch_method = optional_string(data, "launch_method", max_length=16)
        if launch_method is not None and launch_method.lower() not in LAUNCH_METHODS:
            raise ValidationError("launch_method must be codex or claude")
        if not partial:
            if not name:
                raise ValidationError("name must be a non-empty string")
            if not launch_method:
                raise ValidationError("launch_method must be codex or claude")
        model = optional_string(data, "model", max_length=256)
        base_url = optional_string(data, "base_url", max_length=512)
        api_key = optional_string(data, "api_key", max_length=512)
        thinking_effort = optional_string(data, "thinking_effort", max_length=64)
        raw_args = data.get("extra_args", [])
        if not isinstance(raw_args, list):
            raise ValidationError("extra_args must be a JSON array")
        extra_args = tuple(
            item.strip() for item in raw_args if isinstance(item, str) and item.strip()
        )
        is_default = data.get("is_default", False)
        if not isinstance(is_default, bool):
            raise ValidationError("is_default must be a boolean")
        enabled = data.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValidationError("enabled must be a boolean")
        description = optional_string(data, "description", max_length=512)
        return cls(name, (launch_method or "").lower(), model, base_url, api_key, thinking_effort, extra_args, is_default, enabled, description)


@dataclass(frozen=True)
class RoleRegistrationSpec:
    role_id: str
    token: str
    capabilities: tuple[str, ...]
    concurrency_limit: int = 1
    role_name: str | None = None
    role_dir: str | None = None
    launch_config_id: str | None = None

    @classmethod
    def from_payload(cls, value: Any) -> "RoleRegistrationSpec":
        data = ensure_object(value)
        role_id = required_string(data, "role_id", max_length=128)
        token = required_string(data, "token", max_length=512)
        capabilities = tuple(string_list(data, "capabilities"))
        limit = bounded_int(data, "concurrency_limit", 1, 1, 1024)
        role_name = optional_string(data, "role_name", max_length=128)
        role_dir = optional_string(data, "role_dir", max_length=1024)
        launch_config_id = optional_string(data, "launch_config_id", max_length=128)
        return cls(role_id, token, capabilities, limit, role_name, role_dir, launch_config_id)


def ensure_object(value: Any, field: str = "body") -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValidationError(f"{field} must be a JSON object")
    return value


def required_string(data: dict[str, Any], name: str, *, max_length: int = 256) -> str:
    value = data.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string")
    value = value.strip()
    if len(value) > max_length:
        raise ValidationError(f"{name} is too long")
    return value


def optional_string(data: dict[str, Any], name: str, *, max_length: int = 256) -> str | None:
    value = data.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > max_length:
        raise ValidationError(f"{name} must be a string")
    return value


def string_list(data: dict[str, Any], name: str, *, max_items: int = 128) -> list[str]:
    value = data.get(name, [])
    if not isinstance(value, list) or len(value) > max_items:
        raise ValidationError(f"{name} must be a JSON array")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValidationError(f"{name} must contain non-empty strings")
        result.append(item.strip())
    return sorted(set(result))


def bounded_int(data: dict[str, Any], name: str, default: int, minimum: int, maximum: int) -> int:
    value = data.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValidationError(f"{name} must be an integer between {minimum} and {maximum}")
    return value


def json_object(value: Any, field: str, *, max_bytes: int = 1024 * 1024) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(f"{field} must be a JSON object")
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{field} must be JSON serializable") from exc
    if len(encoded.encode("utf-8")) > max_bytes:
        raise ValidationError(f"{field} is too large")
    return value


@dataclass(frozen=True)
class TaskSpec:
    payload: dict[str, Any]
    capabilities: tuple[str, ...]
    max_attempts: int | None = None
    priority: int = 0

    @classmethod
    def from_payload(cls, value: Any, *, default_max_attempts: int, max_attempts_limit: int = 100) -> "TaskSpec":
        data = ensure_object(value)
        payload = json_object(data.get("payload", {}), "payload")
        capabilities = tuple(string_list(data, "capabilities"))
        max_attempts = data.get("max_attempts")
        if max_attempts is not None:
            if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or not 1 <= max_attempts <= max_attempts_limit:
                raise ValidationError("max_attempts must be an integer between 1 and 100")
        priority = data.get("priority", 0)
        if isinstance(priority, bool) or not isinstance(priority, int) or not -100 <= priority <= 100:
            raise ValidationError("priority must be an integer between -100 and 100")
        return cls(payload, capabilities, max_attempts if max_attempts is not None else default_max_attempts, priority)


@dataclass(frozen=True)
class ResultSpec:
    status: str
    result: dict[str, Any]
    error: dict[str, Any] | None
    retryable: bool
    session_key: str | None = None
    session_id: str | None = None
    conversation_id: str | None = None
    session_context: dict[str, Any] | None = None

    @classmethod
    def from_payload(cls, value: Any) -> "ResultSpec":
        data = ensure_object(value)
        status = required_string(data, "status", max_length=32).upper()
        if status not in {"SUCCEEDED", "FAILED"}:
            raise ValidationError("status must be SUCCEEDED or FAILED")
        result = json_object(data.get("result", {}), "result")
        raw_error = data.get("error")
        error = None if raw_error is None else json_object(raw_error, "error")
        retryable = data.get("retryable", False)
        if not isinstance(retryable, bool):
            raise ValidationError("retryable must be a boolean")

        def optional_alias(*names: str) -> str | None:
            for name in names:
                raw = data.get(name)
                if raw is None:
                    continue
                if not isinstance(raw, str) or not raw.strip():
                    raise ValidationError(f"{name} must be a non-empty string")
                return raw.strip()
            return None

        raw_context = data.get("session_context", data.get("sessionContext"))
        session_context = None if raw_context is None else json_object(raw_context, "session_context")
        return cls(
            status,
            result,
            error,
            retryable,
            optional_alias("session_key", "sessionKey"),
            optional_alias("session_id", "sessionId"),
            optional_alias("conversation_id", "conversationId"),
            session_context,
        )
