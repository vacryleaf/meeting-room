import unittest

from meeting_room.config import Config
from meeting_room.db import Database
from meeting_room.service import IdempotencyConflictError, MeetingRoomService
from tests.helpers import invite_and_join


class IdempotencyTest(unittest.TestCase):
    def setUp(self):
        self.service = MeetingRoomService(
            Config(
                db_path=":memory:",
                dispatcher_token="dispatch",
                session_dispatch_required=False,
                local_launch_enabled=False,
            ),
            database=Database(":memory:"),
        )
        self.service.register_role("writer", "role-secret", ["write"], 1)

    def tearDown(self):
        self.service.close()

    def test_create_task_is_idempotent_and_conflicting_body_is_rejected(self):
        room = self.service.create_room({"name": "demo"}, "room-request").body["room"]["room_id"]
        invite_and_join(self.service, room, "writer", "role-secret", prefix="idempotency")
        body = {"payload": {"value": 1}, "capabilities": ["write"]}
        first = self.service.create_task(room, body, "request-1", idempotency_key="task-key")
        second = self.service.create_task(room, body, "request-2", idempotency_key="task-key")
        self.assertEqual(first.body["task"]["task_id"], second.body["task"]["task_id"])
        self.assertEqual(self.service.repo.list_tasks(room).__len__(), 1)
        with self.assertRaises(IdempotencyConflictError):
            self.service.create_task(room, {"payload": {"value": 2}}, "request-3", idempotency_key="task-key")

    def test_outbox_dedupe_and_redelivery(self):
        room = self.service.create_room({}, "room-request").body["room"]["room_id"]
        invite_and_join(self.service, room, "writer", "role-secret", prefix="outbox")
        self.service.create_task(room, {"capabilities": ["write"]}, "task-request", idempotency_key="task-key")
        self.service.heartbeat_role("writer", {}, "heartbeat", role_token="role-secret")
        self.assertEqual(self.service.dispatch_once(), 1)
        first = self.service.get_inbox("writer", "inbox-1", role_token="role-secret").body["items"]
        self.assertEqual(len(first), 1)
        second = self.service.get_inbox("writer", "inbox-2", role_token="role-secret").body["items"]
        self.assertEqual(second, [])
        outbox_id = first[0]["outbox_id"]
        self.service.repo.recover_outbox(self.service.clock() + 100, 30)
        third = self.service.get_inbox("writer", "inbox-3", role_token="role-secret").body["items"]
        self.assertEqual(third[0]["outbox_id"], outbox_id)
