import glob
import os
import unittest

from pfc_sim import load_scenario, Simulator, analyze

SCENARIO_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scenarios"))


class ScenarioFileMatrixTests(unittest.TestCase):
    def test_all_shipped_scenarios_validate_run_and_conserve_bytes(self):
        paths = sorted(glob.glob(os.path.join(SCENARIO_DIR, "*.json")))
        self.assertGreaterEqual(len(paths), 4)
        for path in paths:
            with self.subTest(scenario=os.path.basename(path)):
                scenario = load_scenario(path)
                sim = Simulator(scenario)
                result = sim.run()
                report = analyze(result)
                self.assertEqual(
                    sim.conservation_gap(result),
                    0,
                    "byte conservation failed for %s" % os.path.basename(path),
                )
                self.assertIn("storm_paths", report)
                self.assertIn("recovery_order", report)
                self.assertIn("exhausted_ports", report)

    def test_rate_bps_conversion(self):
        # 100 Gbps with a 1 us tick -> exactly 12500 bytes/tick.
        from pfc_sim.model import rate_from_bps

        self.assertEqual(rate_from_bps(100_000_000_000, 1.0), 12500)
        self.assertEqual(rate_from_bps(25_000_000_000, 1.0), 3125)
        self.assertEqual(rate_from_bps(10_000_000_000, 1.0), 1250)


if __name__ == "__main__":
    unittest.main()
