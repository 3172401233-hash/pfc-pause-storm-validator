import unittest

from pfc_sim import (
    Scenario,
    PortConfig,
    LinkConfig,
    Injection,
    SimEvent,
    Simulator,
    analyze,
)


def two_port(events, injections=None, steps=12, control_blocking=False):
    return Scenario(
        name="events-two-port",
        steps=steps,
        control_blocking=control_blocking,
        ports=[
            PortConfig(port_id="a", node="H1", rate=1000, priorities=[3],
                        xoff=100000, xon=10000, headroom=1_000_000),
            PortConfig(port_id="b", node="SW1", rate=1000, priorities=[3],
                        xoff=100000, xon=10000, headroom=1_000_000),
        ],
        links=[LinkConfig(link_id="l", src="a", dst="b", delay=1)],
        injections=injections or [],
        events=events,
    )


class InjectedPauseFrameTests(unittest.TestCase):
    def test_external_pause_frame_arms_gate_for_duration(self):
        scenario = two_port(
            events=[SimEvent(time=2, type="inject_pause", link="l", priority=3, duration=5)],
            injections=[Injection(port="a", priority=3, bytes_per_tick=100)],
            steps=10,
        )
        sim = Simulator(scenario)
        result = sim.run()
        analyze(result)
        self.assertEqual(sim.conservation_gap(result), 0)

        frame = result.frames[0]
        self.assertEqual(frame.kind, "injected")
        self.assertEqual(frame.tick_sent, 2)
        self.assertEqual(frame.arrive_tick, 3)
        self.assertTrue(frame.delivered)
        self.assertEqual(frame.tick_delivered, 3)

        delivered = [e for e in result.log if e["type"] == "pause_delivered"][0]
        self.assertEqual(delivered["new_timer"], 5)

        # Tick 2 transmission happens before the frame arrives at tick 3.
        self.assertGreater(result.ticks[2].ports["a"].tx_bytes_tick[3], 0)
        # Tick 3 the gate is closed: no transmission.
        self.assertEqual(result.ticks[3].ports["a"].tx_bytes_tick[3], 0)
        self.assertEqual(result.ticks[3].ports["a"].tx_timer[3], 4)  # one end-of-tick decrement
        # Duration 5 blocks ticks 3..7; transmission resumes at tick 8.
        self.assertEqual(result.ticks[7].ports["a"].tx_timer[3], 0)
        self.assertGreater(result.ticks[8].ports["a"].tx_bytes_tick[3], 0)

    def test_injected_xon_clears_gate(self):
        scenario = two_port(
            events=[
                SimEvent(time=1, type="inject_pause", link="l", priority=3, duration=20),
                SimEvent(time=3, type="inject_pause", link="l", priority=3, duration=0),
            ],
            steps=6,
        )
        result = Simulator(scenario).run()
        analyze(result)
        # Pause arrives t=2; XON sent t=3 arrives t=4 and clears the timer.
        self.assertEqual(result.ticks[3].ports["a"].tx_timer[3], 18)
        self.assertEqual(result.ticks[4].ports["a"].tx_timer[3], 0)


class LinkStateEventTests(unittest.TestCase):
    def test_link_down_stops_transmission_and_up_resumes(self):
        scenario = two_port(
            events=[
                SimEvent(time=2, type="link_down", target="l"),
                SimEvent(time=6, type="link_up", target="l"),
            ],
            injections=[Injection(port="a", priority=3, bytes_per_tick=100)],
            steps=10,
        )
        sim = Simulator(scenario)
        result = sim.run()
        analyze(result)
        self.assertEqual(sim.conservation_gap(result), 0)

        event_types = {(e["type"], e.get("link")) for e in result.log}
        self.assertIn(("link_down", "l"), event_types)
        self.assertIn(("link_up", "l"), event_types)

        for tick in range(2, 6):
            self.assertEqual(result.ticks[tick].ports["a"].tx_bytes_tick[3], 0, tick)
        # At t=6 the link is back: the accumulated backlog is sent in one batch.
        self.assertEqual(result.ticks[6].ports["a"].tx_bytes_tick[3], 500)
        self.assertGreater(result.ticks[7].ports["a"].tx_bytes_tick[3], 0)

    def test_link_recover_cancels_inflight_pause_and_clears_gate(self):
        # Both events at t=4, inject first so the frame is still in flight
        # when the recovery reset runs.
        scenario = two_port(
            events=[
                SimEvent(time=4, type="inject_pause", link="l", priority=3, duration=30),
                SimEvent(time=4, type="link_recover", target="l"),
            ],
            steps=8,
        )
        result = Simulator(scenario).run()
        analyze(result)
        self.assertEqual(result.metrics["pause_frames_cancelled"], 1)
        frame = result.frames[0]
        self.assertTrue(frame.cancelled)
        self.assertFalse(frame.delivered)
        recover_log = [e for e in result.log if e["type"] == "link_recover"][0]
        self.assertEqual(recover_log["cancelled_frames"], [frame.frame_id])
        for snap in result.ticks:
            self.assertEqual(snap.ports["a"].tx_timer[3], 0)

    def test_link_recover_clears_already_armed_gate(self):
        scenario = two_port(
            events=[
                SimEvent(time=1, type="inject_pause", link="l", priority=3, duration=20),
                SimEvent(time=3, type="link_recover", target="l"),
            ],
            steps=6,
        )
        result = Simulator(scenario).run()
        analyze(result)
        # Pause delivered at t=2 arms the gate (19 left after the t=2 decrement).
        self.assertEqual(result.ticks[2].ports["a"].tx_timer[3], 19)
        # Recovery at t=3 force-clears the gate before the tick's service.
        self.assertEqual(result.ticks[3].ports["a"].tx_timer[3], 0)


if __name__ == "__main__":
    unittest.main()
