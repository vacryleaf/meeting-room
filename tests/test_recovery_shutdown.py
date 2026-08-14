import unittest

from meeting_room.config import Config
from meeting_room.db import Database
from meeting_room.service import MeetingRoomService
from tests.helpers import invite_and_join


class ManualClock:
    def __init__(self, value=100.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class RecoveryShutdownTest(unittest.TestCase):
    def setUp(self):
        self.clock = ManualClock()
        self.service = MeetingRoomService(
            Config(db_path=":memory:", dispatcher_token="dispatch", lease_ttl_seconds=5, max_task_attempts=2, close_timeout_seconds=5, session_dispatch_required=False),
            database=Database(":memory:"),
            clock=self.clock,
        )
        self.service.register_role("worker", "secret", ["work"], 1)
        self.room_id = self.service.create_room({}, "room").body["room"]["room_id"]
        invite_and_join(self.service, self.room_id, "worker", "secret", prefix="recovery-room")

    def tearDown(self):
        self.service.close()

    def _offer(self, key="task-key"):
        task = self.service.create_task(self.room_id, {"capabilities": ["work"]}, "task", idempotency_key=key).body["task"]
        self.service.heartbeat_role("worker", {}, "hb", role_token="secret")
        self.assertEqual(self.service.dispatch_once(), 1)
        return task["task_id"]

    def test_expired_lease_retries_then_fails(self):
        task_id = self._offer()
        self.clock.advance(6)
        self.service.recover_once()
        self.assertEqual(self.service.repo.get_task(task_id).state, "READY")
        self.service.heartbeat_role("worker", {}, "hb-2", role_token="secret")
        self.assertEqual(self.service.dispatch_once(), 1)
        self.clock.advance(6)
        self.service.recover_once()
        task = self.service.repo.get_task(task_id)
        self.assertEqual(task.state, "FAILED")
        self.assertEqual(task.error["code"], "lease_timeout")

    def test_drain_rejects_new_tasks_and_closes_after_timeout(self):
        self._offer("drain-task")
        self.service.drain("drain")
        with self.assertRaises(Exception):
            self.service.create_task(self.room_id, {}, "new-task", idempotency_key="new-task-key")
        self.clock.advance(6)
        self.service.recover_once()
        room = self.service.repo.get_room(self.room_id)
        self.assertEqual(room.status, "CLOSED")
        self.assertEqual(self.service.repo.get_task(self.service.repo.list_tasks(self.room_id)[0].task_id).state, "FAILED")
