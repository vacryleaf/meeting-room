import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from meeting_room.config import Config
from meeting_room.db import Database
from meeting_room.service import MeetingRoomService
from tests.helpers import invite_and_join


class FakeGatewayState:
    def __init__(self):
        self.requests = []
        self.response_payload = {}
        self.lock = threading.Lock()


class FakeGatewayHandler(BaseHTTPRequestHandler):
    state: FakeGatewayState

    def log_message(self, format, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        with self.state.lock:
            self.state.requests.append(body)
        with self.state.lock:
            response_payload = dict(self.state.response_payload)
        encoded = json.dumps({"ok": True, "queued": True, **response_payload}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


class SessionDispatchTest(unittest.TestCase):
    def setUp(self):
        self.gateway_state = FakeGatewayState()
        handler = type("BoundFakeGatewayHandler", (FakeGatewayHandler,), {"state": self.gateway_state})
        self.gateway = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.gateway_thread = threading.Thread(target=self.gateway.serve_forever, daemon=True)
        self.gateway_thread.start()
        self.role_token = "knowledge-admin-role-token"
        self.service = MeetingRoomService(
            Config(
                db_path=":memory:",
                dispatcher_token="dispatch",
                role_session_adapter_url=f"http://127.0.0.1:{self.gateway.server_address[1]}",
                role_session_adapter_token="adapter-token",
                session_source_key="agent:main:main",
                role_session_keys={"knowledge_admin": "agent:knowledge_admin:main"},
                role_definitions={
                    "knowledge_admin": {
                        "token": self.role_token,
                        "capabilities": ["knowledge_admin"],
                        "concurrency_limit": 1,
                    }
                },
                session_dispatch_required=True,
            ),
            database=Database(":memory:"),
        )

    def tearDown(self):
        self.service.close()
        self.gateway.shutdown()
        self.gateway.server_close()
        self.gateway_thread.join(2)

    def test_service_wakes_fixed_role_session_without_inbox_polling(self):
        room_id = self.service.create_room({"name": "session-test"}, "room").body["room"]["room_id"]
        invite_and_join(self.service, room_id, "knowledge_admin", self.role_token, prefix="session")
        task = self.service.create_task(
            room_id,
            {
                "payload": {
                    "prompt": "描述 fqz 知识库",
                    "conversation_id": "conv-session-test",
                },
                "capabilities": ["knowledge_admin"],
            },
            "task",
            idempotency_key="task-key",
        ).body["task"]

        # 会话唤起模式不要求角色先发 heartbeat，也不要求角色轮询 inbox。
        self.assertEqual(self.service.dispatch_once(), 1)

        with self.gateway_state.lock:
            self.assertEqual(len(self.gateway_state.requests), 1)
            request = self.gateway_state.requests[0]
        self.assertEqual(request["type"], "meeting_room.task_offer")
        self.assertEqual(request["source_session_key"], "agent:main:main")
        self.assertEqual(request["target_role_id"], "knowledge_admin")
        self.assertEqual(request["target_session_key"], "agent:knowledge_admin:main")
        self.assertEqual(request["task"]["task_id"], task["task_id"])
        self.assertEqual(request["lease"]["task_id"], task["task_id"])
        message = request["message"]
        self.assertIn(task["task_id"], message)
        self.assertIn("不要启动子代理", message)
        self.assertNotIn(self.role_token, message)
        self.assertIn("使用当前角色运行环境已有的 role token", message)
        self.assertIn(f"POST http://127.0.0.1:8080/v1/adapter/tasks/{task['task_id']}/accept", message)

        current = self.service.repo.get_task(task["task_id"])
        self.assertEqual(current.state, "ASSIGNED")
        with self.service.db.read() as conn:
            outbox = conn.execute("SELECT status FROM outbox WHERE aggregate_id=?", (task["task_id"],)).fetchone()
        self.assertEqual(outbox["status"], "DELIVERED")
        self.assertIn('"state":"ASSIGNED"', message)

        # 唤起后由角色会话自行调用适配协议完成接单和回传。
        accepted = self.service.accept_task(
            task["task_id"],
            "accept",
            role_id="knowledge_admin",
            role_token=self.role_token,
            idempotency_key="accept-key",
        )
        self.assertEqual(accepted.body["task"]["state"], "RUNNING")
        completed = self.service.submit_result(
            task["task_id"],
            {"status": "SUCCEEDED", "result": {"summary": "fqz 知识库描述完成"}},
            "result",
            role_id="knowledge_admin",
            role_token=self.role_token,
            idempotency_key="result-key",
        )
        self.assertEqual(completed.body["task"]["state"], "SUCCEEDED")

    def test_adapter_session_ids_are_written_and_visible_after_accept_and_result(self):
        self.gateway_state.response_payload = {
            "session_key": "agent:knowledge_admin:runtime",
            "session_id": "adapter-session-001",
            "conversation_id": "adapter-conversation-001",
            "context": {"provider": "test-adapter", "channel": "fixed-session"},
        }
        room_id = self.service.create_room({"name": "session-id-test"}, "room").body["room"]["room_id"]
        invite_and_join(self.service, room_id, "knowledge_admin", self.role_token, prefix="session-id")
        task = self.service.create_task(
            room_id,
            {
                "payload": {"prompt": "描述 fqz 知识库"},
                "capabilities": ["knowledge_admin"],
            },
            "task",
            idempotency_key="session-id-task-key",
        ).body["task"]

        self.assertEqual(self.service.dispatch_once(), 1)
        dispatched = self.service.repo.get_task(task["task_id"])
        self.assertEqual(dispatched.session_key, "agent:knowledge_admin:runtime")
        self.assertEqual(dispatched.session_id, "adapter-session-001")
        self.assertEqual(dispatched.conversation_id, "adapter-conversation-001")
        self.assertEqual(dispatched.session_context["task_id"], task["task_id"])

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

    def test_required_mode_rejects_tasks_without_gateway_configuration(self):
        service = MeetingRoomService(
            Config(db_path=":memory:", dispatcher_token="dispatch"),
            database=Database(":memory:"),
        )
        try:
            room_id = service.create_room({}, "room").body["room"]["room_id"]
            self.assertEqual(service.ready()["reason"], "session_dispatch_not_configured")
            with self.assertRaises(Exception) as ctx:
                service.create_task(room_id, {"payload": {"prompt": "should not queue"}}, "task", idempotency_key="task-key")
            self.assertIn("session dispatch is not configured", str(ctx.exception))
        finally:
            service.close()


if __name__ == "__main__":
    unittest.main()
