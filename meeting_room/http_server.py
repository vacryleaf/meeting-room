from __future__ import annotations

import json
import mimetypes
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .config import Config
from .control_api import ControlAPI
from .ops_api import OpsAPI
from .role_api import RoleAPI
from .schemas import ValidationError, ensure_object
from .service import MeetingRoomService, ServiceError, ServiceResponse


class MeetingRoomHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], service: MeetingRoomService) -> None:
        self.service = service
        self.control_api = ControlAPI(service)
        self.role_api = RoleAPI(service)
        self.ops_api = OpsAPI(service)
        super().__init__(server_address, MeetingRoomRequestHandler)


class MeetingRoomRequestHandler(BaseHTTPRequestHandler):
    server: MeetingRoomHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    @property
    def service(self) -> MeetingRoomService:
        return self.server.service

    def do_GET(self) -> None:
        self._handle("GET")

    def do_HEAD(self) -> None:
        self._handle("HEAD")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def _handle(self, method: str) -> None:
        request_id = self.headers.get("X-Request-ID") or f"req_{uuid.uuid4().hex}"
        try:
            path, query = self._path_and_query()
            if method in {"GET", "HEAD"} and self._serve_static(path, head_only=method == "HEAD"):
                return
            body = self._read_json_body() if method == "POST" else {}
            response = self._route(method, path, query, body, request_id)
        except ServiceError as exc:
            response = ServiceResponse(exc.status_code, {"error": {"code": exc.code, "message": str(exc), "details": exc.details}, "request_id": request_id})
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            response = ServiceResponse(422, {"error": {"code": "invalid_request", "message": str(exc)}, "request_id": request_id})
        except Exception as exc:
            response = ServiceResponse(500, {"error": {"code": "internal_error", "message": str(exc)}, "request_id": request_id})
        self._write_json(response.status, response.body, head_only=method == "HEAD")
        if self.service.is_shutdown_requested:
            threading.Thread(target=self._shutdown_server, daemon=True).start()

    def _route(self, method: str, path: str, query: dict[str, list[str]], body: Any, request_id: str) -> ServiceResponse:
        if method == "HEAD":
            method = "GET"
        auth = self.headers.get("Authorization")
        role_token = self._bearer_token(auth)
        idempotency_key = self.headers.get("Idempotency-Key")

        if method == "GET" and path == "/healthz":
            return self.server.ops_api.healthz(request_id)
        if method == "GET" and path == "/readyz":
            return self.server.ops_api.readyz(request_id)
        if method == "POST" and path == "/admin/drain":
            return self.server.ops_api.drain(request_id, role_token)
        if method == "POST" and path == "/admin/shutdown":
            return self.server.ops_api.shutdown(request_id, role_token)

        if method == "GET" and path == "/v1/rooms":
            return self.server.control_api.list_rooms(request_id)

        if method == "GET" and path == "/v1/roles":
            return self.server.control_api.list_roles(request_id, role_token)

        if method == "POST" and path == "/v1/roles":
            return self.server.control_api.register_role(ensure_object(body), request_id, role_token)

        match = re.fullmatch(r"/v1/roles/([^/]+)", path)
        if method == "GET" and match:
            return self.server.control_api.get_role(match.group(1), request_id, role_token)

        match = re.fullmatch(r"/v1/sessions/lookup", path)
        if method == "GET" and match:
            engine = query.get("engine", ["claude"])[0]
            chat_id = query.get("chat_id", query.get("conversation_id", [""]))[0]
            return self.server.control_api.lookup_session(request_id, role_token, engine, chat_id)

        if method == "GET" and path == "/v1/launch-configs":
            return self.server.control_api.list_launch_configs(request_id, role_token)

        if method == "POST" and path == "/v1/launch-configs":
            return self.server.control_api.create_launch_config(ensure_object(body), request_id, role_token)

        match = re.fullmatch(r"/v1/launch-configs/([^/]+)/default", path)
        if method == "POST" and match:
            return self.server.control_api.set_default_launch_config(match.group(1), request_id, role_token)

        match = re.fullmatch(r"/v1/launch-configs/([^/]+)", path)
        if method == "POST" and match:
            return self.server.control_api.update_launch_config(match.group(1), ensure_object(body), request_id, role_token)
        if method == "DELETE" and match:
            return self.server.control_api.delete_launch_config(match.group(1), request_id, role_token)
        if method == "GET" and match:
            return self.server.control_api.get_launch_config(match.group(1), request_id, role_token)

        match = re.fullmatch(r"/v1/rooms/([^/]+)/members", path)
        if method == "GET" and match:
            return self.server.control_api.list_room_members(match.group(1), request_id)

        match = re.fullmatch(r"/v1/rooms/([^/]+)/members/invite", path)
        if method == "POST" and match:
            self._require_dispatcher(role_token)
            self._require_mutation_headers(idempotency_key)
            return self.server.control_api.invite_room_members(match.group(1), body, request_id, idempotency_key)

        match = re.fullmatch(r"/v1/rooms/([^/]+)/events", path)
        if method == "GET" and match:
            room_id = match.group(1)
            after = self._query_int(query, "after", 0)
            limit = min(self._query_int(query, "limit", 100), 1000)
            return self.server.control_api.get_events(room_id, request_id, after=after, limit=limit)

        match = re.fullmatch(r"/v1/rooms/([^/]+)/tasks", path)
        if method == "POST" and match:
            self._require_dispatcher(role_token)
            self._require_mutation_headers(idempotency_key)
            return self.server.control_api.create_task(match.group(1), body, request_id, idempotency_key)

        match = re.fullmatch(r"/v1/rooms/([^/]+)/close", path)
        if method == "POST" and match:
            self._require_dispatcher(role_token)
            self._require_mutation_headers(idempotency_key)
            return self.server.control_api.close_room(match.group(1), request_id, idempotency_key)

        match = re.fullmatch(r"/v1/rooms/([^/]+)/archive", path)
        if method == "POST" and match:
            self._require_dispatcher(role_token)
            self._require_mutation_headers(idempotency_key)
            return self.server.control_api.archive_room(match.group(1), request_id, idempotency_key)

        match = re.fullmatch(r"/v1/rooms/([^/]+)", path)
        if method == "GET" and match:
            return self.server.control_api.get_room(match.group(1), request_id)

        if method == "POST" and path == "/v1/rooms":
            self._require_dispatcher(role_token)
            return self.server.control_api.create_room(ensure_object(body), request_id)

        match = re.fullmatch(r"/v1/tasks/([^/]+)/cancel", path)
        if method == "POST" and match:
            self._require_dispatcher(role_token)
            self._require_mutation_headers(idempotency_key)
            return self.server.control_api.cancel_task(match.group(1), request_id, idempotency_key)

        match = re.fullmatch(r"/v1/tasks/([^/]+)", path)
        if method == "GET" and match:
            return self.server.control_api.get_task(match.group(1), request_id)

        match = re.fullmatch(r"/v1/adapter/rooms/([^/]+)/join", path)
        if method == "POST" and match:
            self._require_mutation_headers(idempotency_key)
            self._require_role_token(role_token)
            role_id = self._required_role_id()
            return self.server.role_api.join_room(match.group(1), body, role_id, role_token, request_id, idempotency_key)

        match = re.fullmatch(r"/v1/adapter/rooms/([^/]+)/heartbeat", path)
        if method == "POST" and match:
            self._require_role_token(role_token)
            role_id = self._required_role_id()
            return self.server.role_api.heartbeat_room_membership(match.group(1), body, role_id, role_token, request_id)

        match = re.fullmatch(r"/v1/adapter/roles/([^/]+)/heartbeat", path)
        if method == "POST" and match:
            self._require_role_token(role_token)
            return self.server.role_api.heartbeat_role(match.group(1), body, request_id, role_token)

        match = re.fullmatch(r"/v1/adapter/roles/([^/]+)/inbox", path)
        if method == "GET" and match:
            self._require_role_token(role_token)
            return self.server.role_api.get_inbox(match.group(1), request_id, role_token)

        match = re.fullmatch(r"/v1/adapter/roles/([^/]+)/inbox/(\d+)/ack", path)
        if method == "POST" and match:
            self._require_role_token(role_token)
            return self.server.role_api.ack_inbox(match.group(1), int(match.group(2)), request_id, role_token)

        match = re.fullmatch(r"/v1/adapter/tasks/([^/]+)/accept", path)
        if method == "POST" and match:
            self._require_mutation_headers(idempotency_key)
            self._require_role_token(role_token)
            role_id = self._required_role_id()
            return self.server.role_api.accept_task(match.group(1), body, role_id, role_token, request_id, idempotency_key)

        match = re.fullmatch(r"/v1/adapter/tasks/([^/]+)/heartbeat", path)
        if method == "POST" and match:
            self._require_role_token(role_token)
            role_id = self._required_role_id()
            return self.server.role_api.heartbeat_task(match.group(1), body, role_id, role_token, request_id, idempotency_key)

        match = re.fullmatch(r"/v1/adapter/tasks/([^/]+)/result", path)
        if method == "POST" and match:
            self._require_mutation_headers(idempotency_key)
            self._require_role_token(role_token)
            role_id = self._required_role_id()
            return self.server.role_api.submit_result(match.group(1), body, role_id, role_token, request_id, idempotency_key)

        match = re.fullmatch(r"/v1/adapter/tasks/([^/]+)/children", path)
        if method == "POST" and match:
            self._require_mutation_headers(idempotency_key)
            self._require_role_token(role_token)
            role_id = self._required_role_id()
            return self.server.role_api.create_children(match.group(1), body, role_id, role_token, request_id, idempotency_key)

        raise ServiceError("route not found", code="not_found", status_code=404)

    def _path_and_query(self) -> tuple[str, dict[str, list[str]]]:
        split = urlsplit(self.path)
        return split.path, parse_qs(split.query, keep_blank_values=True)

    def _read_json_body(self) -> Any:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ServiceError("invalid Content-Length", code="invalid_request", status_code=400) from exc
        if length < 0 or length > self.server.service.config.http_max_body_bytes:
            raise ServiceError("request body is too large", code="payload_too_large", status_code=413)
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ServiceError("request body must be valid JSON", code="invalid_json", status_code=400) from exc

    @staticmethod
    def _bearer_token(authorization: str | None) -> str | None:
        if not authorization:
            return None
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return None
        return token.strip()

    def _require_dispatcher(self, token: str | None) -> None:
        self.service._authenticate_dispatcher(token)

    @staticmethod
    def _require_mutation_headers(idempotency_key: str | None) -> None:
        if not idempotency_key:
            raise ServiceError("Idempotency-Key is required", code="missing_idempotency_key", status_code=400)

    def _require_role_token(self, token: str | None) -> None:
        # role_auth_by_name 开启时只按 X-Role-ID 鉴权；否则要求 Bearer token。
        if not self.service.config.role_auth_by_name and not token:
            raise ServiceError("Authorization Bearer token is required", code="unauthorized", status_code=401)

    def _required_role_id(self) -> str:
        role_id = self.headers.get("X-Role-ID")
        if not role_id:
            raise ServiceError("X-Role-ID is required for adapter task calls", code="missing_role_id", status_code=400)
        return role_id

    @staticmethod
    def _query_int(query: dict[str, list[str]], key: str, default: int) -> int:
        value = query.get(key, [str(default)])[0]
        try:
            parsed = int(value)
        except ValueError as exc:
            raise ServiceError(f"query parameter {key} must be an integer", code="invalid_request", status_code=400) from exc
        if parsed < 0:
            raise ServiceError(f"query parameter {key} must not be negative", code="invalid_request", status_code=400)
        return parsed

    def _write_json(self, status: int, body: dict[str, Any], *, head_only: bool = False) -> None:
        encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("X-Request-ID", str(body.get("request_id", "")))
        self.end_headers()
        if not head_only:
            self.wfile.write(encoded)

    def _serve_static(self, path: str, *, head_only: bool = False) -> bool:
        static_root = Path(__file__).with_name("static").resolve()
        asset_name = {
            "/": "index.html",
            "/admin": "index.html",
            "/admin/": "index.html",
            "/static/index.html": "index.html",
            "/static/styles.css": "styles.css",
            "/static/app.js": "app.js",
        }.get(path)
        if asset_name is None:
            return False
        asset_path = (static_root / asset_name).resolve()
        if static_root not in asset_path.parents and asset_path != static_root:
            self.send_error(404)
            return True
        try:
            content = asset_path.read_bytes()
        except OSError:
            self.send_error(404)
            return True
        content_type = mimetypes.guess_type(str(asset_path))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8" if content_type.startswith(("text/", "application/javascript")) else content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; font-src 'self'")
        self.end_headers()
        if not head_only:
            self.wfile.write(content)
        return True

    def _shutdown_server(self) -> None:
        self.server.shutdown()


def serve(config: Config | None = None) -> None:
    config = config or Config.from_env()
    service = MeetingRoomService(config)
    service.start_background()
    server = MeetingRoomHTTPServer((config.host, config.port), service)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        service.close()
