import os
import unittest

from pfc_sim import (
    Scenario,
    PortConfig,
    LinkConfig,
    SimEvent,
    load_scenario,
    Simulator,
    analyze,
)

SCENARIO_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scenarios"))
RING_PORTS = ["r0", "r1", "r2", "r3"]
RING_LINKS = [
    LinkConfig(link_id="l01", src="r0", dst="r1", delay=1),
    LinkConfig(link_id="l12", src="r1", dst="r2", delay=1),
    LinkConfig(link_id="l23", src="r2", dst="r3", delay=1),
    LinkConfig(link_id="l30", src="r3", dst="r0", delay=1),
]


def ring_ports(rate=50, seed=300, sink_rate=0):
    ports = []
    for pid in RING_PORTS:
        kwargs = dict(
            port_id=pid, node="SW-" + pid.upper(), rate=rate, priorities=[3],
            xoff=100, xon=40, headroom=2000,
            pause_duration=12, refresh_interval=4,
            initial_water={3: seed},
        )
        if pid == "r3" and sink_rate:
            kwargs["sink_rate"] = sink_rate
        ports.append(PortConfig(**kwargs))
    return ports


class RingDeadlockTests(unittest.TestCase):
    def test_pure_ring_forms_persistent_deadlock(self):
        scenario = Scenario(
            name="pure-ring-deadlock",
            steps=40,
            control_blocking=False,
            ports=ring_ports(),
            links=list(RING_LINKS),
            events=[],
        )
        sim = Simulator(scenario)
        result = sim.run()
        report = analyze(result)
        self.assertEqual(sim.conservation_gap(result), 0)

        rings = report["deadlock_rings"]
        self.assertEqual(len(rings), 1)
        ring = rings[0]
        self.assertEqual(set(ring["ports"]), set(RING_PORTS))
        self.assertEqual(ring["hop_count"], 4)
        self.assertTrue(ring["deadlocked_at_end"])
        self.assertTrue(all(timer > 0 for timer in ring["timers_at_end"].values()))
        # 4 initial asserts + periodic refresh frames around the cycle.
        self.assertEqual(ring["assert_frames"], 4)
        self.assertGreaterEqual(ring["refresh_frames"], 24)

        # One cyclic storm path is reported with aligned ports/links.
        cyclic_paths = [p for p in report["storm_paths"] if p["cyclic"]]
        self.assertEqual(len(cyclic_paths), 1)
        path = cyclic_paths[0]
        self.assertEqual(set(path["ports"]), set(RING_PORTS))
        self.assertEqual(len(path["links"]), 4)

        # All data movement happens at tick 0 (initial batches); once the
        # pause frames land at tick 1 every transmitter is gated.
        tx_after_lock = sum(
            snap.ports[pid].tx_bytes_tick[3]
            for snap in result.ticks
            if snap.tick >= 1
            for pid in RING_PORTS
        )
        self.assertEqual(tx_after_lock, 0)
        tx_t0 = sum(result.ticks[0].ports[pid].tx_bytes_tick[3] for pid in RING_PORTS)
        self.assertEqual(tx_t0, 4 * 50)

        # Pause refresh keeps every gate armed at the end of the run.
        last = result.ticks[-1]
        for pid in RING_PORTS:
            self.assertGreater(last.ports[pid].tx_timer[3], 0, pid)

    def test_ring_deadlock_visible_mid_run_before_recovery(self):
        scenario = Scenario(
            name="ring-before-recovery",
            steps=25,
            control_blocking=True,
            ports=ring_ports(sink_rate=300),
            links=list(RING_LINKS),
            events=[SimEvent(time=0, type="congest", target="r3", sink_rate=0)],
        )
        result = Simulator(scenario).run()
        report = analyze(result)
        self.assertEqual(len(report["deadlock_rings"]), 1)
        self.assertTrue(report["deadlock_rings"][0]["deadlocked_at_end"])

    def test_ring_recovery_unwinds_in_root_first_order(self):
        scenario = Scenario(
            name="ring-recovery",
            steps=90,
            control_blocking=True,
            ports=ring_ports(sink_rate=300),
            links=list(RING_LINKS),
            events=[
                SimEvent(time=0, type="congest", target="r3", sink_rate=0,
                         note="root exit congested"),
                SimEvent(time=40, type="recover", target="r3",
                         note="link recovery restores sink drain"),
            ],
        )
        sim = Simulator(scenario)
        result = sim.run()
        report = analyze(result)
        self.assertEqual(sim.conservation_gap(result), 0)

        ring = report["deadlock_rings"][0]
        self.assertFalse(ring["deadlocked_at_end"])
        self.assertEqual(ring["timers_at_end"], {pid: 0 for pid in RING_PORTS})

        order = report["recovery_order"]
        port_order = [item["port_id"] for item in order]
        self.assertEqual(port_order, ["r3", "r2", "r1", "r0"])
        ticks = [item["recover_tick"] for item in order]
        self.assertTrue(all(t is not None for t in ticks))
        self.assertEqual(ticks[0], 40)  # root recovers on the event tick
        self.assertEqual(ticks, sorted(ticks))
        # The recovered sink drains all 1200 seeded bytes out of the ring.
        self.assertEqual(sim.sink_bytes["r3"][3], 1200)
        self.assertEqual(result.metrics["bytes_dropped"], 0)
        self.assertEqual(report["unrecovered"], [])

        cyclic = [p for p in report["storm_paths"] if p["cyclic"]][0]
        self.assertEqual(cyclic["ports"], ["r3", "r2", "r1", "r0"])
        self.assertEqual(cyclic["links"], ["l23", "l12", "l01", "l30"])


class RingScenarioFileTests(unittest.TestCase):
    def test_shipped_ring_scenario_runs_and_recovers(self):
        path = os.path.join(SCENARIO_DIR, "ring_deadlock.json")
        scenario = load_scenario(path)
        sim = Simulator(scenario)
        result = sim.run()
        report = analyze(result)
        self.assertEqual(sim.conservation_gap(result), 0)
        self.assertEqual(len(report["deadlock_rings"]), 1)
        self.assertEqual([i["port_id"] for i in report["recovery_order"]],
                         ["r3", "r2", "r1", "r0"])
        self.assertEqual(result.metrics["bytes_dropped"], 0)


if __name__ == "__main__":
    unittest.main()
