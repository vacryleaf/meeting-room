import shutil
import tempfile
import types
import unittest
from pathlib import Path

from meeting_room.config import Config
from meeting_room.db import Database
from meeting_room.local_dispatch import LocalRoleDispatcher, build_local_offer_message, project_root_for_role
from meeting_room.service import MeetingRoomService
from tests.helpers import invite_and_join


class FakeStartup:
    def __init__(self, argv, env=None):
        self.argv = argv
        self.env = env or {}


class FakeRunner:
    """替代 LocalRoleRunner，只记录启动请求，不真正拉起子进程。"""

    def __init__(self):
        self.launched = []

    def run_issued(
        self, launch_config, *, prompt, chat_id, role_dir_text=None, executable_env=None, cwd=None, add_dirs=None
    ):
        self.launched.append(
            {
                "launch_config": launch_config,
                "prompt": prompt,
                "chat_id": chat_id,
                "role_dir_text": role_dir_text,
                "env": dict(executable_env or {}),
                "cwd": cwd,
                "add_dirs": add_dirs,
            }
        )
        invocation = FakeStartup(["claude", "-p"], executable_env or {})
        return {"session_id": chat_id or "fake-session-0001", "pid": 4242, "invocation": invocation}


class LocalDispatchTest(unittest.TestCase):
    def setUp(self):
        self.role_token = "kadm-local-cli-token"
        self.runner = FakeRunner()
        self.tmp_root = Path(tempfile.mkdtemp(dir=str(Path(__file__).resolve().parent), prefix="local-dispatch-"))
        self.role_dir = self.tmp_root / "knowledge_admin"
        self.role_dir.mkdir()
        (self.role_dir / "SKILL.md").write_text("# 知识库管理员\n审查并维护正式知识库。", encoding="utf-8")

        self.service = MeetingRoomService(
            Config(
                db_path=":memory:",
                dispatcher_token="dispatch",
                role_tokens={"knowledge_admin": self.role_token},
                role_definitions={
                    "knowledge_admin": {
                        "token": self.role_token,
                        "capabilities": ["knowledge_admin"],
                        "concurrency_limit": 1,
                    }
                },
                session_dispatch_required=True,
                local_launch_enabled=True,
            ),
            database=Database(":memory:"),
        )
        self.service.local_dispatcher.runner = self.runner
        config = self.service.create_launch_config(
            {"name": "claude-main", "launch_method": "claude", "model": "deepseek-v4-flash[1M]"}, "cfg-init"
        ).body["launch_config"]
        self.launch_config_id = config["launch_config_id"]
        self.service.register_role(
            "knowledge_admin",
            self.role_token,
            ["knowledge_admin"],
            1,
            role_dir=str(self.role_dir),
            launch_config_id=self.launch_config_id,
        )

    def tearDown(self):
        self.service.close()
        shutil.rmtree(str(self.tmp_root), ignore_errors=True)

    def _task_in_room(self, prefix: str = "lk", prompt: str = "描述 fqz 项目是做什么的") -> str:
        room_id = self.service.create_room({"name": "local-dispatch"}, f"{prefix}-room").body["room"]["room_id"]
        invite_and_join(self.service, room_id, "knowledge_admin", self.role_token, prefix=prefix)
        task = self.service.create_task(
            room_id,
            {"payload": {"prompt": prompt}, "capabilities": ["knowledge_admin"]},
            f"{prefix}-task",
            idempotency_key=f"{prefix}-task-key",
        ).body["task"]
        return task["task_id"]

    def test_service_launches_local_cli_and_completes_lease_cycle(self):
        task_id = self._task_in_room()
        self.assertEqual(self.service.dispatch_once(), 1)

        self.assertEqual(len(self.runner.launched), 1)
        record = self.runner.launched[0]
        self.assertEqual(record["launch_config"].launch_config_id, self.launch_config_id)
        self.assertEqual(record["env"]["MEETING_ROOM_ROLE_TOKEN"], self.role_token)
        self.assertEqual(record["env"]["MEETING_ROOM_ROLE_ID"], "knowledge_admin")
        self.assertEqual(record["role_dir_text"], "# 知识库管理员\n审查并维护正式知识库。")
        self.assertIsNone(record["cwd"])
        self.assertIsNone(record["add_dirs"])
        prompt = record["prompt"]
        self.assertIn(task_id, prompt)
        self.assertIn("描述 fqz 项目是做什么的", prompt)
        self.assertIn("MEETING_ROOM_ROLE_TOKEN", prompt)
        self.assertIn("/accept", prompt)
        self.assertIn("/result", prompt)
        self.assertNotIn(self.role_token, prompt)

        current = self.service.repo.get_task(task_id)
        self.assertEqual(current.state, "ASSIGNED")
        with self.service.db.read() as conn:
            outbox = conn.execute("SELECT status FROM outbox WHERE aggregate_id=?", (task_id,)).fetchone()
        self.assertEqual(outbox["status"], "DELIVERED")
        with self.service.db.read() as conn:
            events = conn.execute("SELECT event_type FROM events WHERE event_type='LOCAL_SESSION_LAUNCHED'").fetchall()
        self.assertEqual(len(events), 1)

        accepted = self.service.accept_task(
            task_id, "accept", role_id="knowledge_admin", role_token=self.role_token, idempotency_key="lk-accept"
        )
        self.assertEqual(accepted.body["task"]["state"], "RUNNING")
        completed = self.service.submit_result(
            task_id,
            {"status": "SUCCEEDED", "result": {"summary": "fqz 是反欺诈/风控工程群"}},
            "result",
            role_id="knowledge_admin",
            role_token=self.role_token,
            idempotency_key="lk-result",
        )
        self.assertEqual(completed.body["task"]["state"], "SUCCEEDED")

    def test_launch_reuses_task_conversation_id_and_session_key(self):
        task_id = self._task_in_room(prefix="conv")
        with self.service.db.transaction() as conn:
            conn.execute("UPDATE tasks SET conversation_id=? WHERE task_id=?", ("conv-local-001", task_id))
        self.service.dispatch_once()
        record = self.runner.launched[0]
        self.assertEqual(record["chat_id"], "conv-local-001")
        dispatched = self.service.repo.get_task(task_id)
        self.assertEqual(dispatched.session_id, "conv-local-001")

    def test_project_role_launch_gets_cwd_and_add_dir(self):
        proj_root = self.tmp_root / "fqz"
        skill_dir = proj_root / ".role" / "researcher"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# fqz 项目研究员", encoding="utf-8")
        proj_token = "fqz-researcher-token"
        self.service.config.role_tokens["fqz_researcher"] = proj_token
        self.service.register_role(
            "fqz_researcher",
            proj_token,
            ["fqz:researcher"],
            1,
            role_dir=str(skill_dir),
            launch_config_id=self.launch_config_id,
        )
        room_id = self.service.create_room({}, "pr-room").body["room"]["room_id"]
        invite_and_join(self.service, room_id, "fqz_researcher", proj_token, prefix="pr")
        task = self.service.create_task(
            room_id,
            {"payload": {"prompt": "调研 fqz"}, "capabilities": ["fqz:researcher"]},
            "pr-task",
            idempotency_key="pr-task-key",
        ).body["task"]
        self.assertEqual(self.service.dispatch_once(), 1)
        record = self.runner.launched[0]
        self.assertEqual(record["role_dir_text"], "# fqz 项目研究员")
        self.assertEqual(record["cwd"], str(proj_root))
        self.assertEqual(record["add_dirs"], [str(proj_root)])

    def test_local_dispatch_without_plaintext_token_is_not_configured(self):
        service = MeetingRoomService(
            Config(db_path=":memory:", dispatcher_token="dispatch"),
            database=Database(":memory:"),
        )
        try:
            room_id = service.create_room({}, "nt-room").body["room"]["room_id"]
            with self.assertRaises(Exception) as ctx:
                service.create_task(room_id, {"payload": {"prompt": "x"}}, "nt-task", idempotency_key="nt-key")
            self.assertIn("session dispatch is not configured", str(ctx.exception))
            self.assertEqual(service.ready()["reason"], "session_dispatch_not_configured")
        finally:
            service.close()

    def test_local_dispatch_fails_outbox_when_role_has_no_launch_config(self):
        launcher_token = "nolaunch-token"
        self.service.config.role_tokens = {"knowledge_admin": self.role_token, "nolaunch": launcher_token}
        self.service.register_role("nolaunch", launcher_token, ["knowledge_admin"], 1)
        room_id = self.service.create_room({}, "nc-room").body["room"]["room_id"]
        invite_and_join(self.service, room_id, "nolaunch", launcher_token, prefix="nc")
        task = self.service.create_task(
            room_id,
            {"payload": {"prompt": "x"}, "capabilities": ["knowledge_admin"]},
            "nc-task",
            idempotency_key="nc-task-key",
        ).body["task"]
        self.assertEqual(self.service.dispatch_once(), 1)
        self.assertEqual(len(self.runner.launched), 0)
        with self.service.db.read() as conn:
            outbox = conn.execute("SELECT * FROM outbox WHERE aggregate_id=?", (task["task_id"],)).fetchone()
            events = conn.execute("SELECT event_type FROM events WHERE event_type='SESSION_DISPATCH_FAILED'").fetchall()
        # 投递失败进入延迟重试：回到 PENDING 并延后 available_at，记录错误
        self.assertEqual(outbox["status"], "PENDING")
        self.assertIn("has no launch_config", outbox["last_error"])
        self.assertGreater(outbox["available_at"], outbox["updated_at"])
        self.assertEqual(len(events), 1)

    def test_invite_local_only_role_skips_room_invitation_outbox(self):
        room_id = self.service.create_room({}, "ir-room").body["room"]["room_id"]
        self.service.invite_room_members(
            room_id,
            {"role_ids": ["knowledge_admin"], "context": {"source": "test"}},
            "ir-invite-request",
            idempotency_key="ir-invite-key",
        )
        with self.service.db.read() as conn:
            outboxes = conn.execute("SELECT * FROM outbox WHERE kind='ROOM_INVITATION'").fetchall()
        self.assertEqual(len(outboxes), 0)
        self.service.dispatch_session_once()
        with self.service.db.read() as conn:
            failed = conn.execute("SELECT event_type FROM events WHERE event_type='SESSION_DISPATCH_FAILED'").fetchall()
        self.assertEqual(len(failed), 0)


