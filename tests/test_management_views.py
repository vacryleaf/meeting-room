import unittest

from meeting_room.config import Config
from meeting_room.db import Database
from meeting_room.service import MeetingRoomService


class ManagementViewsTest(unittest.TestCase):
    def setUp(self):
        self.service = MeetingRoomService(
            Config(db_path=":memory:", dispatcher_token="dispatch", session_dispatch_required=False),
            database=Database(":memory:"),
        )
        self.room_id = self.service.create_room(
            {"name": "纪要室", "meeting_notes": "会议结论：按优先级推进。"},
            "room-request",
        ).body["room"]["room_id"]

    def tearDown(self):
        self.service.close()

    def test_room_contains_notes_task_leaderboard_and_conversation_id(self):
        first = self.service.create_task(
            self.room_id,
            {
                "payload": {"prompt": "整理会议纪要", "conversation_id": "conv-first"},
                "priority": 10,
            },
            "task-first",
            idempotency_key="task-first-key",
        ).body["task"]
        second = self.service.create_task(
            self.room_id,
            {
                "payload": {"prompt": "发送会议结果"},
                "priority": 1,
            },
            "task-second",
            idempotency_key="task-second-key",
        ).body["task"]
        self.service.repo.update_task_payload(
            second["task_id"],
            {"prompt": "发送会议结果", "thread": {"conversation_id": "conv-second"}},
            "task-second-update",
        )

        response = self.service.get_room(self.room_id, "room-read").body

        self.assertEqual(response["meeting_notes"], "会议结论：按优先级推进。")
        self.assertEqual(response["tasks"][0]["conversation_id"], "conv-first")
        self.assertEqual(response["tasks"][1]["conversation_id"], "conv-second")
        task_response = self.service.get_task(first["task_id"], "task-read").body
        self.assertEqual(task_response["task"]["conversation_id"], "conv-first")
        self.assertEqual([item["task_id"] for item in response["task_leaderboard"]], [first["task_id"], second["task_id"]])
        self.assertEqual(response["task_leaderboard"][0]["rank"], 1)
        self.assertEqual(response["task_leaderboard"][0]["priority"], 10)

    def test_notes_can_be_read_from_task_result(self):
        task = self.service.create_task(
            self.room_id,
            {"payload": {"prompt": "产出纪要"}},
            "task-result",
            idempotency_key="task-result-key",
        ).body["task"]
        self.service.repo.transition_task(
            task["task_id"],
            "ASSIGNED",
            "task-result-assigned",
        )
        self.service.repo.transition_task(
            task["task_id"],
            "RUNNING",
            "task-result-running",
        )
        self.service.repo.transition_task(
            task["task_id"],
            "SUCCEEDED",
            "task-result-transition",
            result={"data": {"summary": "任务结果中的纪要"}},
            terminal=True,
        )

        response = self.service.get_room(self.room_id, "room-read-result").body

        self.assertEqual(response["meeting_notes"], "任务结果中的纪要")


if __name__ == "__main__":
    unittest.main()
