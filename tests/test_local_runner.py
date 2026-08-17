import unittest
import uuid

from meeting_room.local_runner import LaunchError, LocalRoleRunner, build_invocation
from meeting_room.models import LaunchConfig


def config(**overrides) -> LaunchConfig:
    values = dict(
        launch_config_id="launch_test",
        name="test",
        launch_method="claude",
        model=None,
        base_url=None,
        api_key=None,
        thinking_effort=None,
        extra_args=(),
        is_default=True,
        enabled=True,
        description=None,
        created_at=0.0,
        updated_at=0.0,
    )
    values.update(overrides)
    return LaunchConfig(**values)


class LocalRunnerTest(unittest.TestCase):
    def test_claude_sanitizes_non_uuid_session_id(self):
        cfg = config(launch_method="claude", model="m-1")
        invocation = build_invocation(cfg, session_id="chat-local-001", prompt="p")
        session_id = invocation.argv[invocation.argv.index("--session-id") + 1]
        uuid.UUID(session_id)

    def test_claude_argv_and_env(self):
        cfg = config(
            launch_method="claude",
            model="m-1",
            thinking_effort="max",
            base_url="https://ai.example.com",
            api_key="sk-key1234",
            extra_args=("--verbose",),
        )
        invocation = build_invocation(cfg, session_id="3f247d2c-9d73-4bd6-87b4-cf1b3d2a0e01", prompt="你好", role_dir_text="你是角色")
        self.assertEqual(invocation.argv[0], "claude")
        self.assertIn("-p", invocation.argv)
        self.assertEqual(
            invocation.argv[invocation.argv.index("--session-id") + 1],
            "3f247d2c-9d73-4bd6-87b4-cf1b3d2a0e01",
        )
        self.assertEqual(invocation.argv[invocation.argv.index("--model") + 1], "m-1")
        self.assertEqual(invocation.argv[invocation.argv.index("--effort") + 1], "max")
        self.assertIn("--verbose", invocation.argv)
        self.assertIn("--append-system-prompt", invocation.argv)
        self.assertEqual(
            invocation.argv[invocation.argv.index("--append-system-prompt") + 1],
            "你是角色",
        )
        self.assertFalse(any(arg == "--setting" for arg in invocation.argv))
        self.assertEqual(invocation.stdin_prompt, "你好")
        self.assertNotIn("你好", invocation.argv)
        self.assertEqual(invocation.env.get("ANTHROPIC_BASE_URL"), "https://ai.example.com")
        self.assertEqual(invocation.env.get("ANTHROPIC_AUTH_TOKEN"), "sk-key1234")

    def test_claude_without_base_url_omits_settings_and_env(self):
        invocation = build_invocation(config(launch_method="claude"), session_id="s", prompt="p")
        self.assertNotIn("--setting", invocation.argv)
        self.assertNotIn("ANTHROPIC_BASE_URL", invocation.env)
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", invocation.env)
        self.assertEqual(invocation.stdin_prompt, "p")

    def test_claude_adds_deduped_add_dirs(self):
        fqz = "/Users/vacryleaf/workspace/fqz"
        gb = "/Users/vacryleaf/workspace/gb"
        cfg = config(launch_method="claude", extra_args=("--add-dir", fqz))
        invocation = build_invocation(cfg, prompt="p", add_dirs=[fqz, gb])
        dirs = [invocation.argv[i + 1] for i, a in enumerate(invocation.argv) if a == "--add-dir"]
        self.assertEqual(dirs, [fqz, gb])

    def test_claude_without_add_dirs_has_no_add_dir(self):
        invocation = build_invocation(config(launch_method="claude"), prompt="p")
        self.assertNotIn("--add-dir", invocation.argv)

    def test_codex_resume_with_session(self):
        cfg = config(
            launch_method="codex",
            model="gpt-5.6-luna",
            base_url="https://api.example.com",
            api_key="k-123",
        )
        invocation = build_invocation(cfg, session_id="sid-9", prompt="p", role_dir_text="你是角色")
        self.assertEqual(invocation.argv[:2], ["codex", "exec"])
        self.assertIn("resume", invocation.argv)
        self.assertEqual(invocation.argv[invocation.argv.index("resume") + 1], "sid-9")
        self.assertEqual(invocation.argv[invocation.argv.index("-m") + 1], "gpt-5.6-luna")
        self.assertIn("--system-prompt", invocation.argv)
        self.assertIn("p", invocation.argv)
        self.assertEqual(invocation.env.get("OPENAI_API_KEY"), "k-123")
        self.assertEqual(invocation.env.get("OPENAI_BASE_URL"), "https://api.example.com")
        self.assertEqual(invocation.env.get("CODEX_RESUME_NO_TIMELINE"), "1")

    def test_codex_without_session_starts_fresh_invocation(self):
        invocation = build_invocation(config(launch_method="codex"), prompt="p")
        self.assertEqual(invocation.argv[:2], ["codex", "exec"])
        self.assertNotIn("resume", invocation.argv)
        self.assertIn("p", invocation.argv)

    def test_build_preview_returns_session_and_argv(self):
        runner = LocalRoleRunner()
        preview = runner.build(config(launch_method="claude", model="m"), chat_id=None)
        self.assertTrue(preview["session_id"])
        self.assertTrue(preview["argv"])
        self.assertEqual(preview["method"], "claude")
        self.assertIn("env_keys", preview)

    def test_unsupported_method_raises(self):
        with self.assertRaises(LaunchError):
            build_invocation(config(launch_method="unknown"), prompt="p")

    def test_dsh_argv_and_env(self):
        cfg = config(
            launch_method="dsh",
            model="deepseek-v4-flash",
            base_url="https://ai.example.com",
            api_key="sk-dsh-key",
            extra_args=("--patch", "/tmp/overlay.yml"),
        )
        invocation = build_invocation(cfg, prompt="执行任务", role_dir_text="你是角色")
        self.assertEqual(invocation.argv[:3], ["dsh", "--profile", "headless"])
        self.assertIn("--patch", invocation.argv)
        self.assertEqual(invocation.argv[invocation.argv.index("--patch") + 1], "/tmp/overlay.yml")
        # prompt 是位置参数（最后一个 argv 元素），角色契约拼接在前面
        self.assertTrue(invocation.argv[-1].startswith("你是角色"))
        self.assertIn("执行任务", invocation.argv[-1])
        self.assertIsNone(invocation.stdin_prompt)
        self.assertEqual(invocation.env.get("DSH_API_KEY"), "sk-dsh-key")
        self.assertEqual(invocation.env.get("DSH_BASE_URL"), "https://ai.example.com")

    def test_dsh_without_api_key_or_base_url(self):
        invocation = build_invocation(config(launch_method="dsh"), prompt="hello")
        self.assertEqual(invocation.argv[:3], ["dsh", "--profile", "headless"])
        self.assertEqual(invocation.argv[-1], "hello")
        self.assertIsNone(invocation.stdin_prompt)
        self.assertNotIn("DSH_API_KEY", invocation.env)
        self.assertNotIn("DSH_BASE_URL", invocation.env)

    def test_dsh_build_preview(self):
        runner = LocalRoleRunner()
        preview = runner.build(config(launch_method="dsh", model="deepseek-v4-flash"), chat_id=None)
        self.assertEqual(preview["method"], "dsh")
        self.assertTrue(preview["session_id"])
        self.assertIn("dsh", preview["argv"])


if __name__ == "__main__":
    unittest.main()