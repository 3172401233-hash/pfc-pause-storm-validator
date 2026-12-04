import io
import json
import os
import contextlib
import tempfile
import unittest

from pfc_sim import cli

SCENARIO_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scenarios"))


class CLITests(unittest.TestCase):
    def test_run_scenario_prints_report_and_writes_json(self):
        scenario_path = os.path.join(SCENARIO_DIR, "single_port.json")
        with tempfile.TemporaryDirectory() as tmp:
            out_path = os.path.join(tmp, "report.json")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["run", scenario_path, "--out", out_path])
            self.assertEqual(rc, 0)
            text = buf.getvalue()
            self.assertIn("PFC 暂停风暴模拟报告", text)
            self.assertIn("dst -> sw2 -> sw1 -> h1", text)
            self.assertTrue(os.path.exists(out_path))
            with open(out_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            self.assertIn("report", payload)
            self.assertEqual(len(payload["report"]["storm_paths"]), 1)
            self.assertIn("trace", payload)
            self.assertGreater(len(payload["trace"]), 0)

    def test_run_named_scenario_from_scenarios_dir(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["run", "headroom_exhausted.json", "--quiet"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue(), "")  # --quiet without --out

    def test_run_missing_scenario_returns_error(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = cli.main(["run", "no_such_scenario.json"])
        self.assertEqual(rc, 2)
        self.assertIn("找不到场景", stderr.getvalue())

    def test_demo_runs_all_builtin_scenarios(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["demo"])
        self.assertEqual(rc, 0)
        text = buf.getvalue()
        self.assertIn("演示: 单端口拥塞与暂停传播", text)
        self.assertIn("演示: 环路 PFC 死锁与链路恢复", text)
        self.assertIn("演示: Headroom 耗尽与控制帧阻塞", text)
        self.assertIn("演示: 多优先级隔离", text)
        self.assertIn("暂停风暴路径", text)
        self.assertIn("死锁环", text)
        self.assertIn("Headroom 耗尽端口", text)
        self.assertIn("恢复顺序", text)
        self.assertIn("所有 PFC/数据帧均为仿真抽象", text)

    def test_no_args_prints_help(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main([])
        self.assertEqual(rc, 0)
        self.assertIn("pfc_sim", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