class LocalDispatchMessageTest(unittest.TestCase):
    def test_offer_message_carries_ids_and_uses_env_token_placeholder(self):
        config = Config()
        message = build_local_offer_message(
            "knowledge_admin",
            {"task_id": "task_abc", "payload": {"prompt": "调研"}},
            {"lease_id": "lease_xyz"},
            {"room_id": "room_1"},
            config,
        )
        self.assertIn("task_abc", message)
        self.assertIn("lease_xyz", message)
        self.assertIn("MEETING_ROOM_ROLE_TOKEN", message)
        self.assertIn("/v1/adapter/tasks/task_abc/accept", message)
        self.assertIn("/v1/adapter/tasks/task_abc/result", message)

    def test_dispatcher_can_dispatch_requires_plaintext_token(self):
        launcher = LocalRoleDispatcher(Config())
        self.assertFalse(launcher.can_dispatch("knowledge_admin"))
        self.assertFalse(launcher.is_configured())
        launcher = LocalRoleDispatcher(Config(role_tokens={"knowledge_admin": "x"}))
        self.assertTrue(launcher.is_configured())
        self.assertTrue(launcher.can_dispatch("knowledge_admin"))
        self.assertFalse(launcher.can_dispatch("main"))

    def test_name_only_auth_dispatch_and_accept_without_token(self):
        launcher = LocalRoleDispatcher(Config(role_auth_by_name=True))
        self.assertTrue(launcher.is_configured())
        self.assertTrue(launcher.can_dispatch("knowledge_admin"))
        self.assertTrue(launcher.can_dispatch("main"))

        service = MeetingRoomService(
            Config(
                db_path=":memory:",
                dispatcher_token="dispatch",
                role_tokens={},
                role_auth_by_name=True,
                local_launch_enabled=True,
            ),
            database=Database(":memory:"),
        )
        try:
            service.register_role("name_role", "irrelevant", ["work"], 1)
            room_id = service.create_room({}, "no-room").body["room"]["room_id"]
            invite_and_join(service, room_id, "name_role", None, prefix="no")
            task = service.create_task(
                room_id,
                {"payload": {"prompt": "x"}, "capabilities": ["work"]},
                "no-task",
                idempotency_key="no-task-key",
            ).body["task"]
            service.dispatch_once()
            accepted = service.accept_task(
                task["task_id"], "no-accept", role_id="name_role", role_token=None, idempotency_key="no-accept"
            )
            self.assertEqual(accepted.body["task"]["state"], "RUNNING")
            completed = service.submit_result(
                task["task_id"],
                {"status": "SUCCEEDED", "result": {"summary": "ok"}},
                "no-result",
                role_id="name_role",
                role_token=None,
                idempotency_key="no-result",
            )
            self.assertEqual(completed.body["task"]["state"], "SUCCEEDED")
        finally:
            service.close()


