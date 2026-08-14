import unittest

from meeting_room.config import Config
from meeting_room.db import Database
from meeting_room.role_api import RoleAPI
from meeting_room.service import ForbiddenError, MeetingRoomService
from tests.helpers import invite_and_join


class ParentChildTest(unittest.TestCase):
    def setUp(self):
        self.service = MeetingRoomService(
            Config(db_path=":memory:", dispatcher_token="dispatch", max_child_depth=2, max_children_per_task=2, session_dispatch_required=False),
            database=Database(":memory:"),
        )
        self.service.register_role("worker", "worker-secret", ["work"], 1)
        self.service.register_role("other", "other-secret", ["work"], 1)
        self.role_api = RoleAPI(self.service)
        self.room_id = self.service.create_room({}, "room").body["room"]["room_id"]
        invite_and_join(self.service, self.room_id, "worker", "worker-secret", prefix="worker-room")

    def tearDown(self):
        self.service.close()

    def _assigned_parent(self):
        parent = self.service.create_task(self.room_id, {"capabilities": ["work"]}, "parent", idempotency_key="parent-key").body["task"]
        self.service.heartbeat_role("worker", {}, "role-heartbeat", role_token="worker-secret")
        self.assertEqual(self.service.dispatch_once(), 1)
        self.service.get_inbox("worker", "inbox", role_token="worker-secret")
        self.service.accept_task(parent["task_id"], "accept", role_id="worker", role_token="worker-secret", idempotency_key="accept-key")
        return parent["task_id"]

    def test_child_tasks_are_system_created_and_parent_aggregates(self):
        parent_id = self._assigned_parent()
        children = self.service.create_child_tasks(
            parent_id,
            {"children": [{"payload": {"n": 1}, "capabilities": ["work"]}, {"payload": {"n": 2}, "capabilities": ["work"]}]},
            "children",
            idempotency_key="children-key",
        )
        self.assertEqual(len(children.body["tasks"]), 2)
        self.assertEqual(self.service.repo.get_task(parent_id).state, "WAITING_CHILDREN")
        with self.assertRaises(ForbiddenError):
            self.service.submit_result(parent_id, {"status": "SUCCEEDED", "result": {}}, "bad", role_id="worker", role_token="worker-secret", idempotency_key="bad-result")
        self.assertEqual(self.service.repo.get_task(parent_id).state, "WAITING_CHILDREN")
        self.service.repo.get_task(parent_id)
        self.service.heartbeat_role("worker", {}, "role-heartbeat-2", role_token="worker-secret")
        self.assertEqual(self.service.dispatch_once(), 1)
        task_a = self.service.repo.list_tasks(self.room_id, parent_id=parent_id)[0]
        self.service.accept_task(task_a.task_id, "accept-a", role_id="worker", role_token="worker-secret", idempotency_key="accept-a-key")
        self.service.submit_result(task_a.task_id, {"status": "SUCCEEDED", "result": {"ok": 1}}, "result-a", role_id="worker", role_token="worker-secret", idempotency_key="result-a-key")
        self.service.heartbeat_role("worker", {}, "role-heartbeat-3", role_token="worker-secret")
        self.assertEqual(self.service.dispatch_once(), 1)
        task_b = self.service.repo.list_tasks(self.room_id, parent_id=parent_id)[1]
        self.service.accept_task(task_b.task_id, "accept-b", role_id="worker", role_token="worker-secret", idempotency_key="accept-b-key")
        self.service.submit_result(task_b.task_id, {"status": "SUCCEEDED", "result": {"ok": 2}}, "result-b", role_id="worker", role_token="worker-secret", idempotency_key="result-b-key")
        parent = self.service.repo.get_task(parent_id)
        self.assertEqual(parent.state, "SUCCEEDED")
        self.assertEqual(len(parent.result["children"]), 2)

    def test_role_isolation(self):
        parent_id = self._assigned_parent()
        with self.assertRaises(ForbiddenError):
            self.role_api.create_children(
                parent_id,
                {"children": [{"capabilities": []}]},
                "other",
                "other-secret",
                "wrong",
                "wrong-key",
            )
