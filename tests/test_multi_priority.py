import os
import unittest

from pfc_sim import load_scenario, Simulator, analyze

SCENARIO_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scenarios"))


class MultiPriorityIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = os.path.join(SCENARIO_DIR, "multi_priority.json")
        cls.scenario = load_scenario(path)
        cls.sim = Simulator(cls.scenario)
        cls.result = cls.sim.run()
        cls.report = analyze(cls.result)

    def test_conservation(self):
        self.assertEqual(self.sim.conservation_gap(self.result), 0)

    def test_only_priority_three_creates_storm(self):
        self.assertTrue(self.report["storm_paths"])
        for path in self.report["storm_paths"]:
            self.assertEqual(path["priority"], 3)
            self.assertEqual(path["ports"], ["dst", "src"])
        self.assertTrue(all(f.priority == 3 for f in self.result.frames))
        self.assertEqual(
            [f for f in self.result.frames if f.priority == 4],
            [],
        )

    def test_priority_four_never_paused(self):
        for snap in self.result.ticks:
            self.assertEqual(snap.ports["src"].tx_timer[4], 0, "src P4 paused at t=%d" % snap.tick)
            self.assertEqual(snap.ports["dst"].tx_timer[4], 0)
        # P4 offered 40 B/tick for 50 ticks; 49 batches of 40 reached the
        # dst sink before the final tick's batch was still in flight.
        self.assertEqual(self.sim.sink_bytes["dst"][4], 1960)
        # P4 sees no drops and its queue stays drained.
        self.assertEqual(self.sim.dropped["dst"][4], 0)

    def test_priority_three_remains_paused_with_refresh(self):
        p3_frames = [f for f in self.result.frames if f.priority == 3]
        refreshes = [f for f in p3_frames if f.kind == "refresh" and f.delivered]
        self.assertGreaterEqual(len(refreshes), 8)
        last = self.result.ticks[-1]
        self.assertGreater(last.ports["src"].tx_timer[3], 0)
        # P3 overload is absorbed by the large headroom (no loss in this case).
        self.assertEqual(self.result.metrics["bytes_dropped"], 0)


if __name__ == "__main__":
    unittest.main()
