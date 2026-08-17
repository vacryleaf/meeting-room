from __future__ import annotations

import json
import os
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .models import LaunchConfig


class LaunchError(RuntimeError):
    pass


CLAUDE_BIN = "claude"
CODEX_BIN = "codex"
DSH_BIN = os.environ.get("DSH_BIN", "dsh")


@dataclass
class LaunchInvocation:
    """组装好的本地 CLI 启动命令与环境变量。"""
    argv: list[str]
    env: dict[str, str] = field(default_factory=dict)
    stdin_prompt: str | None = None


def build_invocation(
    launch_config: LaunchConfig,
    *,
    session_id: str | None = None,
    prompt: str = "",
    role_dir_text: str | None = None,
    add_dirs: Iterable[str] | None = None,
) -> LaunchInvocation:
    """根据启动配置组装 claude / codex / dsh 的命令行与环境变量，不执行。"""
    method = (launch_config.launch_method or "").lower()
    if method == "claude":
        return _build_claude(
            launch_config, session_id=session_id, prompt=prompt, role_dir_text=role_dir_text, add_dirs=add_dirs
        )
    if method == "codex":
        return _build_codex(launch_config, session_id=session_id, prompt=prompt, role_dir_text=role_dir_text)
    if method == "dsh":
        return _build_dsh(launch_config, prompt=prompt, role_dir_text=role_dir_text)
    raise LaunchError(f"unsupported launch_method: {launch_config.launch_method}")


def _build_claude(
    config: LaunchConfig,
    *,
    session_id: str | None,
    prompt: str,
    role_dir_text: str | None,
    add_dirs: Iterable[str] | None,
) -> LaunchInvocation:
    argv = [CLAUDE_BIN, "-p"]
    if session_id:
        try:
            uuid.UUID(str(session_id))
        except ValueError:
            session_id = str(uuid.uuid4())
        argv += ["--session-id", session_id]
    if config.model:
        argv += ["--model", config.model]
    if config.thinking_effort:
        argv += ["--effort", config.thinking_effort]
    allowed_dirs: set[str] = set()
    for i, extra in enumerate(config.extra_args):
        argv.append(extra)
        if extra == "--add-dir" and i + 1 < len(config.extra_args):
            allowed_dirs.add(config.extra_args[i + 1])
    for directory in add_dirs or ():
        if directory not in allowed_dirs:
            argv += ["--add-dir", directory]
            allowed_dirs.add(directory)
    system_prompt = _combined_system_prompt(role_dir_text)
    if system_prompt:
        argv += ["--append-system-prompt", system_prompt]
    env = {}
    if config.base_url:
        env["ANTHROPIC_BASE_URL"] = config.base_url
    if config.api_key:
        env["ANTHROPIC_AUTH_TOKEN"] = config.api_key
    return LaunchInvocation(argv=argv, env=env, stdin_prompt=prompt or None)


def _build_codex(
    config: LaunchConfig,
    *,
    session_id: str | None,
    prompt: str,
    role_dir_text: str | None,
) -> LaunchInvocation:
    argv = [CODEX_BIN, "exec"]
    if config.model:
        argv += ["-m", config.model]
    for extra in config.extra_args:
        argv.append(extra)
    if role_dir_text:
        argv += ["--system-prompt", role_dir_text]
    if prompt:
        argv.append(prompt)
    if session_id:
        argv = [CODEX_BIN, "exec", "resume", session_id, *argv[2:]]
    else:
        argv = [CODEX_BIN, "exec", *argv[2:]]
    env = {}
    if config.api_key:
        env["OPENAI_API_KEY"] = config.api_key
    if config.base_url:
        env["OPENAI_BASE_URL"] = config.base_url
    env["CODEX_RESUME_NO_TIMELINE"] = "1"
    return LaunchInvocation(argv=argv, env=env)


