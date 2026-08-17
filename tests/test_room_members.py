import unittest

from meeting_room.config import Config
from meeting_room.db import Database
from meeting_room.service import ConflictServiceError, MeetingRoomService


class FakeStartup:
    def __init__(self, argv, env=None):
        self.argv = argv
        self.env = env or {}


class FakeRunner:
    def __init__(self):
        self.launched = []

    def run_issued(
        self, launch_config, *, prompt, chat_id, role_dir_text=None, executable_env=None, cwd=None, add_dirs=None
    ):
        self.launched.append(
            {"launch_config": launch_config, "prompt": prompt, "chat_id": chat_id, "env": dict(executable_env or {})}
        )
        invocation = FakeStartup(["claude", "-p"], executable_env or {})
        return {"session_id": chat_id or "fake-session-0001", "pid": 4242, "invocation": invocation}


class RoomMembersTest(unittest.TestCase):
    def setUp(self):
        self.role_token = "knowledge-admin-role-token"
        self.runner = FakeRunner()
        self.service = MeetingRoomService(
            Config(
                db_path=":memory:",
                dispatcher_token="dispatch",
                local_launch_enabled=True,
                session_dispatch_required=True,
            ),
            database=Database(":memory:"),
        )
        self.service.local_dispatcher.runner = self.runner
        launch = self.service.create_launch_config(
            {"name": "claude-main", "launch_method": "claude", "model": "deepseek-v4-flash[1M]"}, "cfg-init"
        ).body["launch_config"]
        self.service.register_role(
            "knowledge_admin",
            self.role_token,
            ["knowledge_admin"],
            1,
            launch_config_id=launch["launch_config_id"],
        )

    def tearDown(self):
        self.service.close()

    def test_invitation_is_dispatched_and_only_joined_member_can_receive_task(self):
        room_id = self.service.create_room({"name": "member-test"}, "room").body["room"]["room_id"]
        invited = self.service.invite_room_members(
            room_id,
            {"role_ids": ["knowledge_admin"], "context": {"purpose": "fqz 知识库描述"}},
            "invite-request",
            idempotency_key="invite-key",
        )
        member = invited.body["members"][0]
        self.assertEqual(member["status"], "INVITED")
        self.assertTrue(member["invitation_id"].startswith("invite_"))

        with self.service.db.read() as conn:
            outbox = conn.execute(
                "SELECT kind, status, target_role_id, payload_json FROM outbox WHERE aggregate_id=?",
                (member["invitation_id"],),
            ).fetchone()
        self.assertEqual(outbox["kind"], "ROOM_INVITATION")
        self.assertEqual(outbox["status"], "PENDING")
        self.assertEqual(outbox["target_role_id"], "knowledge_admin")

        # 本地可派发角色：邀请进入 outbox，由本地 CLI 一次性会话执行 join
        self.assertEqual(self.service.dispatch_session_once(), 1)
        self.assertEqual(len(self.runner.launched), 1)
        self.assertIn(f"/v1/adapter/rooms/{room_id}/join", self.runner.launched[0]["prompt"])

        task = self.service.create_task(
            room_id,
            {"payload": {"prompt": "描述 fqz 知识库"}, "capabilities": ["knowledge_admin"]},
            "task-request",
            idempotency_key="task-key",
        ).body["task"]
        self.assertEqual(self.service.dispatch_once(), 0)
        self.assertEqual(self.service.repo.get_task(task["task_id"]).state, "READY")

        with self.assertRaises(ConflictServiceError):
            self.service.join_room(
                room_id,
                {"invitation_id": "invite_wrong"},
                "join-wrong",
                role_id="knowledge_admin",
                role_token=self.role_token,
                idempotency_key="join-wrong-key",
            )

        joined = self.service.join_room(
            room_id,
            {"invitation_id": member["invitation_id"]},
            "join-request",
            role_id="knowledge_admin",
            role_token=self.role_token,
            idempotency_key="join-key",
        )
        self.assertEqual(joined.body["member"]["status"], "JOINED")
        # 角色 JOINED 后任务才被选中派发；此时 runner 增加一条 TASK_OFFER 拉起
        self.assertEqual(self.service.dispatch_once(), 1)
        self.assertEqual(self.service.repo.get_task(task["task_id"]).state, "ASSIGNED")
        self.assertEqual(len(self.runner.launched), 2)


if __name__ == "__main__":
    unittest.main()