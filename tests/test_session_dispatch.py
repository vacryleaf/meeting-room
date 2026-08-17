import unittest

from meeting_room.config import Config
from meeting_room.db import Database
from meeting_room.service import MeetingRoomService
from tests.helpers import invite_and_join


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
        self.launched.append({"prompt": prompt, "chat_id": chat_id})
        invocation = FakeStartup(["claude", "-p"], executable_env or {})
        return {"session_id": chat_id or "fake-session-0001", "pid": 4242, "invocation": invocation}


class SessionDispatchTest(unittest.TestCase):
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

    def test_session_ids_are_written_and_visible_after_accept_and_result(self):
        room_id = self.service.create_room({"name": "session-id-test"}, "room").body["room"]["room_id"]
        invite_and_join(self.service, room_id, "knowledge_admin", self.role_token, prefix="session-id")
        task = self.service.create_task(
            room_id,
            {"payload": {"prompt": "描述 fqz 知识库"}, "capabilities": ["knowledge_admin"]},
            "task",
            idempotency_key="session-id-task-key",
        ).body["task"]

        # 本地单发：每任务新会话，拉起结果回填 session_id
        self.assertEqual(self.service.dispatch_once(), 1)
        dispatched = self.service.repo.get_task(task["task_id"])
        self.assertEqual(dispatched.state, "ASSIGNED")
        self.assertEqual(dispatched.session_id, "fake-session-0001")

        accepted = self.service.accept_task(
            task["task_id"],
            "accept",
            role_id="knowledge_admin",
            role_token=self.role_token,
            idempotency_key="session-id-accept-key",
            body={
                "session_key": "agent:knowledge_admin:accepted",
                "session_id": "accepted-session-002",
                "conversation_id": "accepted-conversation-002",
                "session_context": {"phase": "accepted"},
            },
        )
        self.assertEqual(accepted.body["task"]["state"], "RUNNING")
        self.assertEqual(accepted.body["task"]["session_key"], "agent:knowledge_admin:accepted")
        self.assertEqual(accepted.body["task"]["session_id"], "accepted-session-002")
        self.assertEqual(accepted.body["task"]["conversation_id"], "accepted-conversation-002")
        self.assertEqual(accepted.body["task"]["session_context"], {"phase": "accepted"})

        completed = self.service.submit_result(
            task["task_id"],
            {
                "status": "SUCCEEDED",
                "result": {"summary": "fqz 知识库描述完成"},
                "session_key": "agent:knowledge_admin:result",
                "session_id": "result-session-003",
                "conversation_id": "result-conversation-003",
                "session_context": {"phase": "result", "source": "knowledge_admin"},
            },
            "result",
            role_id="knowledge_admin",
            role_token=self.role_token,
            idempotency_key="session-id-result-key",
        )
        self.assertEqual(completed.body["task"]["state"], "SUCCEEDED")
        self.assertEqual(completed.body["task"]["session_key"], "agent:knowledge_admin:result")
        self.assertEqual(completed.body["task"]["session_id"], "result-session-003")
        self.assertEqual(completed.body["task"]["conversation_id"], "result-conversation-003")
        self.assertEqual(completed.body["task"]["session_context"], {"phase": "result", "source": "knowledge_admin"})

        task_view = self.service.get_task(task["task_id"], "task-read").body["task"]
        room_view = self.service.get_room(room_id, "room-read").body
        self.assertEqual(task_view["session_id"], "result-session-003")
        self.assertEqual(task_view["conversation_id"], "result-conversation-003")
        room_task = next(item for item in room_view["tasks"] if item["task_id"] == task["task_id"])
        self.assertEqual(room_task["session_key"], "agent:knowledge_admin:result")
        self.assertEqual(room_task["session_id"], "result-session-003")
        self.assertEqual(room_task["conversation_id"], "result-conversation-003")
        self.assertEqual(room_task["session_context"], {"phase": "result", "source": "knowledge_admin"})


if __name__ == "__main__":
    unittest.main()