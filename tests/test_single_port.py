import os
import unittest

from pfc_sim import (
    Scenario,
    PortConfig,
    LinkConfig,
    Injection,
    SimEvent,
    load_scenario,
    Simulator,
    analyze,
)

SCENARIO_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scenarios"))


def two_port_congestion_scenario():
    """One congested sink port ``sw`` behind source ``h``.

    ``sw`` stops draining at tick 5; its XOFF is 40 and headroom is large so
    no drops/control blocking occur; pause duration 6, refresh interval 2.
    """
    return Scenario(
        name="single-port-two",
        steps=25,
        control_blocking=False,
        ports=[
            PortConfig(
                port_id="h", node="H1", rate=1000, priorities=[3],
                xoff=100000, xon=10000, headroom=1_000_000,
                pause_duration=6, refresh_interval=2,
            ),
            PortConfig(
                port_id="sw", node="SW1", rate=1000, priorities=[3],
                xoff=40, xon=10, headroom=500,
                pause_duration=6, refresh_interval=2,
            ),
        ],
        links=[LinkConfig(link_id="l", src="h", dst="sw", delay=1)],
        injections=[Injection(port="h", priority=3, bytes_per_tick=100)],
        events=[SimEvent(time=5, type="congest", target="sw", rate=0)],
    )


class SinglePortCongestionTests(unittest.TestCase):
    def setUp(self):
        self.scenario = two_port_congestion_scenario()
        self.sim = Simulator(self.scenario)
        self.result = self.sim.run()
        self.report = analyze(self.result)

    def test_conservation(self):
        self.assertEqual(self.sim.conservation_gap(self.result), 0)

    def test_single_storm_path_and_propagation_timing(self):
        paths = self.report["storm_paths"]
        self.assertEqual(len(paths), 1)
        path = paths[0]
        self.assertEqual(path["priority"], 3)
        self.assertTrue(path["kind"] == "linear")
        self.assertEqual(path["ports"], ["sw", "h"])
        self.assertEqual(path["links"], ["l"])
        self.assertEqual(path["hop_count"], 1)

        asserts = [f for f in self.result.frames if f.kind == "assert"]
        self.assertEqual(len(asserts), 1)
        frame = asserts[0]
        self.assertEqual(frame.tick_sent, 5)
        self.assertEqual(frame.sender, "sw")
        self.assertEqual(frame.receiver, "h")
        self.assertEqual(frame.arrive_tick, 6)
        self.assertTrue(frame.delivered)
        self.assertEqual(frame.tick_delivered, 6)

        delivered_log = [e for e in self.result.log if e["type"] == "pause_delivered" and e["frame_id"] == frame.frame_id]
        self.assertEqual(len(delivered_log), 1)
        self.assertEqual(delivered_log[0]["new_timer"], 6)

    def test_upstream_gate_closes_on_arrival_tick(self):
        # Frame sent at t=5 with delay 1 arrives at t=6: the h transmitter is
        # blocked during tick 6; the timer is decremented at end of tick.
        h_t6 = self.result.ticks[6].ports["h"]
        self.assertEqual(h_t6.tx_timer[3], 5)
        self.assertEqual(h_t6.tx_bytes_tick[3], 0)
        # At tick 5 the pause had not arrived yet, so h still transmitted.
        self.assertGreater(self.result.ticks[5].ports["h"].tx_bytes_tick[3], 0)

    def test_pause_refresh_keeps_upstream_paused(self):
        refreshes = [f for f in self.result.frames if f.kind == "refresh"]
        self.assertGreaterEqual(len(refreshes), 5)
        send_ticks = [f.tick_sent for f in refreshes]
        # Refresh interval is 2 ticks; sw first asserts at t=5, so refreshes
        # land at 7, 9, 11, ...
        self.assertEqual(send_ticks[:5], [7, 9, 11, 13, 15])
        gaps = {b - a for a, b in zip(send_ticks, send_ticks[1:])}
        self.assertEqual(gaps, {2})
        # Refreshed timers never expire while congestion persists.
        self.assertGreater(self.result.ticks[-1].ports["h"].tx_timer[3], 0)
        # The congested port itself keeps asserting (no XON without recovery).
        self.assertTrue(self.result.ticks[-1].ports["sw"].asserted[3])

    def test_no_drops_with_generous_headroom(self):
        self.assertEqual(self.result.metrics["bytes_dropped"], 0)
        self.assertEqual(self.report["exhausted_ports"], [])


class ChainRecoveryOrderTests(unittest.TestCase):
    """The shipped single_port.json is a 4-hop chain with congestion+recovery."""

    @classmethod
    def setUpClass(cls):
        path = os.path.join(SCENARIO_DIR, "single_port.json")
        cls.scenario = load_scenario(path)
        cls.sim = Simulator(cls.scenario)
        cls.result = cls.sim.run()
        cls.report = analyze(cls.result)

    def test_full_chain_storm_path(self):
        paths = self.report["storm_paths"]
        self.assertEqual(len(paths), 1)
        path = paths[0]
        self.assertEqual(path["ports"], ["dst", "sw2", "sw1", "h1"])
        self.assertEqual(path["links"], ["l2", "l1", "l0"])
        self.assertEqual(path["hop_count"], 3)
        self.assertGreaterEqual(path["refresh_frames"], 12)
        self.assertEqual(path["assert_frames"], 3)
        self.assertEqual(path["xon_frames"], 3)

    def test_recovery_order_root_to_upstream(self):
        order = [(item["port_id"], item["recover_tick"]) for item in self.report["recovery_order"]]
        self.assertEqual(
            [pid for pid, _ in order],
            ["dst", "sw2", "sw1", "h1"],
        )
        ticks = [tick for _, tick in order]
        self.assertEqual(ticks, sorted(ticks))
        self.assertEqual(ticks[0], 45)  # recovery event at t=45

    def test_all_queues_clear_after_recovery(self):
        last = self.result.ticks[-1]
        for pid in ("dst", "sw2", "sw1", "h1"):
            state = last.ports[pid]
            self.assertEqual(state.tx_timer[3], 0, pid)
            self.assertLessEqual(state.water[3], self.scenario.port_map()[pid].config_for(3).xon, pid)
        self.assertEqual(self.result.metrics["bytes_dropped"], 0)
        self.assertEqual(self.sim.conservation_gap(self.result), 0)
        self.assertEqual(self.report["unrecovered"], [])

    def test_xon_wave_order(self):
        xon_ports = [item["port_id"] for item in self.report["xon_wave"]]
        self.assertEqual(xon_ports, ["dst", "sw2", "sw1"])


if __name__ == "__main__":
    unittest.main()