def _build_dsh(
    config: LaunchConfig,
    *,
    prompt: str,
    role_dir_text: str | None,
) -> LaunchInvocation:
    """组装 dsh headless 一次性会话命令。

    DSH headless 模式以位置参数接收任务文本，运行后打印最终 assistant 消息并退出。
    模型/Provider/API Key 由 ~/.dsh/settings.yaml 配置；launch_config 中的
    api_key/base_url 通过环境变量传入（需在 settings.yaml 中引用对应 env 名）。
    角色契约（SKILL.md）拼接到任务文本前面，因为 DSH 无 --system-prompt 参数。
    """
    argv = [DSH_BIN, "--profile", "headless"]
    for extra in config.extra_args:
        argv.append(extra)
    combined = prompt
    if role_dir_text:
        combined = role_dir_text + "\n\n" + prompt
    argv.append(combined)
    env = {}
    if config.api_key:
        env["DSH_API_KEY"] = config.api_key
    if config.base_url:
        env["DSH_BASE_URL"] = config.base_url
    return LaunchInvocation(argv=argv, env=env, stdin_prompt=None)


def _combined_system_prompt(role_dir_text: str | None) -> str | None:
    if not role_dir_text:
        return None
    return role_dir_text[:20000]


class LocalRoleRunner:
    """按 launch_config 以本地 CLI 子进程拉起角色会话，执行后返回会话 id。"""

    def __init__(self, *, timeout_seconds: float = 30.0) -> None:
        self.timeout_seconds = timeout_seconds

    @staticmethod
    def new_session_id() -> str:
        return str(uuid.uuid4())

    def build(self, config: LaunchConfig, *, chat_id: str | None, prompt_size: int = 20000) -> dict[str, Any]:
        """为管理员/控制面构造可预览的启动命令（不执行）。chat_id 为空时服务生成 UUID。"""
        session_id = chat_id or self.new_session_id()
        invocation = build_invocation(
            config,
            session_id=session_id,
            prompt="<task prompt>",
            role_dir_text=None,
        )
        return {
            "launch_config_id": config.launch_config_id,
            "method": config.launch_method,
            "session_id": session_id,
            "argv": invocation.argv,
            "env_keys": sorted(invocation.env),
        }

    def run_issued(
        self,
        config: LaunchConfig,
        *,
        prompt: str,
        chat_id: str | None,
        role_dir_text: str | None = None,
        executable_env: dict[str, str] | None = None,
        cwd: str | None = None,
        add_dirs: list[str] | None = None,
    ) -> dict[str, Any]:
        """拉起子进程执行下发任务；claude 会话 id 由服务预先生成确定，codex 采用会话续接。"""
        session_id = chat_id or self.new_session_id()
        invocation = build_invocation(
            config, session_id=session_id, prompt=prompt, role_dir_text=role_dir_text, add_dirs=add_dirs
        )
        env = {**os.environ, **invocation.env, **(executable_env or {})}
        workdir = cwd if (cwd and os.path.isdir(cwd)) else None
        try:
            process = subprocess.Popen(
                invocation.argv,
                env=env,
                cwd=workdir,
                stdin=subprocess.PIPE if invocation.stdin_prompt is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except OSError as exc:
            raise LaunchError(f"cannot start {config.launch_method} CLI: {exc}") from exc
        return {
            "session_id": session_id,
            "pid": process.pid,
            "invocation": invocation,
            "process": process,
            "stdin_prompt": invocation.stdin_prompt,
        }

    @staticmethod
    def wait_capture(process: "subprocess.Popen[str]", *, input_prompt: str | None = None, timeout: float) -> tuple[int, str, str]:
        """等待本地 CLI 子进程结束并捕获完整输出；超时则终止进程后仍返回已有输出。"""
        try:
            stdout, stderr = process.communicate(input=input_prompt, timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                stdout, stderr = process.communicate(timeout=5)
            except Exception:
                stdout, stderr = "", ""
        return process.returncode, stdout or "", stderr or ""