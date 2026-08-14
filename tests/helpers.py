from __future__ import annotations

from meeting_room.service import MeetingRoomService


def invite_and_join(service: MeetingRoomService, room_id: str, role_id: str, role_token: str, *, prefix: str = "member") -> dict:
    invited = service.invite_room_members(
        room_id,
        {"role_ids": [role_id], "context": {"source": "test"}},
        f"{prefix}-invite-request",
        idempotency_key=f"{prefix}-invite-key",
    )
    member = invited.body["members"][0]
    joined = service.join_room(
        room_id,
        {
            "invitation_id": member["invitation_id"],
            "session_key": f"agent:{role_id}:main",
            "session_id": f"session-{role_id}",
            "conversation_id": f"conversation-{role_id}",
        },
        f"{prefix}-join-request",
        role_id=role_id,
        role_token=role_token,
        idempotency_key=f"{prefix}-join-key",
    )
    return joined.body["member"]
