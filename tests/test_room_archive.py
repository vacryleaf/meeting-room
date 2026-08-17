import json
import threading
import unittest
from http.client import HTTPConnection

from meeting_room.config import Config
from meeting_room.db import Database
from meeting_room.http_server import MeetingRoomHTTPServer
from meeting_room.service import (
    ConflictServiceError,
    MeetingRoomService,
)
from tests.helpers import invite_and_join


def _closed_room(service, request_id="req"):
    room = service.create_room({}, "room-request").body["room"]["room_id"]
    service.close_room(room, request_id, idempotency_key="close-key")
    service.repo.mark_room_closed(room, request_id, "test")
    return room


class RoomArchiveServiceTest(unittest.TestCase):
    def setUp(self):
        self.service = MeetingRoomService(
            Config(db_path=":memory:", dispatcher_token="dispatch", session_dispatch_required=False),
            database=Database(":memory:"),
        )
        self.service.register_role("worker", "secret", ["work"], 1)

    def tearDown(self):
        self.service.close()

    def test_archive_closed_room_succeeds_and_data_is_retained(self):
        room = self.service.create_room({}, "room-request").body["room"]["room_id"]
        invite_and_join(self.service, room, "worker", "secret", prefix="archive")
        self.service.create_task(room, {"payload": {"v": 1}, "capabilities": ["work"]}, "task-req", idempotency_key="task-key")
        self.service.close_room(room, "close-req", idempotency_key="close-key")
        self.service.repo.mark_room_closed(room, "close-req", "test")

        response = self.service.archive_room(room, "archive-req", idempotency_key="archive-key")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body["room"]["status"], "ARCHIVED")

        detail = self.service.get_room(room, "get-request").body["room"]
        self.assertEqual(detail["status"], "ARCHIVED")
        self.assertEqual(self.service.repo.list_rooms().__len__(), 0)
        tasks = self.service.repo.list_tasks(room)
        self.assertEqual(tasks.__len__(), 1)
        events = {item.to_dict()["event_type"] for item in self.service.repo.list_events(room)}
        self.assertIn("ROOM_ARCHIVED", events)

    def test_archive_rejects_open_and_draining_rooms(self):
        open_room = self.service.create_room({}, "room-request").body["room"]["room_id"]
        with self.assertRaises(ConflictServiceError):
            self.service.archive_room(open_room, "req", idempotency_key="archive-open")

        draining = self.service.create_room({}, "room-request-2").body["room"]["room_id"]
        self.service.repo.close_room(draining, "req", self.service.clock() + 60)
        self.assertEqual(self.service.repo.get_room(draining).status, "DRAINING")
        with self.assertRaises(ConflictServiceError):
            self.service.archive_room(draining, "req", idempotency_key="archive-drain")

    def test_archive_is_idempotent_via_same_key(self):
        room = _closed_room(self.service)
        first = self.service.archive_room(room, "req-1", idempotency_key="archive-key")
        second = self.service.archive_room(room, "req-2", idempotency_key="archive-key")
        self.assertEqual(first.status, second.status)
        self.assertEqual(first.body["room"]["room_id"], second.body["room"]["room_id"])
        self.assertEqual(first.body["room"]["status"], "ARCHIVED")
        events = [item.to_dict() for item in self.service.repo.list_events(room)]
        self.assertEqual([item["event_type"] for item in events].count("ROOM_ARCHIVED"), 1)
        self.assertEqual(self.service.repo.list_rooms().__len__(), 0)

    def test_rearchive_archived_room_is_noop(self):
        room = _closed_room(self.service)
        self.service.archive_room(room, "req-1", idempotency_key="k1")
        rearchived = self.service.archive_room(room, "req-2", idempotency_key="k2")
        self.assertEqual(rearchived.status, 200)
        self.assertEqual(rearchived.body["room"]["status"], "ARCHIVED")
        self.assertEqual(self.service.repo.list_rooms().__len__(), 0)


class RoomArchiveApiTest(unittest.TestCase):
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

    def test_archive_route_requires_dispatcher_and_idempotency_key(self):
        status, body = self.request(
            "POST",
            "/v1/rooms",
            {"name": "api-archive"},
            {"Authorization": "Bearer dispatch", "X-Request-ID": "create-arch"},
        )
        self.assertEqual(status, 201)
        room_id = body["room"]["room_id"]
        self.service.close_room(room_id, "close-req", idempotency_key="close-key")
        self.service.repo.mark_room_closed(room_id, "close-req", "test")

        status, body = self.request("POST", f"/v1/rooms/{room_id}/archive", {}, {"X-Request-ID": "no-auth"})
        self.assertEqual(status, 401)

        status, body = self.request("POST", f"/v1/rooms/{room_id}/archive", {}, {"Authorization": "Bearer dispatch"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "missing_idempotency_key")

        status, body = self.request(
            "POST",
            f"/v1/rooms/{room_id}/archive",
            {},
            {"Authorization": "Bearer dispatch", "Idempotency-Key": "archive-http-key", "X-Request-ID": "archive-http"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["room"]["status"], "ARCHIVED")

        status, body = self.request("GET", "/v1/rooms", {}, {"Authorization": "Bearer dispatch"})
        self.assertEqual(status, 200)
        self.assertNotIn(room_id, [item["room_id"] for item in body["rooms"]])