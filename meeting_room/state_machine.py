from __future__ import annotations

from typing import Final

ROOM_OPEN: Final = "OPEN"
ROOM_DRAINING: Final = "DRAINING"
ROOM_CLOSED: Final = "CLOSED"
ROOM_ARCHIVED: Final = "ARCHIVED"

TASK_NEW: Final = "NEW"
TASK_READY: Final = "READY"
TASK_ASSIGNED: Final = "ASSIGNED"
TASK_RUNNING: Final = "RUNNING"
TASK_WAITING_CHILDREN: Final = "WAITING_CHILDREN"
TASK_SUCCEEDED: Final = "SUCCEEDED"
TASK_FAILED: Final = "FAILED"
TASK_CANCELLED: Final = "CANCELLED"

ROLE_OFFLINE: Final = "OFFLINE"
ROLE_IDLE: Final = "IDLE"
ROLE_BUSY: Final = "BUSY"
ROLE_STALE: Final = "STALE"
ROLE_DRAINING: Final = "DRAINING"

LEASE_OFFERED: Final = "OFFERED"
LEASE_ACCEPTED: Final = "ACCEPTED"
LEASE_EXPIRED: Final = "EXPIRED"
LEASE_RELEASED: Final = "RELEASED"

TERMINAL_TASK_STATES = frozenset({TASK_SUCCEEDED, TASK_FAILED, TASK_CANCELLED})
ACTIVE_LEASE_STATES = frozenset({LEASE_OFFERED, LEASE_ACCEPTED})
ACTIVE_ROLE_STATES = frozenset({ROLE_IDLE, ROLE_BUSY})

ROOM_TRANSITIONS = {
    ROOM_OPEN: frozenset({ROOM_DRAINING}),
    ROOM_DRAINING: frozenset({ROOM_CLOSED}),
    ROOM_CLOSED: frozenset({ROOM_ARCHIVED}),
    ROOM_ARCHIVED: frozenset(),
}

TASK_TRANSITIONS = {
    TASK_NEW: frozenset({TASK_READY, TASK_CANCELLED}),
    TASK_READY: frozenset({TASK_ASSIGNED, TASK_CANCELLED}),
    TASK_ASSIGNED: frozenset({TASK_RUNNING, TASK_READY, TASK_CANCELLED}),
    TASK_RUNNING: frozenset({TASK_WAITING_CHILDREN, TASK_SUCCEEDED, TASK_FAILED, TASK_READY, TASK_CANCELLED}),
    TASK_WAITING_CHILDREN: frozenset({TASK_SUCCEEDED, TASK_FAILED, TASK_READY, TASK_CANCELLED}),
    TASK_SUCCEEDED: frozenset(),
    TASK_FAILED: frozenset({TASK_READY}),
    TASK_CANCELLED: frozenset(),
}

LEASE_TRANSITIONS = {
    LEASE_OFFERED: frozenset({LEASE_ACCEPTED, LEASE_EXPIRED, LEASE_RELEASED}),
    LEASE_ACCEPTED: frozenset({LEASE_EXPIRED, LEASE_RELEASED}),
    LEASE_EXPIRED: frozenset(),
    LEASE_RELEASED: frozenset(),
}


def _assert_transition(kind: str, transitions: dict[str, frozenset[str]], current: str, target: str) -> None:
    if target not in transitions.get(current, frozenset()):
        raise ValueError(f"invalid {kind} transition: {current} -> {target}")


def assert_room_transition(current: str, target: str) -> None:
    _assert_transition("room", ROOM_TRANSITIONS, current, target)


def assert_task_transition(current: str, target: str) -> None:
    _assert_transition("task", TASK_TRANSITIONS, current, target)


def assert_lease_transition(current: str, target: str) -> None:
    _assert_transition("lease", LEASE_TRANSITIONS, current, target)
