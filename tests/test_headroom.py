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


def exact_headroom_scenario(steps=12):
    """Deterministic headroom-exhaustion arithmetic.

    src injects 200 B/tick at rate 1000 and never sees a delivered pause
    because every sw pause frame is blocked once sw crosses
    xoff(50)+headroom(20)=70.  sw drain is forced to 0 at t=0.
    """
    return Scenario(
        name="exact-headroom",
        steps=steps,
        control_blocking=True,
        ports=[
            PortConfig(
                port_id="src", node="H1", rate=1000, priorities=[3],
                xoff=10000, xon=1000, headroom=100000,
                pause_duration=20, refresh_interval=3,
            ),
            PortConfig(
                port_id="sw", node="SW1", rate=100, priorities=[3],
                xoff=50, xon=10, headroom=20,
                pause_duration=20, refresh_interval=3,
            ),
        ],
        links=[LinkConfig(link_id="l", src="src", dst="sw", delay=1)],
        injections=[Injection(port="src", priority=3, bytes_per_tick=200)],
        events=[SimEvent(time=0, type="congest", target="sw", rate=0)],
    )


class HeadroomExhaustionTests(unittest.TestCase):
    def setUp(self):
        self.scenario = exact_headroom_scenario()
        self.sim = Simulator(self.scenario)
        self.result = self.sim.run()
        self.report = analyze(self.result)

    def test_byte_conservation_with_drops_and_inflight(self):
        self.assertEqual(self.sim.conservation_gap(self.result), 0)
        # injected 12*200 = 2400 = final sw water 70 + dropped 2130 +
        # data still in flight (last tick's 200 B chunk) 200.
        self.assertEqual(self.result.metrics["bytes_injected"], 2400)
        self.assertEqual(self.result.metrics["final_water_bytes"], 70)
        self.assertEqual(self.result.metrics["data_bytes_in_flight_end"], 200)

    def test_exact_drop_accounting(self):
        # t=1: first 200 B arrival against limit 70 -> drop 130.
        # t=2..t=11: ten more 200 B arrivals each capped to 70 -> 2000.
        self.assertEqual(self.sim.dropped["sw"][3], 2130)
        self.assertEqual(self.result.metrics["bytes_dropped"], 2130)
        first_drop_log = [e for e in self.result.log if e["type"] == "drop"][0]
        self.assertEqual(first_drop_log["tick"], 1)
        self.assertEqual(first_drop_log["dropped_bytes"], 130)

    def test_port_marked_exhausted_at_first_tick(self):
        self.assertEqual(self.result.first_exhaust[("sw", 3)], 1)
        self.assertEqual(self.result.peak_water[("sw", 3)], 270)
        exhausted = self.report["exhausted_ports"]
        self.assertEqual(len(exhausted), 1)
        entry = exhausted[0]
        self.assertEqual(entry["port_id"], "sw")
        self.assertEqual(entry["first_exhaust_tick"], 1)
        prio = entry["priorities"][0]
        self.assertEqual(prio["overflow_limit"], 70)
        self.assertEqual(prio["dropped_bytes"], 2130)

    def test_control_frames_blocked_after_headroom_exhaustion(self):
        blocked = [f for f in self.result.frames if f.blocked]
        self.assertEqual(len(blocked), 4)
        # assert at t=1 plus refreshes at t=4,7,10 (interval 3).
        self.assertEqual([f.tick_sent for f in blocked], [1, 4, 7, 10])
        self.assertTrue(all("headroom" in f.block_reason for f in blocked))
        self.assertEqual(self.result.metrics["pause_frames_blocked"], 4)
        self.assertEqual(self.result.metrics["pause_frames_delivered"], 0)
        self.assertEqual(len(self.report["control_blocked_frames"]), 4)

    def test_blocked_pauses_never_gate_upstream(self):
        # Because no pause is delivered, src keeps transmitting every tick.
        for snap in self.result.ticks:
            self.assertEqual(snap.ports["src"].tx_timer[3], 0, snap.tick)
            self.assertEqual(snap.ports["src"].tx_bytes_tick[3], 200, snap.tick)
        # No delivered pause edge -> no storm path is reconstructed.
        self.assertEqual(self.report["storm_paths"], [])


class HeadroomScenarioFileTests(unittest.TestCase):
    def test_shipped_headroom_scenario_shows_full_story(self):
        path = os.path.join(SCENARIO_DIR, "headroom_exhausted.json")
        scenario = load_scenario(path)
        sim = Simulator(scenario)
        result = sim.run()
        report = analyze(result)
        self.assertEqual(sim.conservation_gap(result), 0)

        exhausted_ids = [e["port_id"] for e in report["exhausted_ports"]]
        self.assertIn("sw", exhausted_ids)
        sw_entry = next(e for e in report["exhausted_ports"] if e["port_id"] == "sw")
        self.assertGreater(sw_entry["priorities"][0]["dropped_bytes"], 0)

        # First assert got through before exhaustion; later refreshes blocked.
        self.assertGreaterEqual(result.metrics["pause_frames_blocked"], 5)
        delivered = [f for f in result.frames if f.delivered]
        self.assertTrue(any(f.kind == "assert" for f in delivered))
        self.assertTrue(any(f.kind == "xon" for f in delivered))

        # Recovery at t=26 clears the congested port.
        self.assertEqual(report["recovery_order"][0]["port_id"], "sw")
        self.assertEqual(report["recovery_order"][0]["recover_tick"], 26)


if __name__ == "__main__":
    unittest.main()
