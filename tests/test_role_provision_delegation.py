import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from meeting_room.config import Config
from meeting_room.db import Database
from meeting_room.service import MeetingRoomService


class FakeStartup:
    def __init__(self, argv, env=None):
        self.argv = argv
        self.env = env or {}


class FakeProcess:
    """替代 subprocess.Popen 供 wait_capture 消费。"""

    def __init__(self, returncode, stdout, stderr=""):
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    def communicate(self, input=None, timeout=None):
        return self._stdout, self._stderr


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


class RoleProvisionDelegationTest(unittest.TestCase):
    def setUp(self):
        self.tmp_root = Path(tempfile.mkdtemp(dir=str(Path(__file__).resolve().parent), prefix="role-provision-"))
        self.home_patch = mock.patch("pathlib.Path.home", return_value=self.tmp_root)
        self.home_patch.start()
        self.addCleanup(self.home_patch.stop)

        self.service = MeetingRoomService(
            Config(
                db_path=":memory:",
                dispatcher_token="dispatch-token",
                role_tokens={},
                role_auth_by_name=True,
                local_launch_enabled=True,
                session_dispatch_required=True,
            ),
            database=Database(":memory:"),
        )
        self.runner = FakeRunner()
        self.service.local_dispatcher.runner = self.runner
        self.launch_config_id = self.service.create_launch_config(
            {"name": "claude-main", "launch_method": "claude", "model": "deepseek-v4-flash[1M]"}, "cfg-init"
        ).body["launch_config"]["launch_config_id"]

        self.ws = self.tmp_root / "workspace" / "fqz"
        self.dispatcher_dir = self.ws / ".role" / "dispatcher"
        self.dispatcher_dir.mkdir(parents=True)
        (self.dispatcher_dir / "SKILL.md").write_text("# fqz 话事人\n路由项目内任务到合适角色。", encoding="utf-8")
        self.service.register_role(
            "fqz_dispatcher", "fqz-dispatch-token", ["fqz:dispatcher"], 1,
            role_dir=str(self.dispatcher_dir), launch_config_id=self.launch_config_id,
        )
        self.room_id = self.service.create_room({}, "dp-room").body["room"]["room_id"]

    def tearDown(self):
        self.service.close()
        shutil.rmtree(str(self.tmp_root), ignore_errors=True)

    def _task(self, caps, *, prompt="do it", prefix="tp"):
        task = self.service.create_task(
            self.room_id,
            {"payload": {"prompt": prompt}, "capabilities": caps},
            f"{prefix}-task",
            idempotency_key=f"{prefix}-task-key",
        ).body["task"]
        return task["task_id"]

    def _provision_outbox(self, conn):
        return conn.execute("SELECT * FROM outbox WHERE kind='ROLE_PROVISION'").fetchone()

    def _outbox_item(self, row):
        return {
            "outbox_id": row["outbox_id"],
            "kind": row["kind"],
            "room_id": row["room_id"],
            "target_role_id": row["target_role_id"],
            "aggregate_id": row["aggregate_id"],
            "payload": json.loads(row["payload_json"]),
        }

    def test_delegates_to_project_dispatcher_and_waits(self):
        task_id = self._task(["fqz:qa"])
        self.assertEqual(self.service.dispatch_once(), 0)

        self.assertEqual(len(self.runner.launched), 1)
        record = self.runner.launched[0]
        self.assertIn("/v1/roles", record["prompt"])
        self.assertIn("fqz:qa", record["prompt"])
        self.assertIn("fqz_qa", record["prompt"])
        self.assertIn(str(self.ws / ".role" / "qa"), record["prompt"])
        self.assertIn("MEETING_ROOM_DISPATCHER_TOKEN", record["prompt"])
        self.assertEqual(record["env"]["MEETING_ROOM_DISPATCHER_TOKEN"], "dispatch-token")
        self.assertEqual(record["env"]["MEETING_ROOM_ROLE_ID"], "fqz_dispatcher")
        self.assertEqual(record["cwd"], str(self.ws))
        self.assertEqual(record["add_dirs"], [str(self.ws)])
        self.assertEqual(record["role_dir_text"], "# fqz 话事人\n路由项目内任务到合适角色。")

        # 委托 in-flight：目标角色尚未创建，原任务保持 READY 等待
        with self.service.db.read() as conn:
            self.assertIsNotNone(self._provision_outbox(conn))
            outbox = self._provision_outbox(conn)
            self.assertIn(outbox["status"], {"PENDING", "PROCESSING"})
        with self.assertRaises(Exception):
            self.service.repo.get_role("fqz_qa")
        current = self.service.repo.get_task(task_id)
        self.assertEqual(current.state, "READY")

    def test_delegation_is_deduplicated_while_in_flight(self):
        self._task(["fqz:qa"], prefix="dp1")
        self.assertEqual(self.service.dispatch_once(), 0)
        self._task(["fqz:qa"], prefix="dp2")
        self.assertEqual(self.service.dispatch_once(), 0)
        with self.service.db.read() as conn:
            rows = self._provision_outbox(conn)
        self.assertIsNotNone(rows)
        with self.service.db.read() as conn:
            count = conn.execute("SELECT COUNT(*) c FROM outbox WHERE kind='ROLE_PROVISION'").fetchone()["c"]
        self.assertEqual(count, 1)
        self.assertEqual(len(self.runner.launched), 1)

    def test_queue_not_blocked_while_waiting(self):
        """"委托在途时最早 READY 任务不应阻塞其后可派发任务。"""
        self.service.register_role(
            "fqz_researcher", "fqz-researcher-token", ["fqz:researcher"], 1,
            role_dir=str(self.ws / ".role" / "researcher"), launch_config_id=self.launch_config_id,
        )
        import tests.helpers as helpers
        helpers.invite_and_join(self.service, self.room_id, "fqz_researcher", "fqz-researcher-token", prefix="rs")
        gap_task_id = self._task(["fqz:qa"], prefix="gap")
        assignable_task_id = self._task(["fqz:researcher"], prompt="调研 fqz", prefix="res")
        self.assertEqual(self.service.dispatch_once(), 1)
        self.assertEqual(self.service.repo.get_task(assignable_task_id).state, "ASSIGNED")
        self.assertEqual(self.service.repo.get_task(gap_task_id).state, "READY")

    def test_provision_success_registers_role_and_dispatches(self):
        task_id = self._task(["fqz:qa"])
        self.assertEqual(self.service.dispatch_once(), 0)
        with self.service.db.read() as conn:
            item = self._outbox_item(self._provision_outbox(conn))
        result = {"session_id": "prov-0001", "pid": 4242, "process": FakeProcess(0, "STATUS: SUCCEEDED\n已创建契约并注册成功")}
        self.service._finalize_role_provision_after_exit(item, "fqz_dispatcher", result)

        role = self.service.repo.get_role("fqz_qa")
        self.assertEqual(list(role.capabilities), ["fqz:qa"])
        self.assertEqual(role.role_dir, str(self.ws / ".role" / "qa"))
        self.assertEqual(role.launch_config_id, self.launch_config_id)
        member = self.service.repo.get_room_member(self.room_id, "fqz_qa")
        self.assertEqual(member.status, "JOINED")
        with self.service.db.read() as conn:
            delivered = self._provision_outbox(conn)
        self.assertEqual(delivered["status"], "DELIVERED")
        with self.service.db.read() as conn:
            events = conn.execute("SELECT event_type FROM events WHERE event_type='ROLE_PROVISION_SUCCEEDED'").fetchall()
        self.assertEqual(len(events), 1)

        self.assertEqual(self.service.dispatch_once(), 1)
        self.assertEqual(self.service.repo.get_task(task_id).state, "ASSIGNED")
        self.assertEqual(len(self.runner.launched), 2)
        with self.service.db.read() as conn:
            offer = conn.execute("SELECT * FROM outbox WHERE kind='TASK_OFFER'").fetchone()
        self.assertIsNotNone(offer)

    def test_provision_failure_fails_covered_tasks(self):
        task_id = self._task(["fqz:qa"])
        self.assertEqual(self.service.dispatch_once(), 0)
        with self.service.db.read() as conn:
            item = self._outbox_item(self._provision_outbox(conn))
        result = {"session_id": "prov-0002", "pid": 4242, "process": FakeProcess(0, "STATUS: FAILED\n写契约时出错")}
        self.service._finalize_role_provision_after_exit(item, "fqz_dispatcher", result)

        with self.assertRaises(Exception):
            self.service.repo.get_role("fqz_qa")
        current = self.service.repo.get_task(task_id)
        self.assertEqual(current.state, "FAILED")
        self.assertEqual(current.error["code"], "role_provision_failed")
        with self.service.db.read() as conn:
            delivered = self._provision_outbox(conn)
        self.assertEqual(delivered["status"], "DELIVERED")
        with self.service.db.read() as conn:
            failed_events = conn.execute("SELECT event_type FROM events WHERE event_type='ROLE_PROVISION_FAILED'").fetchall()
        self.assertEqual(len(failed_events), 1)

    def test_recovery_does_not_reclaim_inflight_provision(self):
        """"PROCESSING 中的委托 outbox 不应被 claim 回收抢回 PENDING，避免重复拉起。"""
        self._task(["fqz:qa"])
        self.assertEqual(self.service.dispatch_once(), 0)
        with self.service.db.transaction() as conn:
            conn.execute(
                "UPDATE outbox SET status='PROCESSING', claimed_at=0.0, updated_at=0.0 WHERE kind='ROLE_PROVISION'"
            )
        result = self.service.recover_once()
        self.assertEqual(result["outbox"], 0)
        with self.service.db.read() as conn:
            row = conn.execute("SELECT status FROM outbox WHERE kind='ROLE_PROVISION'").fetchone()
        self.assertEqual(row["status"], "PROCESSING")
        items = self.service.repo.claim_outbox_for_role("fqz_dispatcher", 32, 12345.0, 30.0)
        self.assertEqual(items, [])
        with self.service.db.read() as conn:
            row = conn.execute("SELECT status FROM outbox WHERE kind='ROLE_PROVISION'").fetchone()
        self.assertEqual(row["status"], "PROCESSING")

    def test_stale_provision_times_out_and_fails_tasks(self):
        task_id = self._task(["fqz:qa"])
        self.assertEqual(self.service.dispatch_once(), 0)
        with self.service.db.transaction() as conn:
            conn.execute("UPDATE outbox SET created_at=?, updated_at=? WHERE kind='ROLE_PROVISION'", (1.0, 1.0))
        result = self.service.recover_once()
        self.assertEqual(result["provisions"], 1)
        self.assertEqual(self.service.repo.get_task(task_id).state, "FAILED")
        with self.service.db.read() as conn:
            delivered = self._provision_outbox(conn)
        self.assertEqual(delivered["status"], "DELIVERED")


