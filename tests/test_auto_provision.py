import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from meeting_room.config import Config
from meeting_room.db import Database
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

    def run_issued(self, launch_config, *, prompt, chat_id, role_dir_text=None, executable_env=None, cwd=None, add_dirs=None):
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
        return {"session_id": chat_id or "fake-session-0001", "pid": 4242, "invocation": FakeStartup(["claude", "-p"])}


class AutoProvisionTest(unittest.TestCase):
    def setUp(self):
        self.tmp_root = Path(tempfile.mkdtemp(dir=str(Path(__file__).resolve().parent), prefix="auto-provision-"))
        self.service = MeetingRoomService(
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
        self.runner = FakeRunner()
        self.service.local_dispatcher.runner = self.runner
        cfg = self.service.create_launch_config(
            {"name": "claude-main", "launch_method": "claude", "model": "deepseek-v4-flash[1M]"}, "cfg-init"
        ).body["launch_config"]
        self.launch_config_id = cfg["launch_config_id"]

    def tearDown(self):
        self.service.close()
        shutil.rmtree(str(self.tmp_root), ignore_errors=True)

    def _room_with_task(self, caps, *, prompt="do it", room_prefix="apr"):
        room_id = self.service.create_room({}, f"{room_prefix}-room").body["room"]["room_id"]
        task = self.service.create_task(
            room_id,
            {"payload": {"prompt": prompt}, "capabilities": caps},
            f"{room_prefix}-task",
            idempotency_key=f"{room_prefix}-task-key",
        ).body["task"]
        return room_id, task["task_id"]

    def _outbox_states(self, task_id):
        with self.service.db.read() as conn:
            return [
                (row["kind"], row["status"])
                for row in conn.execute("SELECT kind,status FROM outbox WHERE aggregate_id=?", (task_id,)).fetchall()
            ]

    def test_creates_role_for_uncovered_capability_and_dispatches(self):
        room_id, task_id = self._room_with_task(["fqz:qa"])
        self.assertGreaterEqual(self.service.dispatch_once(), 1)

        role = self.service.repo.get_role("fqz_qa")
        self.assertEqual(list(role.capabilities), ["fqz:qa"])
        self.assertEqual(role.launch_config_id, self.launch_config_id)
        member = self.service.repo.get_room_member(room_id, "fqz_qa")
        self.assertEqual(member.status, "JOINED")
        task = self.service.repo.get_task(task_id)
        self.assertEqual(task.assigned_role_id, "fqz_qa")
        self.assertEqual(task.state, "ASSIGNED")
        self.assertIn(("TASK_OFFER", "DELIVERED"), self._outbox_states(task_id))
        self.assertTrue(self.runner.launched)
        with self.service.db.read() as conn:
            events = conn.execute("SELECT event_type FROM events WHERE event_type='ROLE_AUTO_PROVISIONED'").fetchall()
        self.assertEqual(len(events), 1)

    def test_does_not_create_when_existing_role_covers_capability(self):
        self.service.register_role("fqz_qa", "token", ["fqz:qa"], 1, launch_config_id=self.launch_config_id)
        room_id, task_id = self._room_with_task(["fqz:qa"])
        self.assertEqual(self.service.dispatch_once(), 0)
        roles = self.service.repo.list_roles()
        self.assertEqual([r.role_id for r in roles], ["fqz_qa"])
        with self.service.db.read() as conn:
            members = conn.execute("SELECT * FROM room_members WHERE room_id=?", (room_id,)).fetchall()
        self.assertEqual(len(members), 0)

    def test_does_not_create_when_matching_role_is_busy(self):
        self.service.register_role("fqz_x", "token", ["fqz:x"], 1, launch_config_id=self.launch_config_id)
        room_id = self.service.create_room({}, "busy-room").body["room"]["room_id"]
        invite_and_join(self.service, room_id, "fqz_x", None, prefix="bx")
        self.service.create_task(
            room_id, {"payload": {"prompt": "t1"}, "capabilities": ["fqz:x"]}, "busy-t1", idempotency_key="busy-t1-key"
        )
        self.assertGreaterEqual(self.service.dispatch_once(), 1)
        self.service.create_task(
            room_id, {"payload": {"prompt": "t2"}, "capabilities": ["fqz:x"]}, "busy-t2", idempotency_key="busy-t2-key"
        )
        before = len(self.service.repo.list_roles())
        self.assertEqual(self.service.dispatch_once(), 0)
        self.assertEqual(len(self.service.repo.list_roles()), before)

    def test_project_cap_binds_role_dir_and_cwd_when_role_dir_exists(self):
        with mock.patch("pathlib.Path.home", return_value=self.tmp_root):
            (self.tmp_root / "workspace" / "mvp" / ".role" / "arch").mkdir(parents=True)
            (self.tmp_root / "workspace" / "mvp" / ".role" / "arch" / "SKILL.md").write_text("# arch skill", encoding="utf-8")
            self._room_with_task(["mvp:arch"], room_prefix="mvp")
            self.assertGreaterEqual(self.service.dispatch_once(), 1)
        role = self.service.repo.get_role("mvp_arch")
        self.assertEqual(role.role_dir, str(self.tmp_root / "workspace" / "mvp" / ".role" / "arch"))
        record = self.runner.launched[0]
        self.assertEqual(record["role_dir_text"], "# arch skill")
        self.assertEqual(record["cwd"], str(self.tmp_root / "workspace" / "mvp"))
        self.assertEqual(record["add_dirs"], [str(self.tmp_root / "workspace" / "mvp")])

    def test_provision_is_idempotent(self):
        self._room_with_task(["fqz:mock"], room_prefix="ap1")
        self.assertGreaterEqual(self.service.dispatch_once(), 1)
        self.assertEqual(len(self.service.repo.list_roles()), 1)
        self._room_with_task(["fqz:mock"], room_prefix="ap2")
        before = len(self.service.repo.list_roles())
        self.assertEqual(self.service.dispatch_once(), 0)
        self.assertEqual(len(self.service.repo.list_roles()), before)


if __name__ == "__main__":
    unittest.main()