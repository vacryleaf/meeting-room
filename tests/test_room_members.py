import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from meeting_room.config import Config
from meeting_room.db import Database
from meeting_room.service import ConflictServiceError, MeetingRoomService


class GatewayState:
    def __init__(self):
        self.requests = []
        self.lock = threading.Lock()


class GatewayHandler(BaseHTTPRequestHandler):
    state: GatewayState

    def log_message(self, format, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        with self.state.lock:
            self.state.requests.append(body)
        encoded = json.dumps({"ok": True, "queued": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


class RoomMembersTest(unittest.TestCase):
    def setUp(self):
        self.gateway_state = GatewayState()
        handler = type("BoundGatewayHandler", (GatewayHandler,), {"state": self.gateway_state})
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

        self.assertEqual(self.service.dispatch_session_once(), 1)
        with self.gateway_state.lock:
            self.assertEqual(len(self.gateway_state.requests), 1)
            invitation_request = self.gateway_state.requests[0]
        self.assertEqual(invitation_request["type"], "meeting_room.room_invitation")
        self.assertEqual(invitation_request["target_role_id"], "knowledge_admin")
        self.assertEqual(invitation_request["room"]["room_id"], room_id)
        self.assertEqual(invitation_request["member"]["invitation_id"], member["invitation_id"])
        self.assertIn(f"POST http://127.0.0.1:8080/v1/adapter/rooms/{room_id}/join", invitation_request["message"])
        self.assertEqual(invitation_request["invitation"]["invitation_id"], member["invitation_id"])

        task = self.service.create_task(
            room_id,
            {"payload": {"prompt": "描述 fqz 知识库"}, "capabilities": ["knowledge_admin"]},
            "task-request",
            idempotency_key="task-key",
        ).body["task"]
        self.assertEqual(self.service.dispatch_once(), 0)
        self.assertEqual(self.service.repo.get_task(task["task_id"]).state, "READY")
        with self.gateway_state.lock:
            self.assertEqual(len(self.gateway_state.requests), 1)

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
            {
                "invitation_id": member["invitation_id"],
                "session_key": "agent:knowledge_admin:main",
                "session_id": "session-knowledge-admin",
                "conversation_id": "conversation-knowledge-admin",
            },
            "join-request",
            role_id="knowledge_admin",
            role_token=self.role_token,
            idempotency_key="join-key",
        )
        self.assertEqual(joined.body["member"]["status"], "JOINED")
        self.assertEqual(self.service.dispatch_once(), 1)
        self.assertEqual(self.service.repo.get_task(task["task_id"]).state, "ASSIGNED")
        with self.gateway_state.lock:
            self.assertEqual(len(self.gateway_state.requests), 2)
            task_request = self.gateway_state.requests[1]
        self.assertEqual(task_request["type"], "meeting_room.task_offer")
        self.assertEqual(task_request["task"]["task_id"], task["task_id"])
        self.assertEqual(task_request["context"]["room_id"], room_id)
        self.assertEqual(task_request["context"]["task_id"], task["task_id"])
        self.assertEqual(task_request["context"]["role_id"], "knowledge_admin")
        self.assertEqual(task_request["context"]["conversation_id"], "conversation-knowledge-admin")


if __name__ == "__main__":
    unittest.main()
