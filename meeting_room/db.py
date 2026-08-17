from __future__ import annotations

import contextlib
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Iterator


SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    project_dir TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS rooms (
    room_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    project_id TEXT REFERENCES projects(project_id),
    metadata_json TEXT NOT NULL,
    initiated_chat_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    close_requested_at REAL,
    close_deadline REAL
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    room_id TEXT NOT NULL REFERENCES rooms(room_id),
    parent_id TEXT REFERENCES tasks(task_id),
    state TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    capabilities_json TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    attempt INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL,
    depth INTEGER NOT NULL DEFAULT 0,
    assigned_role_id TEXT,
    initiated_role_id TEXT,
    initiated_chat_id TEXT,
    task_name TEXT,
    session_key TEXT,
    session_id TEXT,
    conversation_id TEXT,
    session_context_json TEXT,
    result_json TEXT,
    error_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    waiting_since REAL,
    terminal_at REAL
);

CREATE TABLE IF NOT EXISTS roles (
    role_id TEXT PRIMARY KEY,
    role_name TEXT,
    token_hash TEXT NOT NULL,
    capabilities_json TEXT NOT NULL,
    concurrency_limit INTEGER NOT NULL,
    status TEXT NOT NULL,
    role_dir TEXT,
    launch_config_id TEXT,
    last_heartbeat REAL,
    last_assigned_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS room_members (
    room_id TEXT NOT NULL REFERENCES rooms(room_id),
    role_id TEXT NOT NULL REFERENCES roles(role_id),
    status TEXT NOT NULL,
    invitation_id TEXT NOT NULL UNIQUE,
    invitation_payload_json TEXT NOT NULL,
    invited_at REAL NOT NULL,
    joined_at REAL,
    last_heartbeat REAL,
    session_key TEXT,
    session_id TEXT,
    conversation_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (room_id, role_id)
);

CREATE TABLE IF NOT EXISTS leases (
    lease_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    room_id TEXT NOT NULL REFERENCES rooms(room_id),
    role_id TEXT NOT NULL REFERENCES roles(role_id),
    state TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    offered_at REAL NOT NULL,
    accepted_at REAL,
    expires_at REAL NOT NULL,
    last_heartbeat REAL,
    released_at REAL,
    reason TEXT
);

CREATE TABLE IF NOT EXISTS outbox (
    outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    room_id TEXT NOT NULL REFERENCES rooms(room_id),
    target_role_id TEXT,
    aggregate_id TEXT,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at REAL NOT NULL,
    claimed_at REAL,
    delivered_at REAL,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL REFERENCES rooms(room_id),
    task_id TEXT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    request_id TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotencies (
    route TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response_status INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    request_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (route, idempotency_key)
);

CREATE TABLE IF NOT EXISTS launch_configs (
    launch_config_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    launch_method TEXT NOT NULL,
    model TEXT,
    base_url TEXT,
    api_key TEXT,
    thinking_effort TEXT,
    extra_args_json TEXT,
    is_default INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    description TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_room_created ON tasks(room_id, created_at, task_id);
CREATE INDEX IF NOT EXISTS idx_tasks_ready ON tasks(state, priority DESC, created_at, task_id);
CREATE INDEX IF NOT EXISTS idx_room_members_status ON room_members(room_id, status, role_id);
CREATE INDEX IF NOT EXISTS idx_room_members_role ON room_members(role_id, status, room_id);
CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_id);
CREATE INDEX IF NOT EXISTS idx_leases_active ON leases(state, expires_at);
CREATE INDEX IF NOT EXISTS idx_leases_task ON leases(task_id, state);
CREATE INDEX IF NOT EXISTS idx_leases_role ON leases(role_id, state);
CREATE INDEX IF NOT EXISTS idx_outbox_role_state ON outbox(target_role_id, status, outbox_id);
CREATE INDEX IF NOT EXISTS idx_outbox_state_claim ON outbox(status, claimed_at);
CREATE INDEX IF NOT EXISTS idx_events_room ON events(room_id, event_id);
"""


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        self._anchor: sqlite3.Connection | None = None
        if self.path == ":memory:":
            self._dsn = f"file:meeting_room_{uuid.uuid4().hex}?mode=memory&cache=shared"
            self._uri = True
        else:
            db_path = Path(self.path).expanduser().resolve()
            db_path.parent.mkdir(parents=True, exist_ok=True)
            self.path = str(db_path)
            self._dsn = self.path
            self._uri = False
        self.initialize()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self._dsn,
            uri=self._uri,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
        return connection

    def initialize(self) -> None:
        with self._lock:
            if self._uri and self._anchor is None:
                self._anchor = self.connect()
            connection = self._anchor or self.connect()
            try:
                connection.executescript(SCHEMA)
                self._migrate(connection)
            finally:
                if connection is not self._anchor:
                    connection.close()


    @staticmethod
    def _migrate(connection: sqlite3.Connection) -> None:
        """对已有 MVP 数据库补充新增字段与新表。"""
        def add_columns(table: str, additions: dict[str, str]) -> None:
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}
            for name, definition in additions.items():
                if name not in columns:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

        add_columns("tasks", {
            "session_key": "TEXT",
            "session_id": "TEXT",
            "conversation_id": "TEXT",
            "session_context_json": "TEXT",
            "initiated_role_id": "TEXT",
            "initiated_chat_id": "TEXT",
            "task_name": "TEXT",
        })
        add_columns("rooms", {
            "initiated_chat_id": "TEXT",
            "project_id": "TEXT REFERENCES projects(project_id)",
        })
        add_columns("roles", {
            "role_name": "TEXT",
            "role_dir": "TEXT",
            "launch_config_id": "TEXT",
        })

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    @contextlib.contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            yield connection
        finally:
            connection.close()

    def close(self) -> None:
        with self._lock:
            if self._anchor is not None:
                self._anchor.close()
                self._anchor = None
