import json
import threading
import unittest
from http.client import HTTPConnection

from meeting_room.config import Config
from meeting_room.db import Database
from meeting_room.http_server import MeetingRoomHTTPServer
from meeting_room.service import MeetingRoomService


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = Config(db_path=":memory:", dispatcher_token="dispatch", role_tokens={"worker": "secret"}, session_dispatch_required=False)
        cls.service = MeetingRoomService(cls.config, database=Database(":memory:"))
        cls.service.register_role("worker", "secret", ["work"], 1)
        cls.server = MeetingRoomHTTPServer(("127.0.0.1", 0), cls.service)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.service.close()
        cls.thread.join(2)

    def request(self, method, path, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        encoded = None if body is None else json.dumps(body).encode()
        request_headers = {"Content-Type": "application/json", **(headers or {})}
        if encoded is not None:
            request_headers["Content-Length"] = str(len(encoded))
        conn.request(method, path, body=encoded, headers=request_headers)
        response = conn.getresponse()
        data = json.loads(response.read().decode())
        conn.close()
        return response.status, data

    def raw_request(self, method, path, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        encoded = None if body is None else json.dumps(body).encode()
        request_headers = {"Content-Type": "application/json", **(headers or {})}
        if encoded is not None:
            request_headers["Content-Length"] = str(len(encoded))
        conn.request(method, path, body=encoded, headers=request_headers)
        response = conn.getresponse()
        data = response.read()
        response_headers = dict(response.getheaders())
        status = response.status
        conn.close()
        return status, response_headers, data

    def test_request_id_and_authentication(self):
        status, body = self.request("POST", "/v1/rooms", {}, {"X-Request-ID": "r-1"})
        self.assertEqual(status, 401)
        self.assertEqual(body["request_id"], "r-1")
        status, body = self.request("POST", "/v1/rooms", {"name": "api"}, {"Authorization": "Bearer dispatch", "X-Request-ID": "r-2"})
        self.assertEqual(status, 201)
        self.assertEqual(body["request_id"], "r-2")
        room_id = body["room"]["room_id"]
        status, body = self.request("POST", f"/v1/rooms/{room_id}/tasks", {}, {"Authorization": "Bearer dispatch"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "missing_idempotency_key")

    def test_create_room_then_invite_and_join_role_via_http(self):
        status, body = self.request(
            "POST",
            "/v1/rooms",
            {"name": "HTTP 邀请测试"},
            {"Authorization": "Bearer dispatch", "X-Request-ID": "room-http"},
        )
        self.assertEqual(status, 201)
        room_id = body["room"]["room_id"]

        status, body = self.request(
            "POST",
            f"/v1/rooms/{room_id}/members/invite",
            {"role_ids": ["worker"], "context": {"purpose": "HTTP 入会测试"}},
            {
                "Authorization": "Bearer dispatch",
                "Idempotency-Key": "http-invite-key",
                "X-Request-ID": "invite-http",
            },
        )
        self.assertEqual(status, 201)
        member = body["members"][0]
        self.assertEqual(member["role_id"], "worker")
        self.assertEqual(member["status"], "INVITED")
        self.assertTrue(member["invitation_id"].startswith("invite_"))

        status, body = self.request(
            "POST",
            f"/v1/adapter/rooms/{room_id}/join",
            {
                "invitation_id": member["invitation_id"],
                "session_key": "agent:worker:main",
                "session_id": "http-session-worker",
                "conversation_id": "http-conversation-worker",
            },
            {
                "Authorization": "Bearer secret",
                "X-Role-ID": "worker",
                "Idempotency-Key": "http-join-key",
                "X-Request-ID": "join-http",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["member"]["status"], "JOINED")
        self.assertEqual(body["member"]["conversation_id"], "http-conversation-worker")

        status, body = self.request("GET", f"/v1/rooms/{room_id}")
        self.assertEqual(status, 200)
        self.assertEqual(body["members"][0]["status"], "JOINED")
        self.assertEqual(body["members"][0]["session_id"], "http-session-worker")

    def test_role_api_rejects_wrong_role_id(self):
        status, body = self.request("POST", "/v1/adapter/roles/worker/heartbeat", {}, {"Authorization": "Bearer secret"})
        self.assertEqual(status, 200)
        status, body = self.request("POST", "/v1/adapter/tasks/nope/heartbeat", {}, {"Authorization": "Bearer secret", "X-Role-ID": "other"})
        self.assertEqual(status, 401)

    def test_management_page_and_read_models(self):
        status, headers, data = self.raw_request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        page = data.decode("utf-8")
        self.assertIn("管理控制台", page)
        self.assertIn("会议纪要", page)
        self.assertIn("任务榜", page)
        self.assertIn("对话 ID", page)
        self.assertIn("邀请角色（可选）", page)
        self.assertIn("room-member-list", page)

        status, headers, data = self.raw_request("GET", "/static/app.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", headers["Content-Type"])
        app = data.decode("utf-8")
        self.assertIn("/v1/rooms", app)
        self.assertIn("/members/invite", app)
        self.assertIn("input[name=\"room-role\"]", app)
        self.assertIn("会议室已创建，但角色邀请失败", app)
        self.assertIn("Session ID", app)
        self.assertIn("Conversation ID", app)

        status, headers, data = self.raw_request("HEAD", "/static/styles.css")
        self.assertEqual(status, 200)
        self.assertGreater(int(headers["Content-Length"]), 0)
        self.assertEqual(data, b"")

        status, headers, data = self.raw_request("GET", "/admin/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("管理控制台", data.decode("utf-8"))

        status, headers, data = self.raw_request("GET", "/static/not-found.js")
        self.assertEqual(status, 404)

        status, body = self.request("GET", "/v1/rooms")
        self.assertEqual(status, 200)
        self.assertIsInstance(body["rooms"], list)

        # 角色只读列表免 Token 可见，且不泄露 token_hash
        status, body = self.request("GET", "/v1/roles")
        self.assertEqual(status, 200)
        worker = next(role for role in body["roles"] if role["role_id"] == "worker")
        self.assertNotIn("token_hash", worker)
        status, body = self.request("GET", "/v1/roles", headers={"Authorization": "Bearer dispatch"})
        self.assertEqual(status, 200)
        worker = next(role for role in body["roles"] if role["role_id"] == "worker")
        self.assertNotIn("token_hash", worker)


class NameOnlyAuthApiTest(unittest.TestCase):
    """本地单机场景：role_auth_by_name 开启后，adapter 凭 X-Role-ID 即身份，无需 bearer token。"""

    @classmethod
    def setUpClass(cls):
        cls.config = Config(
            db_path=":memory:",
            dispatcher_token="dispatch",
            role_tokens={},
            role_auth_by_name=True,
            local_launch_enabled=True,
            session_dispatch_required=False,
        )
        cls.service = MeetingRoomService(cls.config, database=Database(":memory:"))
        cls.service.register_role("named", "irrelevant", ["work"], 1)
        cls.server = MeetingRoomHTTPServer(("127.0.0.1", 0), cls.service)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.service.close()
        cls.thread.join(2)

    def request(self, method, path, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        encoded = None if body is None else json.dumps(body).encode()
        request_headers = {"Content-Type": "application/json", **(headers or {})}
        if encoded is not None:
            request_headers["Content-Length"] = str(len(encoded))
        conn.request(method, path, body=encoded, headers=request_headers)
        response = conn.getresponse()
        data = json.loads(response.read().decode())
        conn.close()
        return response.status, data

    def test_role_heartbeat_without_bearer_token(self):
        status, body = self.request(
            "POST", "/v1/adapter/roles/named/heartbeat", {"capabilities": ["work"]}, {"X-Role-ID": "named"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["role"]["role_id"], "named")

    def test_full_task_cycle_without_bearer_token(self):
        status, body = self.request("POST", "/v1/rooms", {"name": "no-token"}, {"Authorization": "Bearer dispatch"})
        self.assertEqual(status, 201)
        room_id = body["room"]["room_id"]
        status, body = self.request(
            "POST",
            f"/v1/rooms/{room_id}/members/invite",
            {"role_ids": ["named"]},
            {"Authorization": "Bearer dispatch", "Idempotency-Key": "no-token-invite"},
        )
        self.assertEqual(status, 201)
        invitation_id = body["members"][0]["invitation_id"]
        status, body = self.request(
            "POST",
            f"/v1/adapter/rooms/{room_id}/join",
            {"invitation_id": invitation_id, "session_key": "agent:named:main", "session_id": "s", "conversation_id": "c"},
            {"X-Role-ID": "named", "Idempotency-Key": "no-token-join"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["member"]["status"], "JOINED")
        status, body = self.request(
            "POST", "/v1/adapter/roles/named/heartbeat", {"capabilities": ["work"]}, {"X-Role-ID": "named"}
        )
        self.assertEqual(status, 200)
        status, body = self.request(
            "POST",
            f"/v1/rooms/{room_id}/tasks",
            {"payload": {"prompt": "x"}, "capabilities": ["work"]},
            {"Authorization": "Bearer dispatch", "Idempotency-Key": "no-token-task"},
        )
        self.assertEqual(status, 201)
        task_id = body["task"]["task_id"]
        self.assertEqual(self.service.dispatch_once(), 1)
        status, body = self.request(
            "POST", f"/v1/adapter/tasks/{task_id}/accept", {}, {"X-Role-ID": "named", "Idempotency-Key": "no-token-accept"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["task"]["state"], "RUNNING")
        status, body = self.request(
            "POST",
            f"/v1/adapter/tasks/{task_id}/result",
            {"status": "SUCCEEDED", "result": {"summary": "done"}},
            {"X-Role-ID": "named", "Idempotency-Key": "no-token-result"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["task"]["state"], "SUCCEEDED")
