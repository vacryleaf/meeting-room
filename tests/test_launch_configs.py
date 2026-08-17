import unittest

from meeting_room.config import Config
from meeting_room.db import Database
from meeting_room.service import MeetingRoomService, NotFoundServiceError, ValidationServiceError


class LaunchConfigServiceTest(unittest.TestCase):
    def setUp(self):
        self.service = MeetingRoomService(
            Config(db_path=":memory:", dispatcher_token="dispatch", session_dispatch_required=False),
            database=Database(":memory:"),
        )

    def tearDown(self):
        self.service.close()

    def test_create_masks_api_key(self):
        response = self.service.create_launch_config(
            {
                "name": "claude-main",
                "launch_method": "claude",
                "model": "deepseek-v4-flash[1M]",
                "base_url": "https://ai.example.com",
                "api_key": "sk-abcdef1234567890",
                "thinking_effort": "max",
                "extra_args": ["--verbose"],
                "is_default": True,
                "description": "主配置",
            },
            "create-cfg-1",
        ).body["launch_config"]
        self.assertEqual(response["api_key"], "sk****7890")
        self.assertEqual(response["name"], "claude-main")
        self.assertEqual(response["launch_method"], "claude")
        self.assertEqual(response["extra_args"], ["--verbose"])
        self.assertTrue(response["is_default"])
        self.assertTrue(response["enabled"])

        listed = self.service.list_launch_configs("list-cfg-1").body["launch_configs"]
        self.assertEqual(len(listed), 1)
        self.assertNotIn("sk-abcdef", listed[0]["api_key"])

    def test_creating_non_default_keeps_previous_default(self):
        one = self.service.create_launch_config({"name": "a", "launch_method": "claude", "is_default": True}, "c1").body["launch_config"]
        two = self.service.create_launch_config({"name": "b", "launch_method": "codex", "is_default": False}, "c2").body["launch_config"]

        self.service.set_default_launch_config(two["launch_config_id"], "set-default")
        configs = {c["launch_config_id"]: c for c in self.service.list_launch_configs("l2").body["launch_configs"]}
        self.assertFalse(configs[one["launch_config_id"]]["is_default"])
        self.assertTrue(configs[two["launch_config_id"]]["is_default"])

    def test_set_default_switches_exclusive_default(self):
        one = self.service.create_launch_config({"name": "a", "launch_method": "claude", "is_default": True}, "d1").body["launch_config"]
        two = self.service.create_launch_config({"name": "b", "launch_method": "codex", "is_default": False}, "d2").body["launch_config"]
        configs = {c["launch_config_id"]: c for c in self.service.list_launch_configs("l1").body["launch_configs"]}
        self.assertTrue(configs[one["launch_config_id"]]["is_default"])
        self.assertFalse(configs[two["launch_config_id"]]["is_default"])

    def test_update_partial_keeps_unchanged_fields(self):
        created = self.service.create_launch_config(
            {
                "name": "claude-main",
                "launch_method": "claude",
                "model": "model-a",
                "base_url": "https://a.example.com",
                "api_key": "sk-oldkey1234x",
                "thinking_effort": "low",
            },
            "cu1",
        ).body["launch_config"]
        updated = self.service.update_launch_config(
            created["launch_config_id"],
            {"name": "claude-new", "thinking_effort": "max", "api_key": None},
            "cu2",
        ).body["launch_config"]
        self.assertEqual(updated["name"], "claude-new")
        self.assertEqual(updated["thinking_effort"], "max")
        self.assertEqual(updated["api_key"], "sk****234x")
        self.assertEqual(updated["model"], "model-a")

    def test_delete_then_not_found(self):
        created = self.service.create_launch_config({"name": "temp", "launch_method": "claude"}, "cd1").body["launch_config"]
        cfg_id = created["launch_config_id"]
        self.service.delete_launch_config(cfg_id, "cd2")
        with self.assertRaises(NotFoundServiceError):
            self.service.get_launch_config(cfg_id, "cd3")
        with self.assertRaises(NotFoundServiceError):
            self.service.delete_launch_config(cfg_id, "cd4")

    def test_invalid_launch_method_rejected(self):
        with self.assertRaises(ValidationServiceError):
            self.service.create_launch_config({"name": "x", "launch_method": "unknown"}, "cg1")

    def test_dsh_launch_method_accepted(self):
        config = self.service.create_launch_config(
            {"name": "dsh-main", "launch_method": "dsh", "model": "deepseek-v4-flash", "api_key": "sk-dsh-key1234"},
            "dsh-cfg-1",
        ).body["launch_config"]
        self.assertEqual(config["launch_method"], "dsh")
        self.assertEqual(config["api_key"], "sk****1234")

    def test_role_registration_binds_config_and_rejects_missing(self):
        config = self.service.create_launch_config({"name": "claude-main", "launch_method": "claude"}, "cr1").body["launch_config"]
        role = self.service.register_role(
            "main",
            "role-token-x",
            ["dispatcher"],
            1,
            role_name="主调度",
            role_dir="/Users/test/.role/dispatcher",
            launch_config_id=config["launch_config_id"],
        )
        self.assertEqual(role["role_name"], "主调度")
        self.assertEqual(role["role_dir"], "/Users/test/.role/dispatcher")
        self.assertEqual(role["launch_config_id"], config["launch_config_id"])

        with self.assertRaises(ValidationServiceError):
            self.service.register_role("ghost", "role-token-y", [], 1, launch_config_id="launch_nonexistent")

    def test_get_role_returns_launch_config(self):
        config = self.service.create_launch_config({"name": "claude-main", "launch_method": "claude"}, "gr1").body["launch_config"]
        self.service.register_role("main", "role-token-z", [], 1, launch_config_id=config["launch_config_id"])
        detail = self.service.get_role("main", "gr2").body
        self.assertEqual(detail["launch_config"]["launch_config_id"], config["launch_config_id"])
        self.assertEqual(detail["memberships"], [])
        self.assertEqual(detail["active_leases"], [])

    def test_role_unbound_after_config_deleted(self):
        config = self.service.create_launch_config({"name": "claude-main", "launch_method": "claude"}, "rd1").body["launch_config"]
        self.service.register_role("main", "role-token-w", [], 1, launch_config_id=config["launch_config_id"])
        self.service.delete_launch_config(config["launch_config_id"], "rd2")
        role = self.service.get_role("main", "rd3").body["role"]
        self.assertIsNone(role["launch_config_id"])
        self.assertIsNone(self.service.get_role("main", "rd4").body["launch_config"])

    def test_room_and_task_keep_initiator_fields(self):
        room = self.service.create_room({"name": "室", "initiated_chat_id": "roomRoot01"}, "ce1").body["room"]
        self.assertEqual(room["initiated_chat_id"], "roomRoot01")
        task = self.service.create_task(
            room["room_id"],
            {"payload": {"prompt": "整理纪要"}, "initiated_role_id": "main", "initiated_chat_id": "chatAbc"},
            "ce2",
            idempotency_key="ce2-key",
        ).body["task"]
        self.assertEqual(task["initiated_role_id"], "main")
        self.assertEqual(task["initiated_chat_id"], "chatAbc")
        self.assertEqual(task["task_name"], "整理纪要")

    def test_task_name_extracted_from_payload_keys(self):
        room = self.service.create_room({"name": "室"}, "cf1").body["room"]
        cases = [
            ({"task_name": "A", "prompt": "x"}, "A"),
            ({"name": "B", "prompt": "x"}, "B"),
            ({"title": "C", "prompt": "x"}, "C"),
            ({"prompt": "D"}, "D"),
        ]
        for index, (payload, expected) in enumerate(cases):
            task = self.service.create_task(
                room["room_id"],
                {"payload": payload},
                f"cf-{index}",
                idempotency_key=f"cf-key-{index}",
            ).body["task"]
            self.assertEqual(task["task_name"], expected, f"payload={payload}")


if __name__ == "__main__":
    unittest.main()