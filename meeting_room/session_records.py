from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class SessionRecordError(RuntimeError):
    pass


def _default_claude_projects_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def _default_codex_sessions_dir() -> Path:
    return Path.home() / ".codex" / "sessions"


def _default_dsh_sessions_dir() -> Path:
    return Path.home() / ".dsh" / "sessions"


def lookup_session(
    chat_id: str,
    *,
    engine: str,
    claude_projects_dir: Path | str | None = None,
    codex_sessions_dir: Path | str | None = None,
    dsh_sessions_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """按 chat_id 查询本地 codex/claude/dsh 会话记录，返回按时间排序的消息列表。"""
    chat_id = chat_id.strip()
    if engine == "claude":
        root = Path(claude_projects_dir or _default_claude_projects_dir())
        path = _find_by_basename(root, chat_id)
        if path is None:
            raise SessionRecordError(f"no claude session file found for {chat_id}")
        return _parse_claude_file(path)
    if engine == "codex":
        root = Path(codex_sessions_dir or _default_codex_sessions_dir())
        path = _find_codex_session(root, chat_id)
        if path is None:
            raise SessionRecordError(f"no codex session file found for {chat_id}")
        return _parse_codex_file(path)
    if engine == "dsh":
        root = Path(dsh_sessions_dir or _default_dsh_sessions_dir())
        path = _find_dsh_session(root, chat_id)
        if path is None:
            raise SessionRecordError(f"no dsh session file found for {chat_id}")
        return _parse_dsh_file(path)
    raise SessionRecordError(f"unsupported engine: {engine}")


def _find_by_basename(root: Path, chat_id: str) -> Path | None:
    if not root.is_dir():
        return None
    target = f"{chat_id}.jsonl"
    for path in root.rglob("*.jsonl"):
        if path.name == target:
            return path
    return None


def _find_codex_session(root: Path, chat_id: str) -> Path | None:
    if not root.is_dir():
        return None
    for path in root.rglob("*.jsonl"):
        if path.name == "session_index.jsonl":
            continue
        if path.name.endswith(f"-{chat_id}.jsonl") or path.name == f"{chat_id}.jsonl":
            return path
    return None


def _find_dsh_session(root: Path, chat_id: str) -> Path | None:
    """DSH 会话存储为 <root>/<workspace-slug>/session-<uuid>/session.jsonl.zstd。

    chat_id 可能是 session ID（session-<uuid>）或裸 UUID；匹配目录名。
    """
    if not root.is_dir():
        return None
    targets = {chat_id, f"session-{chat_id}"}
    for path in root.rglob("session.jsonl.zstd"):
        if path.parent.name in targets:
            return path
    return None


def _decompress_zstd(path: Path) -> bytes:
    """尝试用 zstd CLI 或 Python zstandard 库解压 .zstd 文件。"""
    try:
        import subprocess
        result = subprocess.run(
            ["zstd", "-d", "--stdout", str(path)],
            capture_output=True,
            timeout=10,
        )
        if result.returncode == 0:
            return result.stdout
    except (OSError, FileNotFoundError):
        pass
    except subprocess.TimeoutExpired:
        pass
    try:
        import zstandard
        dctx = zstandard.ZstdDecompressor()
        with open(path, "rb") as f:
            return dctx.decompress(f.read())
    except ImportError:
        pass
    raise SessionRecordError(
        "dsh session files are zstd-compressed; install the 'zstd' CLI tool or 'zstandard' Python package to read them"
    )


def _load_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError as exc:
        raise SessionRecordError(f"cannot read session file {path}: {exc}") from exc
    return records


def _parse_claude_file(path: Path) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    session_id = path.stem
    for record in _load_records(path):
        record_type = record.get("type")
        if record_type not in {"user", "assistant"}:
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role not in {"user", "assistant"}:
            role = record_type
        content = message.get("content")
        if isinstance(content, str):
            messages.append(_message(role, "text", content, record.get("timestamp"), session_id, str(path)))
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "text":
                    messages.append(_message(role, "text", block.get("text"), record.get("timestamp"), session_id, str(path)))
                elif block_type == "thinking":
                    messages.append(_message(role, "thinking", block.get("thinking"), record.get("timestamp"), session_id, str(path)))
                elif block_type == "tool_use":
                    messages.append(_message(role, "tool_use", json.dumps({"name": block.get("name"), "input": block.get("input")}, ensure_ascii=False, separators=(",", ":")), record.get("timestamp"), session_id, str(path)))
                elif block_type == "tool_result":
                    output = block.get("content")
                    if isinstance(output, list):
                        output = "\n".join(item.get("text", "") for item in output if isinstance(item, dict) and item.get("type") == "text")
                    messages.append(_message("tool", "tool_result", str(output), record.get("timestamp"), session_id, str(path)))
    return messages


def _parse_codex_file(path: Path) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    session_id = path.stem.rsplit("-", 1)[-1]
    for record in _load_records(path):
        if record.get("type") != "response_item":
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("type") == "reasoning":
            continue
        role = payload.get("role") or "assistant"
        content = payload.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            text = block.get("text")
            if block_type == "input_text":
                if text and _looks_injected_context(text):
                    continue
                messages.append(_message("user", "text", text, record.get("timestamp"), session_id, str(path), block.get("call_id")))
            elif block_type == "output_text":
                messages.append(_message("assistant", "text", text, record.get("timestamp"), session_id, str(path)))
            elif block_type == "function_call":
                messages.append(_message("assistant", "tool_use", json.dumps({"name": block.get("name"), "arguments": block.get("arguments")}, ensure_ascii=False, separators=(",", ":")), record.get("timestamp"), session_id, str(path), block.get("call_id")))
            elif block_type == "function_call_output":
                messages.append(_message("tool", "tool_result", str(block.get("output")), record.get("timestamp"), session_id, str(path), block.get("call_id")))
    return messages


def _parse_dsh_file(path: Path) -> list[dict[str, Any]]:
    """解析 DSH 会话记录（zstd 压缩的 JSONL）。

    DSH 事件类型包括 user/message、assistant/message、tool/result 等；
    提取文本、思考、工具调用等块，与 claude/codex 输出格式一致。
    """
    raw = _decompress_zstd(path)
    messages: list[dict[str, Any]] = []
    session_id = path.parent.name
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        event_type = record.get("type")
        data = record.get("data") or record.get("payload") or {}
        if not isinstance(data, dict):
            continue
        if event_type == "user/message":
            content = data.get("content")
            source = data.get("source") or {}
            if isinstance(source, dict) and source.get("kind") not in (None, "user"):
                continue
            if isinstance(content, str):
                messages.append(_message("user", "text", content, record.get("timestamp") or record.get("seq"), session_id, str(path)))
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        messages.append(_message("user", "text", block.get("text"), record.get("timestamp") or record.get("seq"), session_id, str(path)))
        elif event_type == "assistant/message":
            message = data.get("message") or data
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    block_type = block.get("type")
                    if block_type == "text":
                        messages.append(_message("assistant", "text", block.get("text"), record.get("timestamp") or record.get("seq"), session_id, str(path)))
                    elif block_type == "thinking":
                        messages.append(_message("assistant", "thinking", block.get("thinking"), record.get("timestamp") or record.get("seq"), session_id, str(path)))
                    elif block_type == "tool_use":
                        messages.append(_message("assistant", "tool_use", json.dumps({"name": block.get("name"), "input": block.get("input")}, ensure_ascii=False, separators=(",", ":")), record.get("timestamp") or record.get("seq"), session_id, str(path)))
                    elif block_type == "tool_result":
                        output = block.get("content")
                        if isinstance(output, list):
                            output = chr(10).join(item.get("text", "") for item in output if isinstance(item, dict) and item.get("type") == "text")
                        messages.append(_message("tool", "tool_result", str(output), record.get("timestamp") or record.get("seq"), session_id, str(path)))
    return messages


_SYSTEM_CONTEXT_MARKERS = (
    "<INSTRUCTIONS>",
    "<environment_context>",
    "<permissions instructions>",
    "AGENTS.md instructions",
    "<user_messages>",
)


def _looks_injected_context(text: str) -> bool:
    """过滤 codex 注入的 AGENTS.md / 环境上下文，仅保留真实用户输入。"""
    stripped = text.strip()
    if not stripped:
        return True
    if any(marker in stripped for marker in _SYSTEM_CONTEXT_MARKERS):
        return True
    head = stripped[:80]
    if head.startswith("# AGENTS.md") or head.startswith("<"):
        return True
    return False


def _message(
    role: str,
    kind: str,
    text: Any,
    timestamp: Any,
    session_id: str,
    path: str,
    call_id: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "role": role,
        "kind": kind,
        "text": "" if text is None else str(text),
        "timestamp": timestamp,
        "session_id": session_id,
    }
    if call_id:
        result["call_id"] = call_id
    return result