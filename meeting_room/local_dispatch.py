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
    auth_header = (
        f"-H 'X-Role-ID: {role_id}'"
        if config.role_auth_by_name
        else "-H 'Authorization: Bearer $MEETING_ROOM_ROLE_TOKEN' " f"-H 'X-Role-ID: {role_id}'"
    )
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


def build_role_provision_message(
    *,
    adapter_base: str,
    dispatcher_role_id: str,
    target_role_id: str,
    role_name: str,
    capabilities: list[str],
    role_dir: str,
    launch_config_id: str,
    project: str,
    sub: str,
) -> str:
    """为被拉起的项目话事人（dispatcher）会话组装「创建项目角色」指令。

    话事人在真实项目工作区创建 `.role/<sub>/` 契约，再用会议室注册 API（dispatcher
    Bearer 鉴权，token 经 MEETING_ROOM_DISPATCHER_TOKEN 环境变量提供）注册目标角色。
    """
    cap_json = json.dumps(capabilities, ensure_ascii=False)
    register_body = json.dumps(
        {
            "role_id": target_role_id,
            "role_name": role_name,
            "capabilities": capabilities,
            "concurrency_limit": 1,
            "role_dir": role_dir,
            "launch_config_id": launch_config_id,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return (
        f"你是 {project} 项目的话事人（dispatcher 角色 {dispatcher_role_id}），被会议室服务以一次性执行会话拉起。"
        "你的任务是**为项目创建业界标准的项目角色契约并注册到会议室服务**。不要把这套说明当普通文档，直接执行。\n"
        f"- 会议室服务 API 地址：{adapter_base}\n"
        f"- 当前工作区（cwd）已是 {project} 项目根目录，后续创建工作区路径基于它，不要绕到别处。\n\n"
        f"【目标角色】{target_role_id}（capability `{cap_json}`）：项目需要一名 {sub} 角色完成对应职责。\n"
        "【第一步：创建角色契约】在项目根目录下创建角色目录 `.role/{sub}/`，至少写入 `SKILL.md`"
        f"（编写职责契约：适用场景、工作流、输入输出、边界；参考同项目下 `.role/architect/SKILL.md`、`.role/researcher/SKILL.md` 的结构与文风，"
        f"紧跟项目契约规范为 {sub} 职责定制）。如需 SOUL.md 等可一并创建。角色契约目录必须是：{role_dir}\n"
        "【第二步：注册角色】创建完成后，用下面的 curl 把角色注册到会议室服务（Bearer 令牌就是环境变量 "
        "`MEETING_ROOM_DISPATCHER_TOKEN`，直接引用即可）：\n"
        f"curl -s -X POST {adapter_base}/v1/roles -H 'Content-Type: application/json' "
        "-H \"Authorization: Bearer $MEETING_ROOM_DISPATCHER_TOKEN\" "
        f"-H 'Idempotency-Key: register-{project}-{sub}' "
        f"-d '{register_body}'\n"
        "响应中应包含 role_id 与 role.role_id 匹配。若注册被拒，先读错误信息修正后重试。\n\n"
        "【输出要求】第一行必须写 `STATUS: SUCCEEDED`（契约与注册都成功）或 `STATUS: FAILED`，第二行起写一句执行经过"
        "（如创建了哪些 .role 文件、注册响应状态）。不要输出 JSON 外壳，不要用代码块包裹。\n"
    )


def read_role_dir_text(role_dir: str) -> str | None:
    path = Path(role_dir) / "SKILL.md"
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
        return self.config.local_launch_enabled and (self.config.role_auth_by_name or bool(self.config.role_tokens))

    def can_dispatch(self, role_id: str) -> bool:
        return self.config.local_launch_enabled and (self.config.role_auth_by_name or role_id in self.config.role_tokens)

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
        token = self.config.role_tokens.get(role.role_id)
        if not token and not self.config.role_auth_by_name:
            raise LocalDispatchError(f"no plaintext role token available for role: {role.role_id}")
        offer = build_local_offer_message(role.role_id, task, lease, context, self.config)
        combined = offer if not prompt else f"{offer}\n\n【任务内容】\n{prompt}"
        role_dir_text = read_role_dir_text(role.role_dir) if role.role_dir else None
        project_root = project_root_for_role(role.role_dir)
        chat_id = task.get("conversation_id") or None
        executable_env = {"MEETING_ROOM_ROLE_ID": role.role_id}
        if token:
            executable_env["MEETING_ROOM_ROLE_TOKEN"] = token
        launched = self.runner.run_issued(
            launch_config,
            prompt=combined,
            chat_id=chat_id,
            role_dir_text=role_dir_text,
            executable_env=executable_env,
            cwd=project_root,
            add_dirs=[project_root] if project_root else None,
        )
        return {
            "session_id": launched["session_id"],
            "pid": launched["pid"],
            "argv": list(launched["invocation"].argv),
            "conversation_id": chat_id,
            "process": launched.get("process"),
        }