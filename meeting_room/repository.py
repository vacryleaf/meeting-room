from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Iterable

from .db import Database
from .models import Event, LaunchConfig, Lease, Project, Role, Room, RoomMember, Task, extract_conversation_id, extract_task_name
from .state_machine import ROOM_ARCHIVED, assert_room_transition


def now() -> float:
    import time
    return time.time()


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def request_hash(value: Any) -> str:
    return hashlib.sha256(dumps(value).encode("utf-8")).hexdigest()


class NotFoundError(LookupError):
    pass


class ConflictError(RuntimeError):
    pass


class Repository:
    def __init__(self, database: Database) -> None:
        self.db = database

    def upsert_project(self, project_dir: str, timestamp: float) -> Project:
        """按绝对目录 upsert 项目记录：无则自动创建（project_id=目录 basename），有则复用。"""
        path = str(project_dir)
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM projects WHERE project_dir=?", (path,)).fetchone()
            if existing is None:
                name = Path(path).name or "unknown"
                conn.execute(
                    "INSERT INTO projects(project_id,project_dir,name,created_at,updated_at) VALUES(?,?,?,?,?)",
                    (name, path, name, timestamp, timestamp),
                )
                return Project(name, path, name, timestamp, timestamp)
            conn.execute("UPDATE projects SET updated_at=? WHERE project_dir=?", (timestamp, path))
            return Project.from_row(existing)

    def get_project(self, project_id: str, conn: sqlite3.Connection | None = None) -> Project:
        own = conn is None
        context = None
        if own:
            context = self.db.read()
            conn = context.__enter__()
        try:
            row = conn.execute("SELECT * FROM projects WHERE project_id=?", (project_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"project not found: {project_id}")
            return Project.from_row(row)
        finally:
            if own:
                context.__exit__(None, None, None)

    def list_projects(self, conn: sqlite3.Connection | None = None) -> list[Project]:
        own = conn is None
        context = None
        if own:
            context = self.db.read()
            conn = context.__enter__()
        try:
            rows = conn.execute("SELECT * FROM projects ORDER BY created_at, project_id").fetchall()
            return [Project.from_row(row) for row in rows]
        finally:
            if own:
                context.__exit__(None, None, None)

    def create_room(self, metadata: dict[str, Any], request_id: str, timestamp: float | None = None, room_id: str | None = None, initiated_chat_id: str | None = None, project_id: str | None = None) -> Room:
        timestamp = now() if timestamp is None else timestamp
        room_id = room_id or f"room_{uuid.uuid4().hex}"
        with self.db.transaction() as conn:
            if project_id is not None:
                self.get_project(project_id, conn)
            conn.execute(
                "INSERT INTO rooms(room_id,status,project_id,metadata_json,initiated_chat_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (room_id, "OPEN", project_id, dumps(metadata), initiated_chat_id, timestamp, timestamp),
            )
            self.record_event_tx(conn, room_id, None, "ROOM_CREATED", {"room": room_id}, request_id, timestamp)
        return self.get_room(room_id)

    def get_room(self, room_id: str, conn: sqlite3.Connection | None = None) -> Room:
        if conn is None:
            with self.db.read() as read_conn:
                return self.get_room(room_id, read_conn)
        row = conn.execute("SELECT * FROM rooms WHERE room_id=?", (room_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"room not found: {room_id}")
        return Room.from_row(row)

    def list_rooms(self, conn: sqlite3.Connection | None = None) -> list[Room]:
        own = conn is None
        context = None
        if own:
            context = self.db.read()
            conn = context.__enter__()
        try:
            rows = conn.execute(
                "SELECT * FROM rooms WHERE status!='ARCHIVED' ORDER BY created_at DESC, room_id DESC"
            ).fetchall()
            return [Room.from_row(row) for row in rows]
        finally:
            if own:
                context.__exit__(None, None, None)

    def list_events(self, room_id: str, *, after: int = 0, limit: int = 100) -> list[Event]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE room_id=? AND event_id>? ORDER BY event_id LIMIT ?",
                (room_id, after, limit),
            ).fetchall()
        return [Event.from_row(row) for row in rows]

    def close_room(self, room_id: str, request_id: str, deadline: float, timestamp: float | None = None) -> Room:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            room = self.get_room(room_id, conn)
            if room.status == "CLOSED":
                return room
            if room.status == "OPEN":
                conn.execute(
                    "UPDATE rooms SET status='DRAINING', close_requested_at=?, close_deadline=?, updated_at=? WHERE room_id=?",
                    (timestamp, deadline, timestamp, room_id),
                )
                self.record_event_tx(conn, room_id, None, "ROOM_DRAINING", {"deadline": deadline}, request_id, timestamp)
            elif room.status != "DRAINING":
                raise ConflictError(f"room cannot close from {room.status}")
        return self.get_room(room_id)

    def mark_room_closed(self, room_id: str, request_id: str, reason: str, timestamp: float | None = None) -> Room:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            room = self.get_room(room_id, conn)
            if room.status == "CLOSED":
                return room
            if room.status != "DRAINING":
                raise ConflictError(f"room cannot become closed from {room.status}")
            conn.execute("UPDATE rooms SET status='CLOSED', updated_at=? WHERE room_id=?", (timestamp, room_id))
            self.record_event_tx(conn, room_id, None, "ROOM_CLOSED", {"reason": reason}, request_id, timestamp)
        return self.get_room(room_id)

    def archive_room(self, room_id: str, request_id: str, timestamp: float | None = None) -> Room:
        """归档已关闭会议室：状态置 ARCHIVED，默认列表不再展示，数据保留。"""
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            room = self.get_room(room_id, conn)
            if room.status == ROOM_ARCHIVED:
                return room
            assert_room_transition(room.status, ROOM_ARCHIVED)
            conn.execute("UPDATE rooms SET status='ARCHIVED', updated_at=? WHERE room_id=?", (timestamp, room_id))
            self.record_event_tx(conn, room_id, None, "ROOM_ARCHIVED", {"room": room_id}, request_id, timestamp)
        return self.get_room(room_id)

    def drain_open_rooms(self, request_id: str, deadline: float, timestamp: float | None = None) -> list[Room]:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            rows = conn.execute("SELECT room_id FROM rooms WHERE status='OPEN' ORDER BY room_id").fetchall()
            for row in rows:
                room_id = row["room_id"]
                conn.execute(
                    "UPDATE rooms SET status='DRAINING', close_requested_at=?, close_deadline=?, updated_at=? WHERE room_id=?",
                    (timestamp, deadline, timestamp, room_id),
                )
                self.record_event_tx(conn, room_id, None, "ROOM_DRAINING", {"deadline": deadline, "reason": "service_drain"}, request_id, timestamp)
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM rooms WHERE status='DRAINING' ORDER BY room_id").fetchall()
        return [Room.from_row(row) for row in rows]

    def create_task(
        self,
        room_id: str,
        parent_id: str | None,
        payload: dict[str, Any],
        capabilities: Iterable[str],
        priority: int,
        max_attempts: int,
        depth: int,
        request_id: str,
        timestamp: float | None = None,
        task_id: str | None = None,
        initiated_role_id: str | None = None,
        initiated_chat_id: str | None = None,
    ) -> Task:
        timestamp = now() if timestamp is None else timestamp
        task_id = task_id or f"task_{uuid.uuid4().hex}"
        capability_list = sorted(set(capabilities))
        task_name = extract_task_name(payload)
        with self.db.transaction() as conn:
            room = self.get_room(room_id, conn)
            if room.status != "OPEN":
                raise ConflictError(f"room is {room.status}; new tasks are not accepted")
            if parent_id is not None:
                parent = self.get_task(parent_id, conn)
                if parent.room_id != room_id:
                    raise ConflictError("parent task belongs to another room")
            conn.execute(
                """
                INSERT INTO tasks(task_id,room_id,parent_id,state,payload_json,capabilities_json,priority,attempt,max_attempts,depth,conversation_id,task_name,initiated_role_id,initiated_chat_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (task_id, room_id, parent_id, "NEW", dumps(payload), dumps(capability_list), priority, 0, max_attempts, depth, extract_conversation_id(payload), task_name, initiated_role_id, initiated_chat_id, timestamp, timestamp),
            )
            self.record_event_tx(conn, room_id, task_id, "TASK_CREATED", {"parent_id": parent_id, "depth": depth}, request_id, timestamp)
            conn.execute("UPDATE tasks SET state='READY', updated_at=? WHERE task_id=?", (timestamp, task_id))
            self.record_event_tx(conn, room_id, task_id, "TASK_READY", {}, request_id, timestamp)
        return self.get_task(task_id)

    def get_task(self, task_id: str, conn: sqlite3.Connection | None = None) -> Task:
        if conn is None:
            with self.db.read() as read_conn:
                return self.get_task(task_id, read_conn)
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"task not found: {task_id}")
        return Task.from_row(row)

    def list_tasks(self, room_id: str, *, parent_id: str | None = None, conn: sqlite3.Connection | None = None) -> list[Task]:
        own = conn is None
        if own:
            context = self.db.read()
            conn = context.__enter__()
        try:
            if parent_id is None:
                rows = conn.execute("SELECT * FROM tasks WHERE room_id=? ORDER BY created_at, task_id", (room_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM tasks WHERE room_id=? AND parent_id=? ORDER BY created_at, task_id", (room_id, parent_id)).fetchall()
            return [Task.from_row(row) for row in rows]
        finally:
            if own:
                context.__exit__(None, None, None)

    def update_task_session(
        self,
        task_id: str,
        request_id: str,
        *,
        session_key: str | None = None,
        session_id: str | None = None,
        conversation_id: str | None = None,
        session_context: dict[str, Any] | None = None,
        timestamp: float | None = None,
    ) -> Task:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            task = self.get_task(task_id, conn)
            conn.execute(
                """UPDATE tasks SET session_key=COALESCE(?,session_key), session_id=COALESCE(?,session_id), conversation_id=COALESCE(?,conversation_id), session_context_json=COALESCE(?,session_context_json), updated_at=? WHERE task_id=?""",
                (session_key, session_id, conversation_id, dumps(session_context) if session_context is not None else None, timestamp, task_id),
            )
            self.record_event_tx(conn, task.room_id, task_id, "TASK_SESSION_UPDATED", {"session_key": session_key, "session_id": session_id, "conversation_id": conversation_id}, request_id, timestamp)
        return self.get_task(task_id)

    def transition_task(
        self,
        task_id: str,
        state: str,
        request_id: str,
        *,
        timestamp: float | None = None,
        result: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        assigned_role_id: str | None = None,
        clear_assigned_role: bool = False,
        waiting_since: float | None = None,
        terminal: bool = False,
        event_type: str | None = None,
        event_payload: dict[str, Any] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> Task:
        timestamp = now() if timestamp is None else timestamp
        own = conn is None
        context = None
        if own:
            context = self.db.transaction()
            conn = context.__enter__()
        try:
            task = self.get_task(task_id, conn)
            from .state_machine import assert_task_transition
            assert_task_transition(task.state, state)
            new_assigned = None if clear_assigned_role else (assigned_role_id if assigned_role_id is not None else task.assigned_role_id)
            new_terminal_at = timestamp if terminal else task.terminal_at
            conn.execute(
                """
                UPDATE tasks
                SET state=?, updated_at=?, result_json=?, error_json=?, assigned_role_id=?, waiting_since=?, terminal_at=?
                WHERE task_id=?
                """,
                (
                    state, timestamp,
                    dumps(result) if result is not None else (dumps(task.result) if task.result is not None else None),
                    dumps(error) if error is not None else (dumps(task.error) if task.error is not None else None),
                    new_assigned, waiting_since, new_terminal_at, task_id,
                ),
            )
            self.record_event_tx(conn, task.room_id, task_id, event_type or f"TASK_{state}", event_payload or {}, request_id, timestamp)
            updated = self.get_task(task_id, conn)
            if own:
                context.__exit__(None, None, None)
                context = None
            return updated
        except BaseException:
            if own and context is not None:
                context.__exit__(*__import__("sys").exc_info())
                context = None
            raise

    def update_task_payload(self, task_id: str, payload: dict[str, Any], request_id: str, timestamp: float | None = None) -> Task:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            task = self.get_task(task_id, conn)
            conn.execute("UPDATE tasks SET payload_json=?, updated_at=? WHERE task_id=?", (dumps(payload), timestamp, task_id))
            self.record_event_tx(conn, task.room_id, task_id, "TASK_UPDATED", {}, request_id, timestamp)
        return self.get_task(task_id)

    def create_room_invitations(
        self,
        room_id: str,
        invitations: list[dict[str, Any]],
        request_id: str,
        timestamp: float,
        *,
        dispatch_to_role_ids: set[str] | None = None,
    ) -> list[RoomMember]:
        with self.db.transaction() as conn:
            room = self.get_room(room_id, conn)
            if room.status != "OPEN":
                raise ConflictError("room is not open")
            created: list[RoomMember] = []
            for invitation in invitations:
                role_id = invitation["role_id"]
                self.get_role(role_id, conn)
                existing = conn.execute("SELECT * FROM room_members WHERE room_id=? AND role_id=?", (room_id, role_id)).fetchone()
                if existing is not None and existing["status"] == "JOINED":
                    raise ConflictError(f"role is already a member of this room: {role_id}")
                invitation_id = invitation["invitation_id"]
                payload = invitation["invitation_payload"]
                session_key = invitation.get("session_key")
                if existing is None:
                    conn.execute(
                        """INSERT INTO room_members(room_id,role_id,status,invitation_id,invitation_payload_json,invited_at,created_at,updated_at,session_key)
                        VALUES(?,?,?,?,?,?,?,?,?)""",
                        (room_id, role_id, "INVITED", invitation_id, dumps(payload), timestamp, timestamp, timestamp, session_key),
                    )
                else:
                    conn.execute(
                        """UPDATE room_members SET status='INVITED', invitation_id=?, invitation_payload_json=?, invited_at=?, joined_at=NULL, last_heartbeat=NULL, session_key=?, session_id=NULL, conversation_id=NULL, updated_at=?
                        WHERE room_id=? AND role_id=?""",
                        (invitation_id, dumps(payload), timestamp, session_key, timestamp, room_id, role_id),
                    )
                member = self.get_room_member(room_id, role_id, conn)
                self.record_event_tx(conn, room_id, None, "ROLE_INVITED", {"role_id": role_id, "invitation_id": invitation_id, "session_key": session_key}, request_id, timestamp)
                if dispatch_to_role_ids is None or role_id in dispatch_to_role_ids:
                    self.insert_outbox_tx(
                        conn,
                        dedupe_key=f"invitation:{invitation_id}",
                        kind="ROOM_INVITATION",
                        room_id=room_id,
                        target_role_id=role_id,
                        aggregate_id=invitation_id,
                        payload={"room": room.to_dict(), "member": member.to_dict()},
                        timestamp=timestamp,
                    )
                created.append(member)
            return created

    def get_room_member(self, room_id: str, role_id: str, conn: sqlite3.Connection | None = None) -> RoomMember:
        if conn is None:
            with self.db.read() as read_conn:
                return self.get_room_member(room_id, role_id, read_conn)
        row = conn.execute("SELECT * FROM room_members WHERE room_id=? AND role_id=?", (room_id, role_id)).fetchone()
        if row is None:
            raise NotFoundError(f"room member not found: {room_id}/{role_id}")
        return RoomMember.from_row(row)

    def list_room_members(self, room_id: str, conn: sqlite3.Connection | None = None) -> list[RoomMember]:
        own = conn is None
        context = None
        if own:
            context = self.db.read()
            conn = context.__enter__()
        try:
            rows = conn.execute("SELECT * FROM room_members WHERE room_id=? ORDER BY created_at, role_id", (room_id,)).fetchall()
            return [RoomMember.from_row(row) for row in rows]
        finally:
            if own:
                context.__exit__(None, None, None)

    def list_role_members(self, role_id: str, conn: sqlite3.Connection | None = None) -> list[RoomMember]:
        own = conn is None
        context = None
        if own:
            context = self.db.read()
            conn = context.__enter__()
        try:
            rows = conn.execute("SELECT * FROM room_members WHERE role_id=? ORDER BY created_at, room_id", (role_id,)).fetchall()
            return [RoomMember.from_row(row) for row in rows]
        finally:
            if own:
                context.__exit__(None, None, None)

    def list_active_leases_for_role(self, role_id: str, conn: sqlite3.Connection | None = None) -> list[Lease]:
        own = conn is None
        context = None
        if own:
            context = self.db.read()
            conn = context.__enter__()
        try:
            rows = conn.execute("SELECT * FROM leases WHERE role_id=? AND state IN ('OFFERED','ACCEPTED') ORDER BY offered_at", (role_id,)).fetchall()
            return [Lease.from_row(row) for row in rows]
        finally:
            if own:
                context.__exit__(None, None, None)

    def upsert_room_member(
        self,
        room_id: str,
        role_id: str,
        invitation_id: str,
        invitation_payload: dict[str, Any],
        timestamp: float,
        *,
        session_key: str | None = None,
    ) -> RoomMember:
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM room_members WHERE room_id=? AND role_id=?", (room_id, role_id)).fetchone()
            if existing is None:
                conn.execute(
                    """INSERT INTO room_members(room_id,role_id,status,invitation_id,invitation_payload_json,invited_at,created_at,updated_at,session_key)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                    (room_id, role_id, "INVITED", invitation_id, dumps(invitation_payload), timestamp, timestamp, timestamp, session_key),
                )
            else:
                if existing["status"] == "JOINED":
                    raise ConflictError("role is already a member of this room")
                conn.execute(
                    """UPDATE room_members SET status='INVITED', invitation_id=?, invitation_payload_json=?, invited_at=?, updated_at=?, session_key=?
                    WHERE room_id=? AND role_id=?""",
                    (invitation_id, dumps(invitation_payload), timestamp, timestamp, session_key, room_id, role_id),
                )
        return self.get_room_member(room_id, role_id)

    def join_room_member(
        self,
        room_id: str,
        role_id: str,
        invitation_id: str,
        request_id: str,
        timestamp: float,
        *,
        session_key: str | None = None,
        session_id: str | None = None,
        conversation_id: str | None = None,
    ) -> RoomMember:
        with self.db.transaction() as conn:
            member = self.get_room_member(room_id, role_id, conn)
            if member.status == "REVOKED":
                raise ConflictError("room invitation is revoked")
            if member.invitation_id != invitation_id:
                raise ConflictError("invitation_id does not match the active room invitation")
            conn.execute(
                """UPDATE room_members SET status='JOINED', joined_at=COALESCE(joined_at,?), last_heartbeat=?, session_key=COALESCE(?,session_key), session_id=COALESCE(?,session_id), conversation_id=COALESCE(?,conversation_id), updated_at=?
                WHERE room_id=? AND role_id=?""",
                (timestamp, timestamp, session_key, session_id, conversation_id, timestamp, room_id, role_id),
            )
            conn.execute(
                """UPDATE outbox SET status='DELIVERED', delivered_at=COALESCE(delivered_at,?), updated_at=?
                WHERE dedupe_key=? AND target_role_id=? AND status IN ('PENDING','PROCESSING')""",
                (timestamp, timestamp, f"invitation:{invitation_id}", role_id),
            )
            self.record_event_tx(conn, room_id, None, "ROLE_JOINED_ROOM", {"role_id": role_id, "invitation_id": invitation_id, "session_key": session_key, "session_id": session_id, "conversation_id": conversation_id}, request_id, timestamp)
        return self.get_room_member(room_id, role_id)

    def ensure_joined_member(
        self,
        conn: sqlite3.Connection,
        room_id: str,
        role_id: str,
        invitation_payload: dict[str, Any],
        *,
        session_key: str,
        session_id: str,
        conversation_id: str,
        timestamp: float,
    ) -> None:
        """在调用方事务（conn）内幂等确保 room+role 为 JOINED 房间成员（供调度按房间成员选角）；不自行开启事务。"""
        existing = conn.execute("SELECT * FROM room_members WHERE room_id=? AND role_id=?", (room_id, role_id)).fetchone()
        invitation_id = f"invite_provision_{uuid.uuid4().hex}"
        if existing is None:
            conn.execute(
                """INSERT INTO room_members(room_id,role_id,status,invitation_id,invitation_payload_json,invited_at,joined_at,last_heartbeat,session_key,session_id,conversation_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (room_id, role_id, "JOINED", invitation_id, dumps(invitation_payload), timestamp, timestamp, timestamp, session_key, session_id, conversation_id, timestamp, timestamp),
            )
        elif existing["status"] != "JOINED":
            conn.execute(
                """UPDATE room_members SET status='JOINED', invitation_id=?, invitation_payload_json=?, joined_at=COALESCE(joined_at,?), last_heartbeat=?, session_key=?, session_id=?, conversation_id=?, updated_at=?
                WHERE room_id=? AND role_id=?""",
                (invitation_id, dumps(invitation_payload), timestamp, timestamp, session_key, session_id, conversation_id, timestamp, room_id, role_id),
            )

    def heartbeat_room_member(
        self,
        room_id: str,
        role_id: str,
        request_id: str,
        timestamp: float,
        *,
        session_key: str | None = None,
        session_id: str | None = None,
        conversation_id: str | None = None,
    ) -> RoomMember:
        with self.db.transaction() as conn:
            member = self.get_room_member(room_id, role_id, conn)
            if member.status != "JOINED":
                raise ConflictError("role has not joined this room")
            conn.execute(
                """UPDATE room_members SET last_heartbeat=?, session_key=COALESCE(?,session_key), session_id=COALESCE(?,session_id), conversation_id=COALESCE(?,conversation_id), updated_at=?
                WHERE room_id=? AND role_id=?""",
                (timestamp, session_key, session_id, conversation_id, timestamp, room_id, role_id),
            )
        return self.get_room_member(room_id, role_id)

    def update_room_member_session(
        self,
        room_id: str,
        role_id: str,
        *,
        session_key: str | None = None,
        session_id: str | None = None,
        conversation_id: str | None = None,
        timestamp: float | None = None,
    ) -> RoomMember:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            self.get_room_member(room_id, role_id, conn)
            conn.execute(
                """UPDATE room_members SET session_key=COALESCE(?,session_key), session_id=COALESCE(?,session_id), conversation_id=COALESCE(?,conversation_id), updated_at=?
                WHERE room_id=? AND role_id=?""",
                (session_key, session_id, conversation_id, timestamp, room_id, role_id),
            )
        return self.get_room_member(room_id, role_id)

    def joined_role_ids(self, room_id: str, conn: sqlite3.Connection | None = None) -> set[str]:
        if conn is None:
            with self.db.read() as read_conn:
                return self.joined_role_ids(room_id, read_conn)
        rows = conn.execute("SELECT role_id FROM room_members WHERE room_id=? AND status='JOINED'", (room_id,)).fetchall()
        return {row["role_id"] for row in rows}

    def get_role(self, role_id: str, conn: sqlite3.Connection | None = None) -> Role:
        if conn is None:
            with self.db.read() as read_conn:
                return self.get_role(role_id, read_conn)
        row = conn.execute("SELECT * FROM roles WHERE role_id=?", (role_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"role not found: {role_id}")
        return Role.from_row(row)

    def upsert_role(
        self,
        role_id: str,
        token_hash: str,
        capabilities: Iterable[str],
        concurrency_limit: int,
        timestamp: float | None = None,
        *,
        role_name: str | None = None,
        role_dir: str | None = None,
        launch_config_id: str | None = None,
    ) -> Role:
        timestamp = now() if timestamp is None else timestamp
        capability_list = sorted(set(capabilities))
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT role_id FROM roles WHERE role_id=?", (role_id,)).fetchone()
            if existing:
                conn.execute(
                    """UPDATE roles SET token_hash=?, capabilities_json=?, concurrency_limit=?, role_name=COALESCE(?,role_name), role_dir=COALESCE(?,role_dir), launch_config_id=COALESCE(?,launch_config_id), updated_at=? WHERE role_id=?""",
                    (token_hash, dumps(capability_list), concurrency_limit, role_name, role_dir, launch_config_id, timestamp, role_id),
                )
            else:
                conn.execute(
                    """INSERT INTO roles(role_id,role_name,token_hash,capabilities_json,concurrency_limit,status,role_dir,launch_config_id,last_heartbeat,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (role_id, role_name, token_hash, dumps(capability_list), concurrency_limit, "OFFLINE", role_dir, launch_config_id, None, timestamp, timestamp),
                )
        return self.get_role(role_id)

    def provision_role(
        self,
        conn: sqlite3.Connection,
        *,
        role_id: str,
        token_hash: str,
        capabilities: Iterable[str],
        concurrency_limit: int,
        timestamp: float,
        role_name: str | None,
        role_dir: str | None,
        launch_config_id: str | None,
    ) -> None:
        """在调用方事务（conn）内幂等写入自动开通角色，状态置 IDLE 以便调度选中；不自行开启事务。"""
        capability_list = sorted(set(capabilities))
        existing = conn.execute("SELECT role_id FROM roles WHERE role_id=?", (role_id,)).fetchone()
        if existing:
            conn.execute(
                """UPDATE roles SET token_hash=?, capabilities_json=?, concurrency_limit=?, role_name=COALESCE(?,role_name), role_dir=COALESCE(?,role_dir), launch_config_id=COALESCE(?,launch_config_id), status='IDLE', updated_at=? WHERE role_id=?""",
                (token_hash, dumps(capability_list), concurrency_limit, role_name, role_dir, launch_config_id, timestamp, role_id),
            )
        else:
            conn.execute(
                """INSERT INTO roles(role_id,role_name,token_hash,capabilities_json,concurrency_limit,status,role_dir,launch_config_id,last_heartbeat,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (role_id, role_name, token_hash, dumps(capability_list), concurrency_limit, "IDLE", role_dir, launch_config_id, None, timestamp, timestamp),
            )

    def heartbeat_role(self, role_id: str, capabilities: Iterable[str] | None, concurrency_limit: int | None, timestamp: float | None = None) -> Role:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            role = self.get_role(role_id, conn)
            updated_capabilities = sorted(set(capabilities)) if capabilities is not None else list(role.capabilities)
            updated_limit = concurrency_limit if concurrency_limit is not None else role.concurrency_limit
            active = self.active_lease_count(role_id, conn)
            status = "BUSY" if active else "IDLE"
            conn.execute(
                """UPDATE roles SET capabilities_json=?, concurrency_limit=?, status=?, last_heartbeat=?, updated_at=? WHERE role_id=?""",
                (dumps(updated_capabilities), updated_limit, status, timestamp, timestamp, role_id),
            )
        return self.get_role(role_id)

    def set_role_status(self, role_id: str, status: str, timestamp: float | None = None) -> Role:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            self.get_role(role_id, conn)
            conn.execute("UPDATE roles SET status=?, updated_at=? WHERE role_id=?", (status, timestamp, role_id))
        return self.get_role(role_id)

    def list_roles(self, conn: sqlite3.Connection | None = None) -> list[Role]:
        own = conn is None
        context = None
        if own:
            context = self.db.read()
            conn = context.__enter__()
        try:
            rows = conn.execute("SELECT * FROM roles ORDER BY role_id").fetchall()
            return [Role.from_row(row) for row in rows]
        finally:
            if own:
                context.__exit__(None, None, None)

    def create_launch_config(
        self,
        *,
        name: str,
        launch_method: str,
        model: str | None,
        base_url: str | None,
        api_key: str | None,
        thinking_effort: str | None,
        extra_args: Iterable[str] = (),
        is_default: bool = False,
        enabled: bool = True,
        description: str | None = None,
        timestamp: float | None = None,
        launch_config_id: str | None = None,
    ) -> LaunchConfig:
        timestamp = now() if timestamp is None else timestamp
        launch_config_id = launch_config_id or f"launch_{uuid.uuid4().hex}"
        with self.db.transaction() as conn:
            if is_default:
                self._clear_default_launch_config_tx(conn)
            conn.execute(
                """INSERT INTO launch_configs(launch_config_id,name,launch_method,model,base_url,api_key,thinking_effort,extra_args_json,is_default,enabled,description,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (launch_config_id, name, launch_method, model, base_url, api_key, thinking_effort, dumps(list(extra_args)), 1 if is_default else 0, 1 if enabled else 0, description, timestamp, timestamp),
            )
        return self.get_launch_config(launch_config_id)

    def get_launch_config(self, launch_config_id: str, conn: sqlite3.Connection | None = None) -> LaunchConfig:
        if conn is None:
            with self.db.read() as read_conn:
                return self.get_launch_config(launch_config_id, read_conn)
        row = conn.execute("SELECT * FROM launch_configs WHERE launch_config_id=?", (launch_config_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"launch config not found: {launch_config_id}")
        return LaunchConfig.from_row(row)

    def list_launch_configs(self, conn: sqlite3.Connection | None = None) -> list[LaunchConfig]:
        own = conn is None
        context = None
        if own:
            context = self.db.read()
            conn = context.__enter__()
        try:
            rows = conn.execute("SELECT * FROM launch_configs ORDER BY is_default DESC, created_at, launch_config_id").fetchall()
            return [LaunchConfig.from_row(row) for row in rows]
        finally:
            if own:
                context.__exit__(None, None, None)

    def get_default_launch_config(self, conn: sqlite3.Connection | None = None) -> LaunchConfig | None:
        own = conn is None
        context = None
        if own:
            context = self.db.read()
            conn = context.__enter__()
        try:
            row = conn.execute("SELECT * FROM launch_configs WHERE is_default=1 AND enabled=1 ORDER BY created_at LIMIT 1").fetchone()
            return LaunchConfig.from_row(row) if row else None
        finally:
            if own:
                context.__exit__(None, None, None)

    def update_launch_config(
        self,
        launch_config_id: str,
        *,
        name: str | None = None,
        launch_method: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        thinking_effort: str | None = None,
        extra_args: Iterable[str] | None = None,
        enabled: bool | None = None,
        description: str | None = None,
        is_default: bool | None = None,
        timestamp: float | None = None,
    ) -> LaunchConfig:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            config = self.get_launch_config(launch_config_id, conn)
            if is_default:
                self._clear_default_launch_config_tx(conn)
            elif is_default is None:
                is_default = config.is_default
            conn.execute(
                """UPDATE launch_configs SET name=COALESCE(?,name), launch_method=COALESCE(?,launch_method), model=COALESCE(?,model),
                base_url=COALESCE(?,base_url), api_key=COALESCE(?,api_key), thinking_effort=COALESCE(?,thinking_effort),
                extra_args_json=COALESCE(?,extra_args_json), is_default=?, enabled=COALESCE(?,enabled), description=COALESCE(?,description), updated_at=?
                WHERE launch_config_id=?""",
                (name, launch_method, model, base_url, api_key, thinking_effort,
                 dumps(list(extra_args)) if extra_args is not None else None,
                 1 if is_default else 0, (1 if enabled else 0) if enabled is not None else None, description, timestamp, launch_config_id),
            )
        return self.get_launch_config(launch_config_id)

    def delete_launch_config(self, launch_config_id: str) -> None:
        with self.db.transaction() as conn:
            self.get_launch_config(launch_config_id, conn)
            conn.execute("DELETE FROM launch_configs WHERE launch_config_id=?", (launch_config_id,))
            conn.execute("UPDATE roles SET launch_config_id=NULL WHERE launch_config_id=?", (launch_config_id,))

    def set_default_launch_config(self, launch_config_id: str, timestamp: float | None = None) -> LaunchConfig:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            self.get_launch_config(launch_config_id, conn)
            self._clear_default_launch_config_tx(conn)
            conn.execute("UPDATE launch_configs SET is_default=1, updated_at=? WHERE launch_config_id=?", (timestamp, launch_config_id))
        return self.get_launch_config(launch_config_id)

    @staticmethod
    def _clear_default_launch_config_tx(conn: sqlite3.Connection) -> None:
        conn.execute("UPDATE launch_configs SET is_default=0 WHERE is_default=1")

    def active_lease_count(self, role_id: str, conn: sqlite3.Connection | None = None, *, project_id: str | None = None) -> int:
        if conn is None:
            with self.db.read() as read_conn:
                return self.active_lease_count(role_id, read_conn, project_id=project_id)
        if project_id is not None:
            row = conn.execute(
                """SELECT COUNT(*) AS count FROM leases l JOIN rooms r ON r.room_id=l.room_id
                WHERE l.role_id=? AND l.state IN ('OFFERED','ACCEPTED') AND r.project_id=?""",
                (role_id, project_id),
            ).fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) AS count FROM leases WHERE role_id=? AND state IN ('OFFERED','ACCEPTED')", (role_id,)).fetchone()
        return int(row["count"])

    def active_leases_for_task(self, task_id: str, conn: sqlite3.Connection | None = None) -> list[Lease]:
        own = conn is None
        context = None
        if own:
            context = self.db.read()
            conn = context.__enter__()
        try:
            rows = conn.execute("SELECT * FROM leases WHERE task_id=? AND state IN ('OFFERED','ACCEPTED') ORDER BY offered_at", (task_id,)).fetchall()
            return [Lease.from_row(row) for row in rows]
        finally:
            if own:
                context.__exit__(None, None, None)

    def get_lease(self, lease_id: str, conn: sqlite3.Connection | None = None) -> Lease:
        if conn is None:
            with self.db.read() as read_conn:
                return self.get_lease(lease_id, read_conn)
        row = conn.execute("SELECT * FROM leases WHERE lease_id=?", (lease_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"lease not found: {lease_id}")
        return Lease.from_row(row)

    def get_active_lease_for_task(self, task_id: str, conn: sqlite3.Connection | None = None) -> Lease | None:
        if conn is None:
            with self.db.read() as read_conn:
                return self.get_active_lease_for_task(task_id, read_conn)
        row = conn.execute("SELECT * FROM leases WHERE task_id=? AND state IN ('OFFERED','ACCEPTED') ORDER BY offered_at DESC LIMIT 1", (task_id,)).fetchone()
        return Lease.from_row(row) if row else None

    def create_lease(self, task_id: str, room_id: str, role_id: str, attempt: int, expires_at: float, request_id: str, timestamp: float | None = None) -> Lease:
        timestamp = now() if timestamp is None else timestamp
        lease_id = f"lease_{uuid.uuid4().hex}"
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO leases(lease_id,task_id,room_id,role_id,state,attempt,offered_at,expires_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (lease_id, task_id, room_id, role_id, "OFFERED", attempt, timestamp, expires_at),
            )
            self.record_event_tx(conn, room_id, task_id, "LEASE_OFFERED", {"lease_id": lease_id, "role_id": role_id, "expires_at": expires_at}, request_id, timestamp)
        return self.get_lease(lease_id)

    def create_lease_tx(self, conn: sqlite3.Connection, task_id: str, room_id: str, role_id: str, attempt: int, expires_at: float, request_id: str, timestamp: float) -> Lease:
        lease_id = f"lease_{uuid.uuid4().hex}"
        conn.execute(
            """INSERT INTO leases(lease_id,task_id,room_id,role_id,state,attempt,offered_at,expires_at)
            VALUES(?,?,?,?,?,?,?,?)""",
            (lease_id, task_id, room_id, role_id, "OFFERED", attempt, timestamp, expires_at),
        )
        self.record_event_tx(conn, room_id, task_id, "LEASE_OFFERED", {"lease_id": lease_id, "role_id": role_id, "expires_at": expires_at}, request_id, timestamp)
        return self.get_lease(lease_id, conn)

    def accept_lease(self, task_id: str, role_id: str, request_id: str, timestamp: float | None = None) -> Lease:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            lease = self._active_lease_for_task_role(task_id, role_id, conn)
            if lease is None:
                raise NotFoundError("active lease not found")
            if lease.state == "ACCEPTED":
                return lease
            conn.execute("UPDATE leases SET state='ACCEPTED', accepted_at=?, last_heartbeat=? WHERE lease_id=?", (timestamp, timestamp, lease.lease_id))
            self.record_event_tx(conn, lease.room_id, task_id, "LEASE_ACCEPTED", {"lease_id": lease.lease_id}, request_id, timestamp)
        return self.get_lease(lease.lease_id)

    def _active_lease_for_task_role(self, task_id: str, role_id: str, conn: sqlite3.Connection) -> Lease | None:
        row = conn.execute("SELECT * FROM leases WHERE task_id=? AND role_id=? AND state IN ('OFFERED','ACCEPTED') ORDER BY offered_at DESC LIMIT 1", (task_id, role_id)).fetchone()
        return Lease.from_row(row) if row else None

    def heartbeat_lease(self, task_id: str, role_id: str, request_id: str, expires_at: float, timestamp: float | None = None) -> Lease:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            lease = self._active_lease_for_task_role(task_id, role_id, conn)
            if lease is None:
                raise NotFoundError("active lease not found")
            conn.execute("UPDATE leases SET last_heartbeat=?, expires_at=? WHERE lease_id=?", (timestamp, expires_at, lease.lease_id))
            self.record_event_tx(conn, lease.room_id, task_id, "LEASE_HEARTBEAT", {"lease_id": lease.lease_id, "expires_at": expires_at}, request_id, timestamp)
        return self.get_lease(lease.lease_id)

    def release_lease(self, lease_id: str, request_id: str, reason: str, timestamp: float | None = None, terminal_state: str | None = None) -> Lease:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            lease = self.get_lease(lease_id, conn)
            if lease.state in {"RELEASED", "EXPIRED"}:
                return lease
            conn.execute("UPDATE leases SET state='RELEASED', released_at=?, reason=? WHERE lease_id=?", (timestamp, reason, lease_id))
            self.record_event_tx(conn, lease.room_id, lease.task_id, "LEASE_RELEASED", {"lease_id": lease_id, "reason": reason}, request_id, timestamp)
        return self.get_lease(lease_id)

    def expire_lease(self, lease_id: str, request_id: str, reason: str, timestamp: float | None = None) -> Lease:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            lease = self.get_lease(lease_id, conn)
            if lease.state not in {"OFFERED", "ACCEPTED"}:
                return lease
            conn.execute("UPDATE leases SET state='EXPIRED', released_at=?, reason=? WHERE lease_id=?", (timestamp, reason, lease_id))
            self.record_event_tx(conn, lease.room_id, lease.task_id, "LEASE_EXPIRED", {"lease_id": lease_id, "reason": reason}, request_id, timestamp)
        return self.get_lease(lease_id)

    def insert_outbox_tx(
        self,
        conn: sqlite3.Connection,
        *,
        dedupe_key: str,
        kind: str,
        room_id: str,
        target_role_id: str | None,
        aggregate_id: str | None,
        payload: dict[str, Any],
        timestamp: float,
    ) -> bool:
        cursor = conn.execute(
            """INSERT OR IGNORE INTO outbox(dedupe_key,kind,room_id,target_role_id,aggregate_id,payload_json,status,available_at,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (dedupe_key, kind, room_id, target_role_id, aggregate_id, dumps(payload), "PENDING", timestamp, timestamp, timestamp),
        )
        return cursor.rowcount == 1

    def claim_outbox_for_role(self, role_id: str, limit: int, timestamp: float, claim_timeout: float) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE outbox SET status='PENDING', claimed_at=NULL, updated_at=? "
                "WHERE target_role_id=? AND status='PROCESSING' AND claimed_at<?",
                (timestamp, role_id, timestamp - claim_timeout),
            )
            rows = conn.execute(
                """SELECT * FROM outbox WHERE target_role_id=? AND status='PENDING' AND available_at<=?
                ORDER BY outbox_id LIMIT ?""",
                (role_id, timestamp, limit),
            ).fetchall()
            result = []
            for row in rows:
                conn.execute("UPDATE outbox SET status='PROCESSING', claimed_at=?, attempts=attempts+1, updated_at=? WHERE outbox_id=?", (timestamp, timestamp, row["outbox_id"]))
                result.append(self._outbox_dict(row, status="PROCESSING", attempts=row["attempts"] + 1, claimed_at=timestamp))
            return result

    def ack_outbox_for_role(self, outbox_id: int, role_id: str, timestamp: float | None = None) -> None:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM outbox WHERE outbox_id=? AND target_role_id=?", (outbox_id, role_id)).fetchone()
            if row is None:
                raise NotFoundError("outbox item not found")
            conn.execute("UPDATE outbox SET status='DELIVERED', delivered_at=?, updated_at=? WHERE outbox_id=? AND status='PROCESSING'", (timestamp, timestamp, outbox_id))

    def fail_outbox_for_role(self, outbox_id: int, role_id: str, error: str, timestamp: float, retry_after: float) -> None:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT outbox_id FROM outbox WHERE outbox_id=? AND target_role_id=?", (outbox_id, role_id)).fetchone()
            if row is None:
                raise NotFoundError("outbox item not found")
            conn.execute(
                "UPDATE outbox SET status='PENDING', claimed_at=NULL, available_at=?, last_error=?, updated_at=? WHERE outbox_id=? AND status='PROCESSING'",
                (retry_after, error[:1000], timestamp, outbox_id),
            )

    def record_event(
        self,
        room_id: str,
        task_id: str | None,
        event_type: str,
        payload: dict[str, Any],
        request_id: str,
        timestamp: float | None = None,
    ) -> int:
        timestamp = now() if timestamp is None else timestamp
        with self.db.transaction() as conn:
            return self.record_event_tx(conn, room_id, task_id, event_type, payload, request_id, timestamp)

    def recover_outbox(self, timestamp: float, claim_timeout: float) -> int:
        with self.db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE outbox SET status='PENDING', claimed_at=NULL, updated_at=? "
                "WHERE status='PROCESSING' AND claimed_at<?",
                (timestamp, timestamp - claim_timeout),
            )
            return cursor.rowcount

    def pending_outbox_count(self, room_id: str | None = None, conn: sqlite3.Connection | None = None) -> int:
        own = conn is None
        context = None
        if own:
            context = self.db.read()
            conn = context.__enter__()
        try:
            if room_id is None:
                row = conn.execute("SELECT COUNT(*) AS count FROM outbox WHERE status IN ('PENDING','PROCESSING')").fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS count FROM outbox WHERE room_id=? AND status IN ('PENDING','PROCESSING')", (room_id,)).fetchone()
            return int(row["count"])
        finally:
            if own:
                context.__exit__(None, None, None)

    def outbox_count_for_role(self, role_id: str, conn: sqlite3.Connection | None = None) -> int:
        own = conn is None
        context = None
        if own:
            context = self.db.read()
            conn = context.__enter__()
        try:
            row = conn.execute("SELECT COUNT(*) AS count FROM outbox WHERE target_role_id=? AND status IN ('PENDING','PROCESSING')", (role_id,)).fetchone()
            return int(row["count"])
        finally:
            if own:
                context.__exit__(None, None, None)

    def get_idempotency(self, route: str, key: str, conn: sqlite3.Connection | None = None) -> sqlite3.Row | None:
        if conn is None:
            with self.db.read() as read_conn:
                return self.get_idempotency(route, key, read_conn)
        return conn.execute("SELECT * FROM idempotencies WHERE route=? AND idempotency_key=?", (route, key)).fetchone()

    def save_idempotency_tx(self, conn: sqlite3.Connection, route: str, key: str, body_hash: str, status: int, response: dict[str, Any], request_id: str, timestamp: float) -> None:
        conn.execute(
            "INSERT INTO idempotencies(route,idempotency_key,request_hash,response_status,response_json,request_id,created_at) VALUES(?,?,?,?,?,?,?)",
            (route, key, body_hash, status, dumps(response), request_id, timestamp),
        )

    def record_event_tx(self, conn: sqlite3.Connection, room_id: str, task_id: str | None, event_type: str, payload: dict[str, Any], request_id: str, timestamp: float) -> int:
        cursor = conn.execute(
            "INSERT INTO events(room_id,task_id,event_type,payload_json,request_id,created_at) VALUES(?,?,?,?,?,?)",
            (room_id, task_id, event_type, dumps(payload), request_id, timestamp),
        )
        return int(cursor.lastrowid)

    @staticmethod
    def _outbox_dict(row: sqlite3.Row, **overrides: Any) -> dict[str, Any]:
        result = {
            "outbox_id": row["outbox_id"],
            "dedupe_key": row["dedupe_key"],
            "kind": row["kind"],
            "room_id": row["room_id"],
            "target_role_id": row["target_role_id"],
            "aggregate_id": row["aggregate_id"],
            "payload": json.loads(row["payload_json"]),
            "status": row["status"],
            "attempts": row["attempts"],
            "available_at": row["available_at"],
            "claimed_at": row["claimed_at"],
            "delivered_at": row["delivered_at"],
            "last_error": row["last_error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        result.update(overrides)
        return result
