"""Post-run analysis: storm paths, deadlock rings, exhausted ports and
recovery order, plus a human-readable Chinese report renderer.

Storm graph convention
----------------------
Edges are built only from *delivered* PauseFrames and follow PAUSE travel
direction: ``sender`` (the congested link dst that emitted the frame) ->
``receiver`` (the upstream link src whose transmit gate is armed).  Because
each simulated port has at most one incoming/outgoing data link, every
``(priority, sender)`` has at most one outgoing edge, so propagation paths
are deterministic chains or cycles.
"""

from typing import Any, Dict, List, Optional, Tuple

from .engine import SimulationResult


def _scenario_ports(result: SimulationResult) -> Dict[str, Any]:
    return {p.port_id: p for p in result.scenario.ports}


def _edge_graph(
    result: SimulationResult,
) -> Tuple[Dict[Tuple[int, str, str], Dict[str, Any]], Dict[Tuple[int, str], str]]:
    """Build the delivered pause-propagation edge graph.

    Returns ``edges`` keyed by ``(priority, sender, receiver)`` and ``nxt``
    mapping ``(priority, sender) -> receiver`` (out-degree <= 1).
    """
    edges: Dict[Tuple[int, str, str], Dict[str, Any]] = {}
    nxt: Dict[Tuple[int, str], str] = {}
    for frame in result.frames:
        if not frame.delivered:
            continue
        key = (frame.priority, frame.sender, frame.receiver)
        edge = edges.get(key)
        if edge is None:
            edge = {
                "priority": frame.priority,
                "sender": frame.sender,
                "receiver": frame.receiver,
                "link_id": frame.link_id,
                "first_tick": frame.tick_sent,
                "last_tick": frame.tick_sent,
                "frame_ids": [],
                "assert": 0,
                "refresh": 0,
                "xon": 0,
                "injected": 0,
            }
            edges[key] = edge
            nxt[(frame.priority, frame.sender)] = frame.receiver
        edge["frame_ids"].append(frame.frame_id)
        edge["first_tick"] = min(edge["first_tick"], frame.tick_sent)
        edge["last_tick"] = max(edge["last_tick"], frame.tick_sent)
        if frame.kind in ("assert", "refresh", "xon", "injected"):
            edge[frame.kind] += 1
    return edges, nxt


def _find_cycles(nxt: Dict[Tuple[int, str], str], priority: int) -> List[List[str]]:
    """Return normalized cycles (lists of port ids) for one priority."""
    cycles: List[List[str]] = []
    seen_signatures = set()
    nodes = sorted({node for (prio, node) in nxt.keys() if prio == priority})
    for start in nodes:
        path: List[str] = []
        index: Dict[str, int] = {}
        cur: Optional[str] = start
        while cur is not None and (priority, cur) in nxt:
            if cur in index:
                cycle = path[index[cur]:]
                lead = min(cycle)
                pos = cycle.index(lead)
                normalized = cycle[pos:] + cycle[:pos]
                signature = tuple(normalized)
                if signature not in seen_signatures:
                    seen_signatures.add(signature)
                    cycles.append(normalized)
                break
            index[cur] = len(path)
            path.append(cur)
            cur = nxt[(priority, cur)]
    return cycles


def _last_timer(result: SimulationResult, port_id: str, priority: int) -> int:
    if not result.ticks:
        return 0
    state = result.ticks[-1].ports.get(port_id)
    if state is None:
        return 0
    return state.tx_timer.get(priority, 0)


def _first_xon_tick(result: SimulationResult, port_id: str, priority: int, after: Optional[int] = None) -> Optional[int]:
    ticks = [
        f.tick_sent
        for f in result.frames
        if f.kind == "xon" and f.sender == port_id and f.priority == priority
        and (after is None or f.tick_sent >= after)
    ]
    return min(ticks) if ticks else None


