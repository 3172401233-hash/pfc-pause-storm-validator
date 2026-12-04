"""Command line interface: ``python -m pfc_sim run <scenario.json>`` and
``python -m pfc_sim demo``.
"""

import argparse
import json
import os
import sys
from typing import List, Optional

from .model import load_scenario, ScenarioError
from .engine import Simulator
from .analysis import analyze, format_report


def scenario_dirs() -> List[str]:
    dirs = []
    env_dir = os.environ.get("PFC_SIM_SCENARIOS")
    if env_dir:
        dirs.append(env_dir)
    cwd_scenarios = os.path.join(os.getcwd(), "scenarios")
    if os.path.isdir(cwd_scenarios):
        dirs.append(cwd_scenarios)
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    pkg_scenarios = os.path.join(pkg_parent, "scenarios")
    if os.path.isdir(pkg_scenarios):
        dirs.append(pkg_scenarios)
    return dirs


def find_scenario(name: str) -> Optional[str]:
    if os.path.exists(name):
        return name
    for directory in scenario_dirs():
        candidate = os.path.join(directory, name if name.endswith(".json") else name + ".json")
        if os.path.exists(candidate):
            return candidate
    return None


DEMO_SCENARIOS = [
    ("single_port.json", "单端口拥塞与暂停传播"),
    ("ring_deadlock.json", "环路 PFC 死锁与链路恢复"),
    ("headroom_exhausted.json", "Headroom 耗尽与控制帧阻塞"),
    ("multi_priority.json", "多优先级隔离"),
]


def run_path(path: str, out: Optional[str] = None, quiet: bool = False) -> int:
    try:
        scenario = load_scenario(path)
        result = Simulator(scenario).run()
        report = analyze(result)
    except (ScenarioError, json.JSONDecodeError, OSError) as exc:
        sys.stderr.write("场景加载/运行失败: %s\n" % exc)
        return 2

    if out:
        with open(out, "w", encoding="utf-8") as handle:
            json.dump(result.to_dict(), handle, ensure_ascii=False, indent=2, sort_keys=False)
        if not quiet:
            print("报告已写入 %s" % out)
    if not quiet:
        print(format_report(report))
    return 0


def run_demo(steps: Optional[int] = None) -> int:
    any_failure = False
    for filename, title in DEMO_SCENARIOS:
        path = find_scenario(filename)
        if path is None:
            sys.stderr.write("找不到内置场景 %s (请在仓库根目录运行)\n" % filename)
            any_failure = True
            continue
        try:
            scenario = load_scenario(path)
            if steps is not None:
                scenario.steps = steps
            result = Simulator(scenario).run()
            report = analyze(result)
        except Exception as exc:  # noqa: BLE001 - demo must report any failure
            sys.stderr.write("演示场景 %s 运行失败: %s\n" % (filename, exc))
            any_failure = True
            continue
        print("\n\n########## 演示: %s (%s) ##########" % (title, filename))
        print(format_report(report))
    return 1 if any_failure else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pfc_sim",
        description="PFC 暂停风暴 / 端口队列离散时间片模拟器 (所有帧均为模拟)",
    )
    sub = parser.add_subparsers(dest="command")

    run_parser = sub.add_parser("run", help="运行一个 JSON 场景")
    run_parser.add_argument("scenario", help="场景 JSON 文件路径或 scenarios/ 下的场景名")
    run_parser.add_argument("--out", help="把完整 JSON 报告写入该文件")
    run_parser.add_argument("--quiet", action="store_true", help="只写 --out, 不打印文本报告")

    demo_parser = sub.add_parser("demo", help="运行全部内置演示场景")
    demo_parser.add_argument("--steps", type=int, default=None, help="覆盖每个场景的时间片数")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "run":
        path = find_scenario(args.scenario)
        if path is None:
            sys.stderr.write("找不到场景: %s\n" % args.scenario)
            return 2
        return run_path(path, out=args.out, quiet=args.quiet)
    if args.command == "demo":
        return run_demo(steps=args.steps)
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