class ProjectRootTest(unittest.TestCase):
    def test_project_role_derives_workspace_root(self):
        home = str(Path.home())
        self.assertEqual(project_root_for_role(f"{home}/workspace/fqz/.role/researcher"), f"{home}/workspace/fqz")
        self.assertEqual(project_root_for_role(f"{home}/workspace/gb/.role/developer"), f"{home}/workspace/gb")
        self.assertEqual(project_root_for_role(f"{home}/workspace/xhs/.role/xhs"), f"{home}/workspace/xhs")

    def test_global_role_returns_none(self):
        home = str(Path.home())
        self.assertIsNone(project_root_for_role(f"{home}/.role/researcher"))
        self.assertIsNone(project_root_for_role(f"{home}/.role/dispatcher"))

    def test_missing_or_empty_role_dir_returns_none(self):
        self.assertIsNone(project_root_for_role(None))


def test_invite_local_only_role_skips_room_invitation_outbox(self):
        room_id = self.service.create_room({}, "ir-room").body["room"]["room_id"]
        self.service.invite_room_members(
            room_id,
            {"role_ids": ["knowledge_admin"], "context": {"source": "test"}},
            "ir-invite-request",
            idempotency_key="ir-invite-key",
        )
        with self.service.db.read() as conn:
            outboxes = conn.execute("SELECT * FROM outbox WHERE kind='ROOM_INVITATION'").fetchall()
        self.assertEqual(len(outboxes), 0)
        self.service.dispatch_session_once()
        with self.service.db.read() as conn:
            failed = conn.execute("SELECT event_type FROM events WHERE event_type='SESSION_DISPATCH_FAILED'").fetchall()
        self.assertEqual(len(failed), 0)


if __name__ == "__main__":
    unittest.main()