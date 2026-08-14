import json
import shutil
import tempfile
import unittest
from pathlib import Path

from meeting_room.session_records import SessionRecordError, lookup_session


class SessionRecordsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=str(Path(__file__).resolve().parent), prefix="session-test-"))

    def tearDown(self):
        shutil.rmtree(str(self.root), ignore_errors=True)

    def _write(self, rel: str, records) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def test_claude_lookup_parses_text_thinking_and_tool_blocks(self):
        chat_id = "sessclaude1234567890abcdef12345678"
        self._write(
            f"encoded/dir/{chat_id}.jsonl",
            [
                {"type": "user", "timestamp": "2026-08-13T10:00:00Z",
                 "message": {"role": "user", "content": [{"type": "text", "text": "你好"}]}},
                {"type": "assistant", "timestamp": "2026-08-13T10:00:05Z",
                 "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "思考中"}]}},
                {"type": "assistant", "timestamp": "2026-08-13T10:00:06Z",
                 "message": {"role": "assistant", "content": [
                     {"type": "text", "text": "好的"},
                     {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}},
                 ]}},
                {"type": "assistant", "timestamp": "2026-08-13T10:00:07Z",
                 "message": {"role": "assistant", "content": [
                     {"type": "tool_result", "content": [{"type": "text", "text": "file.txt"}]}
                 ]}},
            ],
        )
        messages = lookup_session(chat_id, engine="claude", claude_projects_dir=str(self.root))
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "assistant", "assistant", "tool"])
        self.assertEqual([m["kind"] for m in messages], ["text", "thinking", "text", "tool_use", "tool_result"])
        joined = " ".join(m["text"] for m in messages)
        self.assertIn("你好", joined)
        self.assertIn("思考中", joined)
        self.assertIn('"name":"Bash"', joined)
        self.assertIn("file.txt", joined)

    def test_claude_string_content_and_missing_session(self):
        chat_id = "plaintext-session-0001"
        self._write(
            f"{chat_id}.jsonl",
            [{"type": "user", "timestamp": "t", "message": {"role": "user", "content": "直接字符串"}}],
        )
        messages = lookup_session(chat_id, engine="claude", claude_projects_dir=str(self.root))
        self.assertEqual(messages[0]["text"], "直接字符串")
        with self.assertRaises(SessionRecordError):
            lookup_session("missing-session-0001", engine="claude", claude_projects_dir=str(self.root))

    def test_codex_lookup_filters_injected_context(self):
        chat_id = "seat-codex-01"
        self._write(
            f"2026/08/rollout-x-{chat_id}.jsonl",
            [
                {"type": "session_meta", "payload": {"foo": "bar"}},
                {"type": "response_item", "timestamp": "2026-08-13T10:00:00Z",
                 "payload": {"type": "message", "role": "user", "content": [
                     {"type": "input_text", "text": "真实用户输入"},
                     {"type": "input_text", "text": "<environment_context>\npath: /repo"},
                     {"type": "input_text", "text": "# AGENTS.md\n规则"},
                 ]}},
                {"type": "response_item", "timestamp": "2026-08-13T10:00:01Z",
                 "payload": {"type": "message", "role": "assistant",
                             "content": [{"type": "output_text", "text": "我来处理"}]}},
                {"type": "response_item", "timestamp": "2026-08-13T10:00:02Z",
                 "payload": {"type": "message", "role": "assistant",
                             "content": [{"type": "function_call", "name": "shell", "arguments": "ls", "call_id": "call1"}]}},
                {"type": "response_item", "timestamp": "2026-08-13T10:00:03Z",
                 "payload": {"type": "message", "role": "assistant",
                             "content": [{"type": "function_call_output", "output": "out.txt", "call_id": "call1"}]}},
            ],
        )
        messages = lookup_session(chat_id, engine="codex", codex_sessions_dir=str(self.root))
        self.assertEqual([m["text"] for m in messages if m["role"] == "user"], ["真实用户输入"])
        joined = " ".join(m["text"] for m in messages)
        self.assertNotIn("AGENTS.md", joined)
        self.assertNotIn("environment_context", joined)
        self.assertIn("我来处理", joined)
        self.assertIn("shell", joined)
        self.assertIn("tool_result", [m["kind"] for m in messages])

    def test_codex_missing_and_unsupported_engine(self):
        with self.assertRaises(SessionRecordError):
            lookup_session("missing-codex-01", engine="codex", codex_sessions_dir=str(self.root))
        with self.assertRaises(SessionRecordError):
            lookup_session("x", engine="copilot", codex_sessions_dir=str(self.root))


if __name__ == "__main__":
    unittest.main()