def _snapshot_clear_tick(
    result: SimulationResult, port_id: str, priority: int, xon: int, after: Optional[int] = None
) -> Optional[int]:
    """First tick at/after ``after`` where water<=xon and gate timer==0."""
    for snap in result.ticks:
        if after is not None and snap.tick < after:
            continue
        state = snap.ports.get(port_id)
        if state is None:
            continue
        if state.water.get(priority, 0) <= xon and state.tx_timer.get(priority, 0) == 0:
            return snap.tick
    return None


def _first_active_tick(result: SimulationResult, port_id: str, priority: int, xoff: int) -> Optional[int]:
    """First tick where the port-priority shows congestion or a paused gate."""
    for snap in result.ticks:
        state = snap.ports.get(port_id)
        if state is None:
            continue
        if (
            state.water.get(priority, 0) >= xoff
            or state.tx_timer.get(priority, 0) > 0
            or state.asserted.get(priority, False)
        ):
            return snap.tick
    return None

def _recovery_anchor(result: SimulationResult) -> Optional[int]:
    """Tick of the last explicit recovery/link-recovery event."""
    anchors = [
        ev.time
        for ev in result.scenario.events
        if ev.type in ("recover", "link_recover", "link_up")
    ]
    return max(anchors) if anchors else None


def _rotate_cycle(cycle: List[str], root: Optional[str]) -> List[str]:
    if root is None or root not in cycle:
        return cycle
    pos = cycle.index(root)
    return cycle[pos:] + cycle[:pos]


