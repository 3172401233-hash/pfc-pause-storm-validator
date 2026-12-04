"""Discrete time-slice PFC / port-queue simulator.

Each tick executes these deterministic phases in order:

1. Apply scheduled events (congestion / recovery / link state / injected
   pause frames).
2. Deliver PauseFrames whose propagation delay has elapsed; update receive
   gate timers.
3. Deliver data chunks whose propagation delay has elapsed into dst queues.
4. Add external offered-load injections into source port queues.
5. Service queues: terminal ports drain to the sink; intermediate ports
   transmit onto their outgoing link when the PFC gate is open and the
   link is up.  Optional local sink exits drain first.
6. Enforce headroom / hard queue limit on the post-service backlog: excess
   bytes are dropped and the port-priority is marked headroom-exhausted.
7. Run the local congestion FSM for every port-priority on the final water
   level and emit assert / refresh / XON PauseFrames (subject to control
   blocking).
8. Decrement pause timers and record the tick snapshot.

All quantities are integers and the run is fully deterministic.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .model import Scenario, SimEvent, LinkConfig, scenario_from_dict
from .state_machine import PFCStateMachine, ActionKind, FrameKind


@dataclass
class PauseFrame:
    """A simulated PFC PAUSE (duration>0) or XON (duration==0) frame."""

    frame_id: int
    tick_sent: int
    link_id: str
    priority: int
    duration: int
    kind: str
    sender: str       # port that generated the frame (link dst)
    receiver: str     # port that receives it (link src)
    arrive_tick: int
    delivered: bool = False
    blocked: bool = False
    cancelled: bool = False
    tick_delivered: Optional[int] = None
    block_reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "frame_id": self.frame_id,
            "tick_sent": self.tick_sent,
            "tick_delivered": self.tick_delivered,
            "arrive_tick": self.arrive_tick,
            "link_id": self.link_id,
            "priority": self.priority,
            "duration": self.duration,
            "kind": self.kind,
            "sender": self.sender,
            "receiver": self.receiver,
            "delivered": self.delivered,
            "blocked": self.blocked,
            "cancelled": self.cancelled,
            "block_reason": self.block_reason,
        }


@dataclass
class DataChunk:
    """A batch of simulated data bytes in flight over a link."""

    chunk_id: int
    arrive_tick: int
    link_id: str
    priority: int
    num_bytes: int
    sender: str
    receiver: str


@dataclass
class PortTickState:
    tick: int
    port_id: str
    water: Dict[int, int] = field(default_factory=dict)
    tx_timer: Dict[int, int] = field(default_factory=dict)
    asserted: Dict[int, bool] = field(default_factory=dict)
    gate_state: Dict[int, str] = field(default_factory=dict)
    headroom_used: Dict[int, int] = field(default_factory=dict)
    dropped_cum: Dict[int, int] = field(default_factory=dict)
    drop_bytes_tick: Dict[int, int] = field(default_factory=dict)
    tx_bytes_tick: Dict[int, int] = field(default_factory=dict)
    sink_bytes_tick: Dict[int, int] = field(default_factory=dict)
    pauses_sent_tick: int = 0
    pauses_received_tick: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tick": self.tick,
            "port_id": self.port_id,
            "water": {str(k): v for k, v in self.water.items()},
            "tx_timer": {str(k): v for k, v in self.tx_timer.items()},
            "asserted": {str(k): v for k, v in self.asserted.items()},
            "gate_state": {str(k): v for k, v in self.gate_state.items()},
            "headroom_used": {str(k): v for k, v in self.headroom_used.items()},
            "dropped_cum": {str(k): v for k, v in self.dropped_cum.items()},
            "drop_bytes_tick": {str(k): v for k, v in self.drop_bytes_tick.items()},
            "tx_bytes_tick": {str(k): v for k, v in self.tx_bytes_tick.items()},
            "sink_bytes_tick": {str(k): v for k, v in self.sink_bytes_tick.items()},
            "pauses_sent_tick": self.pauses_sent_tick,
            "pauses_received_tick": self.pauses_received_tick,
        }


@dataclass
class TickSnapshot:
    tick: int
    ports: Dict[str, PortTickState]
    pause_frames_in_flight: int
    data_bytes_in_flight: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tick": self.tick,
            "pause_frames_in_flight": self.pause_frames_in_flight,
            "data_bytes_in_flight": self.data_bytes_in_flight,
            "ports": {pid: state.to_dict() for pid, state in self.ports.items()},
        }

    def port(self, port_id: str) -> PortTickState:
        return self.ports[port_id]


@dataclass
class SimulationResult:
    scenario: Scenario
    ticks: List[TickSnapshot]
    frames: List[PauseFrame]
    log: List[Dict[str, Any]]
    metrics: Dict[str, Any]
    first_exhaust: Dict[Tuple[str, int], int] = field(default_factory=dict)
    peak_water: Dict[Tuple[str, int], int] = field(default_factory=dict)
    report: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scenario": {
                "name": self.scenario.name,
                "steps": self.scenario.steps,
                "tick_us": self.scenario.tick_us,
                "description": self.scenario.description,
                "control_blocking": self.scenario.control_blocking,
            },
            "metrics": self.metrics,
            "frames": [f.to_dict() for f in self.frames],
            "log": self.log,
            "trace": [snap.to_dict() for snap in self.ticks],
            "report": self.report,
        }


class Simulator:
    """Runs a :class:`Scenario` tick by tick."""

    def __init__(self, scenario: Scenario):
        scenario.validate()
        self.scenario = scenario
        self.ports = scenario.port_map()
        self.links = scenario.link_map()

        self.out_link: Dict[str, LinkConfig] = {}
        self.in_link: Dict[str, LinkConfig] = {}
        for link in scenario.links:
            self.out_link[link.src] = link
            self.in_link[link.dst] = link

        self.sm: Dict[Tuple[str, int], PFCStateMachine] = {}
        self.water: Dict[str, Dict[int, int]] = {}
        self.dropped: Dict[str, Dict[int, int]] = {}
        self.sink_bytes: Dict[str, Dict[int, int]] = {}
        for port in scenario.ports:
            self.water[port.port_id] = {
                prio: int(port.initial_water.get(prio, 0)) for prio in port.priorities
            }
            self.dropped[port.port_id] = {prio: 0 for prio in port.priorities}
            self.sink_bytes[port.port_id] = {prio: 0 for prio in port.priorities}
            for prio in port.priorities:
                self.sm[(port.port_id, prio)] = PFCStateMachine(
                    port.port_id, prio, port.config_for(prio)
                )

        self.rate_override: Dict[str, int] = {}
        self.sink_override: Dict[str, int] = {}
        self.link_up: Dict[str, bool] = {lid: bool(link.up) for lid, link in self.links.items()}

        self.events_by_tick: Dict[int, List[SimEvent]] = {}
        for event in scenario.events:
            self.events_by_tick.setdefault(event.time, []).append(event)

        self.frames: List[PauseFrame] = []
        self.pause_queue: List[PauseFrame] = []
        self.data_inflight: List[DataChunk] = []
        self.log: List[Dict[str, Any]] = []
        self.ticks: List[TickSnapshot] = []

        self.frame_seq = 0
        self.chunk_seq = 0
        self.total_injected = 0
        self.total_tx_bytes = 0
        self.total_delivered_bytes = 0
        self.total_sink_bytes = 0
        self.total_dropped = 0
        self.control_blocked_frames: List[PauseFrame] = []
        self.cancelled_frames: List[PauseFrame] = []
        self.first_exhaust: Dict[Tuple[str, int], int] = {}
        self.peak_water: Dict[Tuple[str, int], int] = {}
        self.exhausted_now: set = set()

        # Per-tick counters, reset at the start of each step.
        self.tick_drop: Dict[Tuple[str, int], int] = {}
        self.tick_tx: Dict[Tuple[str, int], int] = {}
        self.tick_sink: Dict[Tuple[str, int], int] = {}
        self.tick_pause_sent: Dict[str, int] = {}
        self.tick_pause_recv: Dict[str, int] = {}
        self.tick_control_blocked = 0

    # ------------------------------------------------------------------ run
    def run(self) -> SimulationResult:
        for tick in range(self.scenario.steps):
            self.step(tick)
        return self.build_result()

    def build_result(self) -> SimulationResult:
        inflight_bytes = sum(chunk.num_bytes for chunk in self.data_inflight)
        initial_water = sum(
            port.initial_water.get(prio, 0)
            for port in self.scenario.ports
            for prio in port.priorities
        )
        final_water = sum(self.water[pid][p] for pid in self.water for p in self.water[pid])
        metrics = {
            "steps": self.scenario.steps,
            "initial_water_bytes": initial_water,
            "final_water_bytes": final_water,
            "bytes_injected": self.total_injected,
            "bytes_transmitted": self.total_tx_bytes,
            "bytes_delivered_to_queues": self.total_delivered_bytes,
            "bytes_drained_to_sink": self.total_sink_bytes,
            "bytes_dropped": self.total_dropped,
            "data_bytes_in_flight_end": inflight_bytes,
            "pause_frames_sent": len(self.frames),
            "pause_frames_delivered": sum(1 for f in self.frames if f.delivered),
            "pause_frames_blocked": sum(1 for f in self.frames if f.blocked),
            "pause_frames_cancelled": sum(1 for f in self.frames if f.cancelled),
            "control_blocked_count": len(self.control_blocked_frames),
            "pause_frames_in_flight_end": len(self.pause_queue),
        }
        return SimulationResult(
            scenario=self.scenario,
            ticks=self.ticks,
            frames=list(self.frames),
            log=list(self.log),
            metrics=metrics,
            first_exhaust=dict(self.first_exhaust),
            peak_water=dict(self.peak_water),
        )

    def conservation_gap(self, result: Optional[SimulationResult] = None) -> int:
        """Return injected+initial - (final+dropped+sink+in-flight).

        A correct simulator yields 0 (bytes are only moved, dropped or
        delivered to a sink).
        """
        result = result or self.build_result()
        m = result.metrics
        accounted = (
            m["final_water_bytes"]
            + m["bytes_dropped"]
            + m["bytes_drained_to_sink"]
            + m["data_bytes_in_flight_end"]
        )
        source = m["initial_water_bytes"] + m["bytes_injected"]
        return source - accounted

    # ----------------------------------------------------------------- step
    def step(self, tick: int) -> None:
        self.tick_drop = {}
        self.tick_tx = {}
        self.tick_sink = {}
        self.tick_pause_sent = {pid: 0 for pid in self.ports}
        self.tick_pause_recv = {pid: 0 for pid in self.ports}
        self.tick_control_blocked = 0
        self.exhausted_now = set()

        # Order matters: arrivals are added first, then queues are serviced so
        # that PFC thresholds are evaluated on the post-drain backlog.  A port
        # that can drain this tick's arrivals therefore never asserts a false
        # pause; only sustained overload (backlog survives service) triggers
        # PFC.  Headroom enforcement runs after service and before frame
        # generation so the control-blocking decision sees the true pressure.
        self._apply_events(tick)
        self._deliver_pause_frames(tick)
        self._deliver_data_chunks(tick)
        self._apply_injections(tick)
        self._service_queues(tick)
        self._enforce_headroom(tick)
        self._generate_pause_frames(tick)
        self._end_tick(tick)

    # ------------------------------------------------------------- phases
    def _log(self, tick: int, event_type: str, **payload: Any) -> None:
        record = {"tick": tick, "type": event_type}
        record.update(payload)
        self.log.append(record)

    def _apply_events(self, tick: int) -> None:
        for event in self.events_by_tick.get(tick, []):
            etype = event.type
            if etype == "congest":
                # Explicit rate/sink overrides are applied independently; when
                # neither is given, a congestion event stops the port's main
                # service entirely (rate 0).
                if event.rate is not None:
                    self.rate_override[event.target] = event.rate
                if event.sink_rate is not None:
                    self.sink_override[event.target] = event.sink_rate
                if event.rate is None and event.sink_rate is None:
                    self.rate_override[event.target] = 0
                self._log(
                    tick,
                    "congestion",
                    target=event.target,
                    rate=self.rate_override.get(event.target),
                    sink_rate=event.sink_rate,
                    note=event.note,
                )
            elif etype == "recover":
                self.rate_override.pop(event.target, None)
                self.sink_override.pop(event.target, None)
                self._log(tick, "recovery", target=event.target, note=event.note)
            elif etype == "link_down":
                link_id = event.target or event.link or ""
                self.link_up[link_id] = False
                self._log(tick, "link_down", link=link_id, note=event.note)
            elif etype == "link_up":
                link_id = event.target or event.link or ""
                self.link_up[link_id] = True
                self._log(tick, "link_up", link=link_id, note=event.note)
            elif etype == "link_recover":
                link_id = event.target or event.link or ""
                self.link_up[link_id] = True
                cancelled = []
                for frame in list(self.pause_queue):
                    if frame.link_id == link_id:
                        frame.cancelled = True
                        frame.block_reason = "cancelled by link recovery reset"
                        self.pause_queue.remove(frame)
                        self.cancelled_frames.append(frame)
                        cancelled.append(frame.frame_id)
                link = self.links[link_id]
                priorities = [event.priority] if event.priority is not None else self.ports[link.src].priorities
                for prio in priorities:
                    sm = self.sm.get((link.src, prio))
                    if sm is not None:
                        sm.force_clear_gate()
                self._log(
                    tick,
                    "link_recover",
                    link=link_id,
                    src=link.src,
                    dst=link.dst,
                    cancelled_frames=cancelled,
                    cleared_priorities=priorities,
                    note=event.note,
                )
            elif etype == "inject_pause":
                link_id = event.link or event.target or ""
                link = self.links[link_id]
                frame = self._build_frame(
                    tick, link, event.priority, event.duration or 0, FrameKind.INJECTED
                )
                self.frames.append(frame)
                self.pause_queue.append(frame)
                self.tick_pause_sent[frame.sender] += 1
                self._log(
                    tick,
                    "pause_injected",
                    frame_id=frame.frame_id,
                    link=link_id,
                    priority=frame.priority,
                    duration=frame.duration,
                    sender=frame.sender,
                    receiver=frame.receiver,
                )

    def _build_frame(
        self, tick: int, link: LinkConfig, priority: int, duration: int, kind: FrameKind
    ) -> PauseFrame:
        self.frame_seq += 1
        return PauseFrame(
            frame_id=self.frame_seq,
            tick_sent=tick,
            link_id=link.link_id,
            priority=priority,
            duration=duration,
            kind=kind.value,
            sender=link.dst,
            receiver=link.src,
            arrive_tick=tick + link.delay,
        )

    def _deliver_pause_frames(self, tick: int) -> None:
        due = [f for f in self.pause_queue if f.arrive_tick <= tick]
        for frame in due:
            self.pause_queue.remove(frame)
            sm = self.sm.get((frame.receiver, frame.priority))
            if sm is None:
                # Should not happen for validated scenarios.
                continue
            sm.receive_pause(frame.duration, tick)
            frame.delivered = True
            frame.tick_delivered = tick
            self.tick_pause_recv[frame.receiver] += 1
            self._log(
                tick,
                "pause_delivered",
                frame_id=frame.frame_id,
                link=frame.link_id,
                priority=frame.priority,
                duration=frame.duration,
                sender=frame.sender,
                receiver=frame.receiver,
                new_timer=sm.tx_timer,
                kind=frame.kind,
            )

    def _deliver_data_chunks(self, tick: int) -> None:
        due = [c for c in self.data_inflight if c.arrive_tick <= tick]
        for chunk in due:
            self.data_inflight.remove(chunk)
            self.water[chunk.receiver][chunk.priority] += chunk.num_bytes
            self.total_delivered_bytes += chunk.num_bytes

    def _apply_injections(self, tick: int) -> None:
        for injection in self.scenario.injections:
            if injection.active(tick) and injection.bytes_per_tick > 0:
                self.water[injection.port][injection.priority] += injection.bytes_per_tick
                self.total_injected += injection.bytes_per_tick

    def _enforce_headroom(self, tick: int) -> None:
        for port in self.scenario.ports:
            pid = port.port_id
            for prio in port.priorities:
                cfg = port.config_for(prio)
                key = (pid, prio)
                water = self.water[pid][prio]
                peak = self.peak_water.get(key, 0)
                if water > peak:
                    self.peak_water[key] = water
                limit = cfg.overflow_limit
                if water >= limit:
                    self.exhausted_now.add(key)
                    if key not in self.first_exhaust:
                        self.first_exhaust[key] = tick
                if water > limit:
                    excess = water - limit
                    self.water[pid][prio] = limit
                    self.dropped[pid][prio] += excess
                    self.total_dropped += excess
                    self.tick_drop[key] = self.tick_drop.get(key, 0) + excess
                    self._log(
                        tick,
                        "drop",
                        port=pid,
                        node=port.node,
                        priority=prio,
                        dropped_bytes=excess,
                        water_before_cap=water,
                        limit=limit,
                        dropped_cum=self.dropped[pid][prio],
                        reason="queue beyond xoff+headroom",
                    )

    def _generate_pause_frames(self, tick: int) -> None:
        for port in self.scenario.ports:
            pid = port.port_id
            in_link = self.in_link.get(pid)
            for prio in port.priorities:
                sm = self.sm[(pid, prio)]
                action = sm.evaluate_queue(self.water[pid][prio], tick)
                if action.kind == ActionKind.NONE:
                    continue
                if in_link is None:
                    # Source/terminal port with no upstream link: its queue can
                    # only overflow; there is no PFC peer to notify.
                    if action.kind == ActionKind.SEND_PAUSE and sm.assert_count == 1:
                        self._log(
                            tick,
                            "pause_skipped_no_upstream",
                            port=pid,
                            priority=prio,
                            water=self.water[pid][prio],
                        )
                    continue

                frame = self._build_frame(
                    tick, in_link, prio, action.duration, action.frame_kind
                )
                reason = self._block_reason(pid, prio, in_link)
                if reason is not None:
                    frame.blocked = True
                    frame.block_reason = reason
                    self.frames.append(frame)
                    self.control_blocked_frames.append(frame)
                    self.tick_control_blocked += 1
                    self._log(
                        tick,
                        "control_blocked",
                        frame_id=frame.frame_id,
                        link=in_link.link_id,
                        port=pid,
                        priority=prio,
                        kind=frame.kind,
                        duration=frame.duration,
                        reason=reason,
                    )
                else:
                    self.frames.append(frame)
                    self.pause_queue.append(frame)
                    self.tick_pause_sent[pid] += 1
                    self._log(
                        tick,
                        "pause_sent",
                        frame_id=frame.frame_id,
                        link=in_link.link_id,
                        priority=prio,
                        kind=frame.kind,
                        duration=frame.duration,
                        sender=frame.sender,
                        receiver=frame.receiver,
                        water=self.water[pid][prio],
                    )

    def _block_reason(self, pid: str, prio: int, link: LinkConfig) -> Optional[str]:
        if not self.link_up[link.link_id]:
            return "link %s is down" % link.link_id
        if self.scenario.control_blocking and (pid, prio) in self.exhausted_now:
            return "headroom exhausted at %s; control frame blocked" % pid
        return None

    def _service_queues(self, tick: int) -> None:
        for port in self.scenario.ports:
            pid = port.port_id
            port_rate_override = self.rate_override.get(pid)
            port_default_rate = port.effective_rate()
            sink_cap = self.sink_override.get(pid, port.sink_rate)
            out_link = self.out_link.get(pid)

            for prio in port.priorities:
                water = self.water[pid][prio]
                if water <= 0:
                    continue
                sm = self.sm[(pid, prio)]
                cfg = port.config_for(prio)
                if port_rate_override is not None:
                    rate = port_rate_override
                elif cfg.rate is not None:
                    rate = cfg.rate
                else:
                    rate = port_default_rate

                if out_link is None:
                    # Terminal/sink port: drain the queue to the destination.
                    drained = min(water, max(0, rate))
                    if drained > 0:
                        self.water[pid][prio] = water - drained
                        self.sink_bytes[pid][prio] += drained
                        self.total_sink_bytes += drained
                        self.tick_sink[(pid, prio)] = self.tick_sink.get((pid, prio), 0) + drained
                    continue

                # Intermediate port with an outgoing link.  An optional local
                # sink exit (recoverable uplink/server) drains first.
                if sink_cap > 0:
                    drained = min(water, sink_cap)
                    if drained > 0:
                        water -= drained
                        self.water[pid][prio] = water
                        self.sink_bytes[pid][prio] += drained
                        self.total_sink_bytes += drained
                        self.tick_sink[(pid, prio)] = self.tick_sink.get((pid, prio), 0) + drained

                if not self.link_up[out_link.link_id]:
                    continue
                if not sm.transmitting_allowed:
                    continue
                sent = min(water, max(0, rate))
                if sent > 0:
                    self.water[pid][prio] = water - sent
                    self.total_tx_bytes += sent
                    self.tick_tx[(pid, prio)] = self.tick_tx.get((pid, prio), 0) + sent
                    self.chunk_seq += 1
                    self.data_inflight.append(
                        DataChunk(
                            chunk_id=self.chunk_seq,
                            arrive_tick=tick + out_link.delay,
                            link_id=out_link.link_id,
                            priority=prio,
                            num_bytes=sent,
                            sender=pid,
                            receiver=out_link.dst,
                        )
                    )

    def _end_tick(self, tick: int) -> None:
        for sm in self.sm.values():
            sm.end_tick()

        port_states: Dict[str, PortTickState] = {}
        for port in self.scenario.ports:
            pid = port.port_id
            state = PortTickState(tick=tick, port_id=pid)
            state.pauses_sent_tick = self.tick_pause_sent.get(pid, 0)
            state.pauses_received_tick = self.tick_pause_recv.get(pid, 0)
            for prio in port.priorities:
                sm = self.sm[(pid, prio)]
                cfg = port.config_for(prio)
                water = self.water[pid][prio]
                state.water[prio] = water
                state.tx_timer[prio] = sm.tx_timer
                state.asserted[prio] = sm.asserted
                state.gate_state[prio] = sm.gate_state.value
                state.headroom_used[prio] = max(0, water - cfg.xoff)
                state.dropped_cum[prio] = self.dropped[pid][prio]
                state.drop_bytes_tick[prio] = self.tick_drop.get((pid, prio), 0)
                state.tx_bytes_tick[prio] = self.tick_tx.get((pid, prio), 0)
                state.sink_bytes_tick[prio] = self.tick_sink.get((pid, prio), 0)
            port_states[pid] = state

        self.ticks.append(
            TickSnapshot(
                tick=tick,
                ports=port_states,
                pause_frames_in_flight=len(self.pause_queue),
                data_bytes_in_flight=sum(c.num_bytes for c in self.data_inflight),
            )
        )


def run_scenario(scenario: Any, analyze_report: bool = True) -> SimulationResult:
    """Convenience entry point.

    ``scenario`` may be a :class:`Scenario` or a JSON-compatible dict.  When
    ``analyze_report`` is true the result gets its ``report`` field filled by
    :func:`pfc_sim.analysis.analyze`.
    """
    if isinstance(scenario, Scenario):
        scn = scenario
    else:
        scn = scenario_from_dict(scenario)
    simulator = Simulator(scn)
    result = simulator.run()
    if analyze_report:
        from .analysis import analyze

        result.report = analyze(result)
    return result
