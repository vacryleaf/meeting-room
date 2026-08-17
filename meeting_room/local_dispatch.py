from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import Config
from .local_runner import LocalRoleRunner


class LocalDispatchError(RuntimeError):
    pass


def build_local_offer_message(role_id: str, task: dict[str, Any], lease: dict[str, Any], context: dict[str, Any], config: Config) -> str:
    """为被本地 CLI 拉起的角色会话组装任务指令（含接入适配协议的步骤）。"""
    adapter_base = config.adapter_base_url or f"http://{config.host}:{config.port}"
    task_id = task["task_id"]
    lease_id = lease.get("lease_id")
    payload = json.dumps({"task": task, "lease": lease, "context": context}, ensure_ascii=False, separators=(",", ":"))
    auth_header = f"-H 'X-Role-ID: {role_id}'"
    return (
        "你是被会议室服务以一次性执行会话拉起的角色会话，接下来是一条必须执行的任务指令。"
        "你必须用 Bash 里的 curl 命令与会议室服务 API 交互来完成任务，不要把下面的接口说明当作普通文档。\n"
        f"- 会议室服务 API 地址：{adapter_base}\n"
        f"- 你的角色：{role_id}（请求头中携带 {auth_header}）\n"
        f"- 任务 ID：{task_id}；租约 ID：{lease_id}\n\n"
        "【第一步：接受任务】立即执行下面的 curl 命令接受任务并继续（不是提问，直接执行）：\n"
        f"curl -s -X POST {adapter_base}/v1/adapter/tasks/{task_id}/accept -H 'Content-Type: application/json' "
        f"{auth_header} -H 'Idempotency-Key: accept-{task_id[:12]}' -d '{{}}'\n"
        "响应中 task.state 会变为 RUNNING。\n\n"
        "【第二步：执行任务】然后在当前角色会话内直接完成下面的任务。若你需要长时间思考/等待，先用 heartbeat 续租（每 60 秒左右一次）：\n"
        f"curl -s -X POST {adapter_base}/v1/adapter/tasks/{task_id}/heartbeat -H 'Content-Type: application/json' {auth_header} -d '{{}}'\n\n"
        "【第三步：提交结果】任务完成后调用 result 提交结论，成功后 task.state 变为 SUCCEEDED：\n"
        f"curl -s -X POST {adapter_base}/v1/adapter/tasks/{task_id}/result -H 'Content-Type: application/json' "
        f"{auth_header} -H 'Idempotency-Key: result-{task_id[:12]}' "
        "-d '{\"status\":\"SUCCEEDED\",\"result\":{\"summary\":\"<你的结论>\"}}'\n"
        "若无法完成，则提交 {\"status\":\"FAILED\",\"result\":{\"summary\":\"<原因>\",\"error\":{\"code\":\"<code>\",\"message\":\"<原因>\"}},\"retryable\":false}。\n\n"
        "【输出要求】你作为一次性执行会话，最终输出时第一行必须写 `STATUS: SUCCEEDED`（任务成功）或 `STATUS: FAILED`，"
        "第二行起才是你的结论正文（如调研结论、执行经过）。不要输出 JSON 外壳，不要输出额外的代码块包裹。\n\n"
        f"任务与租约上下文（供参考，勿照抄作为正文）：{payload}"
    )


def read_role_dir_text(role_dir: str) -> str | None:
    path = Path(role_dir) / "SKILL.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return text[:20000]


