from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from .config import Config


class SessionDispatchError(RuntimeError):
    pass


class SessionDispatcher:
    """通过外部角色会话适配器唤起指定角色的固定会话。

    会议室服务只依赖下面这个稳定的 HTTP 合约，不依赖任何具体角色运行时：

    POST <role_session_adapter_url>
    {
      "type": "meeting_room.task_offer",
      "source_session_key": "...",
      "target_role_id": "...",
      "target_session_key": "...",
      "message": "...",
      "task": {...},
      "lease": {...}
    }

    适配器负责把消息投递给目标角色固定会话；目标角色随后只能通过会议室适配 API
    接受租约、续租并提交结果。
    """

    def __init__(self, config: Config) -> None:
        self.config = config

    def session_key_for(self, role_id: str) -> str:
        return self.config.role_session_keys.get(role_id, f"agent:{role_id}:main")

    def is_configured(self) -> bool:
        return bool(self.config.role_session_adapter_url and self.config.role_session_keys)

    def can_dispatch(self, role_id: str) -> bool:
        return bool(self.config.role_session_adapter_url and self.session_key_for(role_id))

    def send_room_invitation(self, role_id: str, room: dict[str, Any], member: dict[str, Any]) -> dict[str, Any]:
        if not self.can_dispatch(role_id):
            raise SessionDispatchError(f"role session adapter is not configured for role: {role_id}")
        invitation = member.get("invitation_payload") or {}
        body = {
            "type": "meeting_room.room_invitation",
            "source_session_key": self.config.session_source_key,
            "target_role_id": role_id,
            "target_session_key": member.get("session_key") or self.session_key_for(role_id),
            "message": self._build_invitation_message(role_id, room, member),
            "context": invitation.get("context", {}),
            "room": room,
            "member": member,
            "invitation": invitation,
        }
        return self._post(body)

    def send_task_offer(self, role_id: str, task: dict[str, Any], lease: dict[str, Any]) -> dict[str, Any]:
        if not self.can_dispatch(role_id):
            raise SessionDispatchError(f"role session adapter is not configured for role: {role_id}")
        message = self._build_message(role_id, task, lease)
        context = {
            "type": "meeting_room.task_context",
            "room_id": task["room_id"],
            "task_id": task["task_id"],
            "lease_id": lease["lease_id"],
            "role_id": role_id,
            "source_session_key": self.config.session_source_key,
            "target_session_key": self.session_key_for(role_id),
            "adapter_base_url": self.config.adapter_base_url or f"http://{self.config.host}:{self.config.port}",
            "conversation_id": task.get("conversation_id"),
        }
        body = {
            "type": "meeting_room.task_offer",
            "source_session_key": self.config.session_source_key,
            "target_role_id": role_id,
            "target_session_key": self.session_key_for(role_id),
            "message": message,
            "context": context,
            "task": task,
            "lease": lease,
        }
        return self._post(body)

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/json",
            "X-Meeting-Room-Event": body.get("type", "meeting_room.event"),
        }
        if self.config.role_session_adapter_token:
            headers["Authorization"] = f"Bearer {self.config.role_session_adapter_token}"
        request = urllib.request.Request(
            self.config.role_session_adapter_url.rstrip("/"),
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.config.session_send_timeout_seconds) as response:
                raw = response.read().decode("utf-8")
                if not 200 <= response.status < 300:
                    raise SessionDispatchError(f"role session adapter returned HTTP {response.status}")
                if not raw:
                    return {"status": response.status}
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise SessionDispatchError("role session adapter returned invalid JSON") from exc
                if not isinstance(parsed, dict):
                    raise SessionDispatchError("role session adapter must return a JSON object")
                return parsed
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            raise SessionDispatchError(f"role session adapter returned HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise SessionDispatchError(f"role session adapter unavailable: {exc.reason}") from exc
        except TimeoutError as exc:
            raise SessionDispatchError("role session adapter timed out") from exc

    def _build_invitation_message(self, role_id: str, room: dict[str, Any], member: dict[str, Any]) -> str:
        adapter_base = self.config.adapter_base_url or f"http://{self.config.host}:{self.config.port}"
        room_id = room["room_id"]
        return (
            "会议室服务邀请你加入一个指定会议室。请在当前固定角色会话中确认并调用入会接口，"
            "不要启动子代理，也不要把邀请当作普通通知。\n"
            f"角色：{role_id}\n"
            f"会议室 ID：{room_id}\n"
            f"邀请 ID：{member.get('invitation_id')}\n"
            f"入会接口：POST {adapter_base}/v1/adapter/rooms/{room_id}/join\n"
            "请使用当前角色运行环境已有的 role token，并在请求体中回传当前 session_key、session_id 或 conversation_id（若运行时提供）。\n"
            f"会议室与邀请上下文：{json.dumps({'room': room, 'member': member}, ensure_ascii=False, separators=(',', ':'))}"
        )

    def _build_message(self, role_id: str, task: dict[str, Any], lease: dict[str, Any]) -> str:
        adapter_base = self.config.adapter_base_url or f"http://{self.config.host}:{self.config.port}"
        task_id = task["task_id"]
        payload = json.dumps({"task": task, "lease": lease}, ensure_ascii=False, separators=(",", ":"))
        return (
            "会议室服务已通过角色会话适配器派发任务。请直接在当前指定角色会话执行，"
            "不要启动子代理，也不要把本消息当作普通通知。\n"
            f"角色：{role_id}\n"
            f"任务 ID：{task_id}\n"
            f"会议室服务适配地址：{adapter_base}\n"
            "适配协议鉴权：请使用当前角色运行环境已有的 role token，不要向其他角色索取 token。\n"
            "执行要求：先通过角色适配协议接受租约；执行期间按需续租；完成后通过 result 接口提交 SUCCEEDED 或 FAILED。\n"
            f"接受接口：POST {adapter_base}/v1/adapter/tasks/{task_id}/accept\n"
            f"续租接口：POST {adapter_base}/v1/adapter/tasks/{task_id}/heartbeat\n"
            f"结果接口：POST {adapter_base}/v1/adapter/tasks/{task_id}/result\n"
            f"任务与租约：{payload}"
        )
