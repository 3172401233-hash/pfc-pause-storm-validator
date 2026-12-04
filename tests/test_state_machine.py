import unittest

from pfc_sim.model import PriorityConfig, ScenarioError
from pfc_sim.state_machine import (
    PFCStateMachine,
    ActionKind,
    FrameKind,
    GateState,
    CongestionState,
)


def make_sm(xoff=10, xon=4, duration=8, refresh=3, priority=3):
    cfg = PriorityConfig(
        priority=priority,
        xoff=xoff,
        xon=xon,
        headroom=100,
        pause_duration=duration,
        refresh_interval=refresh,
    )
    return PFCStateMachine("port-a", priority, cfg)


class PFCStateMachineTests(unittest.TestCase):
    def test_below_xoff_does_not_assert(self):
        sm = make_sm()
        action = sm.evaluate_queue(9, 0)
        self.assertEqual(action.kind, ActionKind.NONE)
        self.assertFalse(sm.asserted)
        self.assertEqual(sm.congestion_state, CongestionState.NORMAL)
        self.assertTrue(sm.transmitting_allowed)

    def test_cross_xoff_emits_assert(self):
        sm = make_sm(duration=12)
        action = sm.evaluate_queue(10, 0)
        self.assertEqual(action.kind, ActionKind.SEND_PAUSE)
        self.assertEqual(action.duration, 12)
        self.assertEqual(action.frame_kind, FrameKind.ASSERT)
        self.assertTrue(sm.asserted)
        self.assertEqual(sm.congestion_state, CongestionState.ASSERTING)
        self.assertEqual(sm.assert_count, 1)

    def test_hysteresis_keeps_asserting_between_xon_and_xoff(self):
        sm = make_sm(xoff=10, xon=4, refresh=10)
        self.assertEqual(sm.evaluate_queue(10, 0).kind, ActionKind.SEND_PAUSE)
        # Water in the hysteresis band: no new frame (refresh interval large).
        self.assertEqual(sm.evaluate_queue(7, 1).kind, ActionKind.NONE)
        self.assertEqual(sm.evaluate_queue(5, 2).kind, ActionKind.NONE)
        self.assertTrue(sm.asserted)

    def test_drop_to_xon_emits_xon(self):
        sm = make_sm(xoff=10, xon=4, refresh=10)
        sm.evaluate_queue(10, 0)
        action = sm.evaluate_queue(4, 1)
        self.assertEqual(action.kind, ActionKind.SEND_XON)
        self.assertEqual(action.duration, 0)
        self.assertEqual(action.frame_kind, FrameKind.XON)
        self.assertFalse(sm.asserted)
        self.assertEqual(sm.congestion_state, CongestionState.NORMAL)
        self.assertEqual(sm.xon_count, 1)

    def test_refresh_cadence(self):
        sm = make_sm(refresh=3)
        self.assertEqual(sm.evaluate_queue(10, 0).frame_kind, FrameKind.ASSERT)
        self.assertEqual(sm.evaluate_queue(10, 1).kind, ActionKind.NONE)
        self.assertEqual(sm.evaluate_queue(10, 2).kind, ActionKind.NONE)
        refresh = sm.evaluate_queue(10, 3)
        self.assertEqual(refresh.kind, ActionKind.SEND_PAUSE)
        self.assertEqual(refresh.frame_kind, FrameKind.REFRESH)
        self.assertEqual(sm.refresh_count, 1)
        # Next refresh only after another interval.
        self.assertEqual(sm.evaluate_queue(10, 4).kind, ActionKind.NONE)
        self.assertEqual(sm.evaluate_queue(10, 5).kind, ActionKind.NONE)
        self.assertEqual(sm.evaluate_queue(10, 6).frame_kind, FrameKind.REFRESH)

    def test_received_pause_arms_gate_and_decrements_per_tick(self):
        sm = make_sm(duration=5)
        timer = sm.receive_pause(5, 0)
        self.assertEqual(timer, 5)
        self.assertFalse(sm.transmitting_allowed)
        self.assertEqual(sm.gate_state, GateState.PAUSED)
        for remaining in (4, 3, 2, 1, 0):
            sm.end_tick()
            self.assertEqual(sm.tx_timer, remaining)
        self.assertTrue(sm.transmitting_allowed)
        self.assertEqual(sm.gate_state, GateState.RUNNING)

    def test_xon_frame_clears_gate_immediately(self):
        sm = make_sm()
        sm.receive_pause(20, 0)
        sm.end_tick()
        self.assertEqual(sm.tx_timer, 19)
        sm.receive_pause(0, 1)
        self.assertEqual(sm.tx_timer, 0)
        self.assertTrue(sm.transmitting_allowed)
        self.assertEqual(sm.received_xon_count, 1)

    def test_refresh_uses_max_semantics(self):
        sm = make_sm()
        sm.receive_pause(10, 0)
        sm.end_tick()  # 9 left
        sm.receive_pause(5, 1)  # shorter refresh must not cut active pause
        self.assertEqual(sm.tx_timer, 9)
        sm.receive_pause(12, 1)  # longer refresh extends
        self.assertEqual(sm.tx_timer, 12)
        self.assertEqual(sm.received_pause_count, 3)

    def test_force_clear_gate_for_link_recovery(self):
        sm = make_sm()
        sm.receive_pause(30, 0)
        sm.force_clear_gate()
        self.assertEqual(sm.tx_timer, 0)
        self.assertTrue(sm.transmitting_allowed)

    def test_invalid_priority_config_rejected(self):
        bad = PriorityConfig(priority=9)
        with self.assertRaises(ScenarioError):
            bad.validate()
        inverted = PriorityConfig(xoff=10, xon=20)
        with self.assertRaises(ScenarioError):
            inverted.validate()
        bad_refresh = PriorityConfig(pause_duration=2, refresh_interval=5)
        with self.assertRaises(ScenarioError):
            bad_refresh.validate()


if __name__ == "__main__":
    unittest.main()