def build_join_message(role_id: str, room: dict[str, Any], member: dict[str, Any], config: Config) -> str:
    """为被本地 CLI 拉起的角色会话组装「加入会议室」指令（一次性执行会话完成 join）。"""
    adapter_base = config.adapter_base_url or f"http://{config.host}:{config.port}"
    room_id = room["room_id"]
    invitation_id = member.get("invitation_id")
    return (
        "你是被会议室服务以一次性执行会话拉起的角色会话，任务是加入指定的会议室。不要把它当普通文档，直接执行。\n"
        f"- 会议室服务 API 地址：{adapter_base}\n"
        f"- 你的角色：{role_id}（请求头携带 `-H 'X-Role-ID: {role_id}'`）\n"
        f"- 会议室 ID：{room_id}；邀请 ID：{invitation_id}\n\n"
        "【执行】立即执行下面的 curl 加入会议室并结束（不是提问，直接执行）：\n"
        f"curl -s -X POST {adapter_base}/v1/adapter/rooms/{room_id}/join -H 'Content-Type: application/json' "
        f"-H 'X-Role-ID: {role_id}' -H 'Idempotency-Key: join-{str(invitation_id)[:12]}' "
        f"-d '{{\"invitation_id\":\"{invitation_id}\"}}'\n"
        "响应中 member.status 应变为 JOINED。\n\n"
        "【输出要求】第一行写 `STATUS: SUCCEEDED` 或 `STATUS: FAILED`，第二行起写一句执行结果。\n"
    )


def read_project_role_overlay(project_dir: str | None, sub: str) -> str | None:
    """读取项目契约单文件 <project_dir>/.role/<sub>.md（只含项目特有信息），缺失返回 None。"""
    if not project_dir:
        return None
    path = Path(project_dir) / ".role" / f"{sub}.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return text[:20000]


def project_root_for_role(role_dir: str | None) -> str | None:
    """从角色目录推导工作区根：项目角色（…/workspace/<project>/.role/<role>）为项目根，全局角色（~/.role/<role>）返回 None。"""
    if not role_dir:
        return None
    path = Path(role_dir).resolve()
    global_role_home = Path.home() / ".role"
    if path == global_role_home or global_role_home in path.parents:
        return None
    parts = path.parts
    if ".role" in parts:
        idx = parts.index(".role")
        if idx > 0:
            return str(Path(*parts[:idx]))
    return None


class LocalRoleDispatcher:
    """按角色绑定的 launch_config 以本地 CLI 子进程拉起角色会话（主链路）。

    服务不在此执行任何任务逻辑，只负责组装命令与环境变量并 Popen；
    被拉起会话通过会议室适配 API 自行 accept / heartbeat / result。
    """

    def __init__(self, config: Config, runner: LocalRoleRunner | None = None) -> None:
        self.config = config
        self.runner = runner or LocalRoleRunner()

    def is_configured(self) -> bool:
        return self.config.local_launch_enabled

    def can_dispatch(self, role_id: str) -> bool:
        return self.config.local_launch_enabled

    def launch_offer(
        self,
        role: Any,
        launch_config: Any,
        *,
        task: dict[str, Any],
        lease: dict[str, Any],
        context: dict[str, Any],
        prompt: str = "",
    ) -> dict[str, Any]:
        offer = build_local_offer_message(role.role_id, task, lease, context, self.config)
        combined = offer if not prompt else f"{offer}\n\n【任务内容】\n{prompt}"
        role_dir_text = read_role_dir_text(role.role_dir) if role.role_dir else None
        project_dir = context.get("project_dir") if isinstance(context, dict) else None
        overlay = read_project_role_overlay(project_dir, role.role_id) if project_dir else None
        if overlay:
            project_name = Path(project_dir).name
            overlay_block = f"\n\n【{project_name} 项目对 {role.role_id} 角色的项目特定契约】\n{overlay}"
            role_dir_text = f"{role_dir_text}{overlay_block}" if role_dir_text else overlay_block.lstrip("\n")
        chat_id = None  # 每任务一个新会话，不延续上下文
        executable_env = {"MEETING_ROOM_ROLE_ID": role.role_id}
        launched = self.runner.run_issued(
            launch_config,
            prompt=combined,
            chat_id=chat_id,
            role_dir_text=role_dir_text,
            executable_env=executable_env,
            cwd=project_dir,
            add_dirs=[project_dir] if project_dir else None,
        )
        return {
            "session_id": launched["session_id"],
            "pid": launched["pid"],
            "argv": list(launched["invocation"].argv),
            "conversation_id": chat_id,
            "process": launched.get("process"),
            "final_prompt": launched.get("stdin_prompt"),
        }