def analyze(result: SimulationResult) -> Dict[str, Any]:
    """Compute the full analysis report and attach it to ``result``."""
    scenario = result.scenario
    ports = _scenario_ports(result)
    edges, nxt = _edge_graph(result)
    anchor = _recovery_anchor(result)

    priorities = sorted({p for port in scenario.ports for p in port.priorities})

    storm_paths: List[Dict[str, Any]] = []
    deadlock_rings: List[Dict[str, Any]] = []
    recovery_waves: List[Dict[str, Any]] = []
    storm_seq = 0

    # Event target used to rotate a cyclic recovery wave to its root.
    recovery_root_port: Optional[str] = None
    for ev in scenario.events:
        if ev.type in ("recover", "link_recover") and ev.target in ports:
            recovery_root_port = ev.target

    for priority in priorities:
        # ---- cyclic paths / deadlock rings --------------------------------
        cycles = _find_cycles(nxt, priority)
        for cycle in cycles:
            storm_seq += 1
            ring_ports = _rotate_cycle(cycle, recovery_root_port)
            edge_keys = [(priority, ring_ports[i], ring_ports[(i + 1) % len(ring_ports)]) for i in range(len(ring_ports))]
            link_ids: List[str] = []
            frame_ids: List[int] = []
            counts = {"assert": 0, "refresh": 0, "xon": 0, "injected": 0}
            first_tick: Optional[int] = None
            last_tick: Optional[int] = None
            for key in edge_keys:
                edge = edges.get(key)
                if edge is None:
                    continue
                link_ids.append(edge["link_id"])
                frame_ids.extend(edge["frame_ids"])
                for kind in counts:
                    counts[kind] += edge[kind]
                first_tick = edge["first_tick"] if first_tick is None else min(first_tick, edge["first_tick"])
                last_tick = edge["last_tick"] if last_tick is None else max(last_tick, edge["last_tick"])
            timers_end = {pid: _last_timer(result, pid, priority) for pid in cycle}
            still_paused = all(t > 0 for t in timers_end.values())
            ring = {
                "ring_id": "ring-p%d-%d" % (priority, storm_seq),
                "priority": priority,
                "ports": ring_ports,
                "link_order": link_ids,
                "hop_count": len(cycle),
                "first_tick": first_tick,
                "last_tick": last_tick,
                "frame_count": len(frame_ids),
                "assert_frames": counts["assert"],
                "refresh_frames": counts["refresh"],
                "xon_frames": counts["xon"],
                "timers_at_end": timers_end,
                "deadlocked_at_end": still_paused,
                "broke_at_end": not still_paused,
            }
            deadlock_rings.append(ring)
            storm_paths.append(
                {
                    "storm_id": ring["ring_id"].replace("ring-", "storm-"),
                    "priority": priority,
                    "kind": "cyclic",
                    "cyclic": True,
                    "root_port": ring_ports[0],
                    "ports": ring_ports,
                    "links": link_ids,
                    "hop_count": len(cycle),
                    "first_tick": first_tick,
                    "last_tick": last_tick,
                    "frame_count": len(frame_ids),
                    "assert_frames": counts["assert"],
                    "refresh_frames": counts["refresh"],
                    "xon_frames": counts["xon"],
                    "deadlocked_at_end": still_paused,
                }
            )
            recovery_waves.append(
                _build_wave(result, ring["ring_id"], priority, ring_ports, ports, anchor)
            )

        # ---- linear propagation paths --------------------------------------
        receivers = {edge["receiver"] for key, edge in edges.items() if key[0] == priority}
        senders = {edge["sender"] for key, edge in edges.items() if key[0] == priority}
        roots = sorted(senders - receivers)
        for root in roots:
            path: List[str] = []
            cur: Optional[str] = root
            seen = set()
            # The path includes every edge sender *and* the final upstream
            # receiver (the endpoint that never emits its own pause).
            path.append(root)
            while (priority, cur) in nxt:
                nxt_node = nxt[(priority, cur)]
                if nxt_node in seen:
                    break
                seen.add(cur)
                path.append(nxt_node)
                cur = nxt_node
            if not path:
                continue
            storm_seq += 1
            edge_keys = [(priority, path[i], path[i + 1]) for i in range(len(path) - 1)]
            link_ids = []
            frame_ids = []
            counts = {"assert": 0, "refresh": 0, "xon": 0, "injected": 0}
            first_tick = None
            last_tick = None
            for key in edge_keys:
                edge = edges.get(key)
                if edge is None:
                    continue
                link_ids.append(edge["link_id"])
                frame_ids.extend(edge["frame_ids"])
                for kind in counts:
                    counts[kind] += edge[kind]
                first_tick = edge["first_tick"] if first_tick is None else min(first_tick, edge["first_tick"])
                last_tick = edge["last_tick"] if last_tick is None else max(last_tick, edge["last_tick"])
            storm_id = "storm-p%d-%d" % (priority, storm_seq)
            storm_paths.append(
                {
                    "storm_id": storm_id,
                    "priority": priority,
                    "kind": "linear",
                    "cyclic": False,
                    "root_port": root,
                    "ports": path,
                    "links": link_ids,
                    "hop_count": len(path) - 1,
                    "first_tick": first_tick,
                    "last_tick": last_tick,
                    "frame_count": len(frame_ids),
                    "assert_frames": counts["assert"],
                    "refresh_frames": counts["refresh"],
                    "xon_frames": counts["xon"],
                    "deadlocked_at_end": False,
                }
            )
            recovery_waves.append(_build_wave(result, storm_id, priority, path, ports, anchor))

    storm_paths.sort(
        key=lambda s: (s["priority"], s["first_tick"] is None, s["first_tick"] or 0, s["storm_id"])
    )
    deadlock_rings.sort(key=lambda r: (r["priority"], r["first_tick"] is None, r["first_tick"] or 0))
    recovery_waves.sort(key=lambda w: (w["priority"], w["storm_id"]))

    # ---- exhausted ports / headroom --------------------------------------
    exhausted_by_port: Dict[str, Dict[str, Any]] = {}
    for (pid, prio), first_tick in sorted(result.first_exhaust.items(), key=lambda kv: kv[1]):
        port_cfg = ports[pid]
        cfg = port_cfg.config_for(prio)
        last_state = result.ticks[-1].ports[pid] if result.ticks else None
        dropped_cum = last_state.dropped_cum.get(prio, 0) if last_state else 0
        final_water = last_state.water.get(prio, 0) if last_state else 0
        entry = exhausted_by_port.setdefault(
            pid,
            {"port_id": pid, "node": port_cfg.node, "first_exhaust_tick": first_tick, "priorities": []},
        )
        entry["first_exhaust_tick"] = min(entry["first_exhaust_tick"], first_tick)
        entry["priorities"].append(
            {
                "priority": prio,
                "first_exhaust_tick": first_tick,
                "peak_water": result.peak_water.get((pid, prio), 0),
                "xoff": cfg.xoff,
                "xon": cfg.xon,
                "headroom": cfg.headroom,
                "overflow_limit": cfg.overflow_limit,
                "dropped_bytes": dropped_cum,
                "final_water": final_water,
            }
        )
    exhausted_ports = sorted(exhausted_by_port.values(), key=lambda e: e["first_exhaust_tick"])

    blocked_frames = [
        {
            "frame_id": f.frame_id,
            "tick": f.tick_sent,
            "port": f.sender,
            "link": f.link_id,
            "priority": f.priority,
            "kind": f.kind,
            "reason": f.block_reason,
        }
        for f in result.frames
        if f.blocked
    ]

    # ---- per-key snapshot recovery (health view, tick ordered) -----------
    storm_keys = set()
    for key, edge in edges.items():
        storm_keys.add((edge["sender"], edge["priority"]))
        storm_keys.add((edge["receiver"], edge["priority"]))
    for pid, prio in result.first_exhaust:
        storm_keys.add((pid, prio))

    recovery_steps: List[Dict[str, Any]] = []
    unrecovered: List[Dict[str, Any]] = []
    for pid, prio in sorted(storm_keys):
        cfg = ports[pid].config_for(prio)
        clear_after = anchor
        if clear_after is None:
            clear_after = _first_active_tick(result, pid, prio, cfg.xoff)
        clear_tick = _snapshot_clear_tick(result, pid, prio, cfg.xon, after=clear_after)
        if clear_tick is None:
            unrecovered.append(
                {"port_id": pid, "priority": prio, "timer_at_end": _last_timer(result, pid, prio)}
            )
        else:
            recovery_steps.append({"port_id": pid, "priority": prio, "recover_tick": clear_tick})
    recovery_steps.sort(key=lambda s: (s["recover_tick"], s["port_id"], s["priority"]))

    # Primary recovery order: causality-ordered wave of the first storm path.
    primary_wave = recovery_waves[0]["order"] if recovery_waves else []
    recovery_order = [
        {"port_id": item["port_id"], "priority": item["priority"], "recover_tick": item["recover_tick"], "via": item["via"]}
        for item in primary_wave
    ]

    xon_wave: List[Dict[str, Any]] = []
    for wave in recovery_waves:
        for item in wave["order"]:
            if item["via"] == "xon" and item["recover_tick"] is not None:
                xon_wave.append(
                    {"port_id": item["port_id"], "priority": item["priority"], "xon_tick": item["recover_tick"]}
                )
    xon_wave.sort(key=lambda x: (x["xon_tick"], x["port_id"]))

    report = {
        "scenario": {
            "name": scenario.name,
            "description": scenario.description,
            "steps": scenario.steps,
            "tick_us": scenario.tick_us,
            "control_blocking": scenario.control_blocking,
            "recovery_anchor_tick": anchor,
        },
        "metrics": result.metrics,
        "storm_paths": storm_paths,
        "deadlock_rings": deadlock_rings,
        "exhausted_ports": exhausted_ports,
        "control_blocked_frames": blocked_frames,
        "recovery_order": recovery_order,
        "recovery_waves": recovery_waves,
        "recovery_steps": recovery_steps,
        "unrecovered": unrecovered,
        "xon_wave": xon_wave,
        "frames": [f.to_dict() for f in result.frames],
        "log": result.log,
        "trace": [snap.to_dict() for snap in result.ticks],
    }
    result.report = report
    return report


