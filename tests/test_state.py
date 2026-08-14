import unittest

from meeting_room.state_machine import (
    assert_lease_transition,
    assert_room_transition,
    assert_task_transition,
)


class StateMachineTest(unittest.TestCase):
    def test_room_transitions(self):
        assert_room_transition("OPEN", "DRAINING")
        assert_room_transition("DRAINING", "CLOSED")
        with self.assertRaises(ValueError):
            assert_room_transition("CLOSED", "OPEN")

    def test_task_transitions(self):
        for current, target in [
            ("NEW", "READY"),
            ("READY", "ASSIGNED"),
            ("ASSIGNED", "RUNNING"),
            ("RUNNING", "WAITING_CHILDREN"),
            ("WAITING_CHILDREN", "SUCCEEDED"),
            ("FAILED", "READY"),
        ]:
            assert_task_transition(current, target)
        with self.assertRaises(ValueError):
            assert_task_transition("SUCCEEDED", "READY")

    def test_lease_transitions(self):
        assert_lease_transition("OFFERED", "ACCEPTED")
        assert_lease_transition("ACCEPTED", "EXPIRED")
        with self.assertRaises(ValueError):
            assert_lease_transition("EXPIRED", "ACCEPTED")