class FallbackProvisionNoDispatcherTest(unittest.TestCase):
    def test_direct_provision_when_no_project_dispatcher(self):
        """无 fqz_dispatcher 时回退到直接开通（保持旧行为）。"""
        service = MeetingRoomService(
            Config(
                db_path=":memory:",
                dispatcher_token="dispatch",
                role_tokens={},
                role_auth_by_name=True,
                local_launch_enabled=True,
                session_dispatch_required=True,
            ),
            database=Database(":memory:"),
        )
        try:
            runner = FakeRunner()
            service.local_dispatcher.runner = runner
            service.create_launch_config(
                {"name": "claude-main", "launch_method": "claude", "model": "deepseek-v4-flash[1M]"}, "cfg-init"
            )
            room_id = service.create_room({}, "fb-room").body["room"]["room_id"]
            task = service.create_task(
                room_id, {"payload": {"prompt": "x"}, "capabilities": ["fqz:qa"]}, "fb-task", idempotency_key="fb-task-key"
            ).body["task"]
            self.assertEqual(service.dispatch_once(), 1)
            role = service.repo.get_role("fqz_qa")
            self.assertEqual(list(role.capabilities), ["fqz:qa"])
            self.assertIsNone(role.role_dir)
            self.assertEqual(service.repo.get_task(task["task_id"]).state, "ASSIGNED")
        finally:
            service.close()


if __name__ == "__main__":
    unittest.main()