def _build_wave(
    result: SimulationResult,
    storm_id: str,
    priority: int,
    ordered_ports: List[str],
    ports: Dict[str, Any],
    anchor: Optional[int],
) -> Dict[str, Any]:
    """Assign a recovery tick to each port along the storm propagation order."""
    order: List[Dict[str, Any]] = []
    for pid in ordered_ports:
        cfg = ports[pid].config_for(priority)
        xon_tick = _first_xon_tick(result, pid, priority, after=anchor)
        if xon_tick is not None:
            order.append({"port_id": pid, "priority": priority, "recover_tick": xon_tick, "via": "xon"})
            continue
        # With a recovery anchor, only look at the unwind window.  Without an
        # anchor, require a prior storm-active tick so the initial empty state
        # at tick 0 is not mistaken for recovery.
        after = anchor
        if after is None:
            after = _first_active_tick(result, pid, priority, cfg.xoff)
        clear_tick = _snapshot_clear_tick(result, pid, priority, cfg.xon, after=after)
        if clear_tick is not None:
            order.append({"port_id": pid, "priority": priority, "recover_tick": clear_tick, "via": "snapshot"})
        else:
            order.append({"port_id": pid, "priority": priority, "recover_tick": None, "via": "unrecovered"})
    return {"storm_id": storm_id, "priority": priority, "anchor_tick": anchor, "order": order}


