import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from meeting_room import session_records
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

    def test_dsh_lookup_finds_session_by_id(self):
        session_id = "session-dsh-test-uuid-001"
        session_dir = self.root / "workspace-slug" / session_id
        session_dir.mkdir(parents=True)
        zstd_path = session_dir / "session.jsonl.zstd"
        records = [
            json.dumps({"type": "user/message", "seq": 1, "data": {"content": [{"type": "text", "text": "你好"}], "source": {"kind": "user"}}}),
            json.dumps({"type": "assistant/message", "seq": 2, "data": {"message": {"content": [{"type": "text", "text": "我来处理"}]}}}),
            json.dumps({"type": "assistant/message", "seq": 3, "data": {"message": {"content": [{"type": "thinking", "thinking": "思考中"}]}}}),
        ]
        raw_jsonl = ("\n".join(records) + "\n").encode("utf-8")
        with patch.object(session_records, "_decompress_zstd", return_value=raw_jsonl):
            zstd_path.write_bytes(b"fake-zstd")
            messages = lookup_session(session_id, engine="dsh", dsh_sessions_dir=str(self.root))
        self.assertEqual(len(messages), 3)
        self.assertEqual(messages[0]["role"], "user")
        self.assertEqual(messages[0]["text"], "你好")
        self.assertEqual(messages[1]["role"], "assistant")
        self.assertEqual(messages[1]["text"], "我来处理")
        self.assertEqual(messages[2]["kind"], "thinking")
        self.assertEqual(messages[2]["text"], "思考中")

    def test_dsh_lookup_finds_by_bare_uuid(self):
        uuid_part = "abc123de-0000-1111-2222-333344445555"
        session_dir = self.root / "workspace" / f"session-{uuid_part}"
        session_dir.mkdir(parents=True)
        (session_dir / "session.jsonl.zstd").write_bytes(b"fake")
        found = session_records._find_dsh_session(self.root, uuid_part)
        self.assertIsNotNone(found)
        self.assertEqual(found.parent.name, f"session-{uuid_part}")

    def test_dsh_missing_session_raises(self):
        with self.assertRaises(SessionRecordError):
            lookup_session("missing-dsh-001", engine="dsh", dsh_sessions_dir=str(self.root))

    def test_dsh_unsupported_engine(self):
        with self.assertRaises(SessionRecordError):
            lookup_session("x", engine="copilot", dsh_sessions_dir=str(self.root))


if __name__ == "__main__":
    unittest.main()