def build_report(result: SimulationResult) -> Dict[str, Any]:
    """Alias for :func:`analyze`."""
    return analyze(result)


def format_report(report: Dict[str, Any]) -> str:
    """Render the analysis report as a readable Chinese text report."""
    lines: List[str] = []
    scn = report.get("scenario", {})
    metrics = report.get("metrics", {})
    lines.append("=" * 72)
    lines.append("PFC 暂停风暴模拟报告  场景: %s" % scn.get("name", "?"))
    if scn.get("description"):
        lines.append("说明: %s" % scn["description"])
    lines.append("时间片: %s ticks (tick_us=%s)  控制帧阻塞=%s  恢复锚点 tick=%s" % (
        scn.get("steps", 0), scn.get("tick_us", 1.0), scn.get("control_blocking"),
        scn.get("recovery_anchor_tick")))
    lines.append("-" * 72)
    lines.append("统计: 初始水位 %s B + 注入 %s B | 沉底排空 %s B | 丢包 %s B | 期末水位 %s B | 在途数据 %s B" % (
        metrics.get("initial_water_bytes", 0),
        metrics.get("bytes_injected", 0),
        metrics.get("bytes_drained_to_sink", 0),
        metrics.get("bytes_dropped", 0),
        metrics.get("final_water_bytes", 0),
        metrics.get("data_bytes_in_flight_end", 0),
    ))
    lines.append("逐跳发送 %s B / 队列接收 %s B | PFC 帧: 发送 %d | 送达 %d | 阻塞 %d | 取消 %d (控制面阻塞 %d)" % (
        metrics.get("bytes_transmitted", 0),
        metrics.get("bytes_delivered_to_queues", 0),
        metrics.get("pause_frames_sent", 0),
        metrics.get("pause_frames_delivered", 0),
        metrics.get("pause_frames_blocked", 0),
        metrics.get("pause_frames_cancelled", 0),
        metrics.get("control_blocked_count", 0),
    ))

    paths = report.get("storm_paths", [])
    lines.append("-" * 72)
    lines.append("暂停风暴路径 (%d 条):" % len(paths))
    if not paths:
        lines.append("  (无已传播的 pause 边)")
    for path in paths:
        tag = "环路/死锁" if path.get("cyclic") else "线性传播"
        lines.append("  [%s] %s  优先级 P%s  类型=%s" % (
            tag, path["storm_id"], path["priority"], path.get("kind")))
        lines.append("    路径(pause 传播方向): %s" % " -> ".join(path["ports"]))
        lines.append("    链路: %s" % " -> ".join(path.get("links", [])))
        lines.append("    时间片: %s..%s | 帧数=%d (assert=%d refresh=%d xon=%d) | 跳数=%d" % (
            path.get("first_tick"), path.get("last_tick"), path.get("frame_count"),
            path.get("assert_frames", 0), path.get("refresh_frames", 0),
            path.get("xon_frames", 0), path.get("hop_count", 0)))
        if path.get("cyclic"):
            lines.append("    环末状态: %s" % (
                "仍全部暂停 => 死锁持续" if path.get("deadlocked_at_end") else "环已被打破"))

    rings = report.get("deadlock_rings", [])
    if rings:
        lines.append("-" * 72)
        lines.append("死锁环 (%d 个):" % len(rings))
        for ring in rings:
            lines.append("  %s P%s: %s" % (
                ring["ring_id"], ring["priority"], " -> ".join(ring["ports"] + [ring["ports"][0]])))
            lines.append("    结束时各端口 pause 定时器: %s" % ring.get("timers_at_end", {}))
            lines.append("    结论: %s" % ("死锁未解除 (refresh 维持循环等待)" if ring["deadlocked_at_end"] else "已恢复"))

    exhausted = report.get("exhausted_ports", [])
    lines.append("-" * 72)
    lines.append("Headroom 耗尽端口 (%d 个):" % len(exhausted))
    if not exhausted:
        lines.append("  (无端口越过 xoff+headroom 硬限)")
    for entry in exhausted:
        lines.append("  端口 %s (node=%s) 首次耗尽 tick=%s" % (
            entry["port_id"], entry.get("node", ""), entry["first_exhaust_tick"]))
        for prio in entry["priorities"]:
            lines.append(
                "    P%s: 首次=%s 峰值水位=%s xoff=%s headroom=%s 硬限=%s 累计丢包=%s B 末水位=%s"
                % (prio["priority"], prio["first_exhaust_tick"], prio["peak_water"],
                   prio["xoff"], prio["headroom"], prio["overflow_limit"],
                   prio["dropped_bytes"], prio["final_water"])
            )
    blocked = report.get("control_blocked_frames", [])
    if blocked:
        lines.append("  被阻塞的控制/PFC 帧 (%d):" % len(blocked))
        for item in blocked[:10]:
            lines.append("    tick=%s frame=%s port=%s link=%s P%s %s -> %s" % (
                item["tick"], item["frame_id"], item["port"], item["link"],
                item["priority"], item["kind"], item["reason"]))
        if len(blocked) > 10:
            lines.append("    ... 其余 %d 条见 JSON 报告" % (len(blocked) - 10))

    lines.append("-" * 72)
    lines.append("恢复顺序 (沿风暴传播路径的恢复波次):")
    order = report.get("recovery_order", [])
    if not order:
        lines.append("  (无恢复记录)")
    for idx, item in enumerate(order, 1):
        tick_text = "未恢复" if item["recover_tick"] is None else "t=%s" % item["recover_tick"]
        lines.append("  %d. %s P%s  %s (%s)" % (
            idx, item["port_id"], item["priority"], tick_text, item["via"]))
    waves = report.get("recovery_waves", [])
    if len(waves) > 1:
        lines.append("  全部恢复波:")
        for wave in waves:
            seq = " -> ".join(
                "%s@%s/%s" % (it["port_id"], it["recover_tick"], it["via"]) for it in wave["order"]
            )
            lines.append("    %s P%s: %s" % (wave["storm_id"], wave["priority"], seq))
    steps = report.get("recovery_steps", [])
    if steps:
        lines.append("  快照清零明细: %s" % ", ".join(
            "%s/P%s@t%s" % (s["port_id"], s["priority"], s["recover_tick"]) for s in steps))
    unrecovered = report.get("unrecovered", [])
    if unrecovered:
        lines.append("  未恢复: %s" % ", ".join(
            "%s/P%s(timer=%s)" % (u["port_id"], u["priority"], u["timer_at_end"]) for u in unrecovered))

    lines.append("=" * 72)
    lines.append("注: 本报告全部来自离散时间片模拟; 所有 PFC/数据帧均为仿真抽象, 不涉及真实网络。")
    return "\n".join(lines)
