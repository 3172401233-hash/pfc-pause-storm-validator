"""Configuration data model and JSON scenario loading.

The simulation works in integer *ticks* (time slices) and integer byte
counters.  A tick represents a configurable slice of wall time (``tick_us``,
default 1 us).  Port rates may be given either directly as bytes per tick
(``rate``) or as line rate in bit/s (``rate_bps``), which is converted with
:func:`rate_from_bps`.

Topology convention
-------------------
A :class:`LinkConfig` is a directed *data* link ``src -> dst``.  Data frames
move from the ``src`` port queue to the ``dst`` port queue.  When the ``dst``
port's per-priority queue crosses its XOFF watermark, the dst emits a PFC
PAUSE frame travelling over the same link in the reverse direction
(``dst -> src``); the pause timer then gates the ``src`` port's transmission
of that priority.

Each port may have at most one incoming and one outgoing data link, so the
topology is a collection of directed paths (chains) and directed cycles
(rings).  This is sufficient to model single-port congestion chains and PFC
deadlock rings while keeping the time-slice semantics exact.
"""

import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


class ScenarioError(ValueError):
    """Raised when a scenario file or in-memory scenario is invalid."""


def rate_from_bps(rate_bps: int, tick_us: float) -> int:
    """Convert a line rate in bit/s to integer bytes per tick.

    Bytes per tick = ``rate_bps / 8 * (tick_us * 1e-6)``.  The result is
    floored to an integer so the engine stays fully deterministic.  Standard
    rates (10/25/100 Gbps) with a 1 us tick convert exactly
    (1250 / 3125 / 12500 bytes per tick).
    """
    if rate_bps < 0:
        raise ScenarioError("rate_bps must be non-negative")
    if tick_us <= 0:
        raise ScenarioError("tick_us must be positive")
    return int(rate_bps * tick_us / 8_000_000.0)


@dataclass
class PriorityConfig:
    """PFC thresholds and timing for one ``(port, priority)`` queue."""

    priority: int = 3
    rate: Optional[int] = None
    xoff: int = 100
    xon: int = 40
    headroom: int = 200
    pause_duration: int = 10
    refresh_interval: int = 4

    def validate(self) -> None:
        if not 0 <= self.priority <= 7:
            raise ScenarioError("PFC priority must be in 0..7, got %r" % self.priority)
        if self.xon < 0 or self.xoff < 0:
            raise ScenarioError("watermarks must be non-negative")
        if self.xon > self.xoff:
            raise ScenarioError(
                "xon (%d) must be <= xoff (%d) for hysteresis" % (self.xon, self.xoff)
            )
        if self.headroom < 0:
            raise ScenarioError("headroom must be non-negative")
        if self.pause_duration <= 0:
            raise ScenarioError("pause_duration must be a positive number of ticks")
        if self.refresh_interval <= 0:
            raise ScenarioError("refresh_interval must be positive")
        if self.refresh_interval > self.pause_duration:
            # Refresh must happen before the requested pause expires, otherwise
            # a congested port cannot keep the upstream paused.
            raise ScenarioError(
                "refresh_interval (%d) should be <= pause_duration (%d)"
                % (self.refresh_interval, self.pause_duration)
            )

    @property
    def overflow_limit(self) -> int:
        """Hard buffer limit: XOFF watermark plus headroom."""
        return self.xoff + self.headroom


@dataclass
class PortConfig:
    """A simulated switch/host port with per-priority queues."""

    port_id: str
    node: str = ""
    rate: Optional[int] = None
    rate_bps: Optional[int] = None
    tick_us: float = 1.0
    priorities: List[int] = field(default_factory=lambda: [3])
    xoff: int = 100
    xon: int = 40
    headroom: int = 200
    pause_duration: int = 10
    refresh_interval: int = 4
    initial_water: Dict[int, int] = field(default_factory=dict)
    priority_overrides: Dict[int, PriorityConfig] = field(default_factory=dict)
    # Optional local drain exit (e.g. an attached server/uplink) in bytes/tick.
    # Used by ring scenarios that need a recoverable congestion root.
    sink_rate: int = 0

    def effective_rate(self) -> int:
        """Service/transmit capacity in bytes per tick."""
        if self.rate is not None:
            return int(self.rate)
        if self.rate_bps is not None:
            return rate_from_bps(int(self.rate_bps), self.tick_us)
        raise ScenarioError("port %s needs either rate or rate_bps" % self.port_id)

    def config_for(self, priority: int) -> PriorityConfig:
        override = self.priority_overrides.get(priority)
        if override is not None:
            return override
        return PriorityConfig(
            priority=priority,
            xoff=self.xoff,
            xon=self.xon,
            headroom=self.headroom,
            pause_duration=self.pause_duration,
            refresh_interval=self.refresh_interval,
        )

    def validate(self) -> None:
        if not self.port_id:
            raise ScenarioError("port_id is required")
        if not self.priorities:
            raise ScenarioError("port %s defines no priorities" % self.port_id)
        if len(set(self.priorities)) != len(self.priorities):
            raise ScenarioError("port %s lists duplicate priorities" % self.port_id)
        self.effective_rate()
        if self.sink_rate < 0:
            raise ScenarioError("port %s sink_rate must be non-negative" % self.port_id)
        for prio in self.priorities:
            if not 0 <= prio <= 7:
                raise ScenarioError("port %s has invalid priority %r" % (self.port_id, prio))
            cfg = self.config_for(prio)
            cfg.validate()
            water = self.initial_water.get(prio, 0)
            if water < 0:
                raise ScenarioError("port %s priority %d has negative initial water" % (self.port_id, prio))


@dataclass
class LinkConfig:
    """A directed data link ``src -> dst`` with propagation delay in ticks."""

    link_id: str
    src: str
    dst: str
    delay: int = 1
    up: bool = True

    def validate(self, port_ids: Dict[str, PortConfig]) -> None:
        if not self.link_id:
            raise ScenarioError("link_id is required")
        if self.src not in port_ids:
            raise ScenarioError("link %s references unknown src port %r" % (self.link_id, self.src))
        if self.dst not in port_ids:
            raise ScenarioError("link %s references unknown dst port %r" % (self.link_id, self.dst))
        if self.src == self.dst:
            raise ScenarioError("link %s must connect two different ports" % self.link_id)
        if self.delay < 1:
            raise ScenarioError("link %s delay must be >= 1 tick" % self.link_id)


@dataclass
class Injection:
    """External offered load injected into a port queue (bytes/tick)."""

    port: str
    priority: int
    bytes_per_tick: int
    start: int = 0
    end: Optional[int] = None

    def active(self, tick: int) -> bool:
        if tick < self.start:
            return False
        if self.end is not None and tick >= self.end:
            return False
        return True

    def validate(self, ports: Dict[str, PortConfig]) -> None:
        if self.port not in ports:
            raise ScenarioError("injection references unknown port %r" % self.port)
        if self.priority not in ports[self.port].priorities:
            raise ScenarioError(
                "injection on %s uses priority %d not configured on that port"
                % (self.port, self.priority)
            )
        if self.bytes_per_tick < 0:
            raise ScenarioError("injection rate must be non-negative")
        if self.end is not None and self.end < self.start:
            raise ScenarioError("injection end must be >= start")


@dataclass
class SimEvent:
    """A timed scenario event.

    Supported ``type`` values:

    * ``congest``      -- throttle a port's service rate (target=port id);
                          optional ``rate`` (bytes/tick, default 0) and
                          ``sink_rate`` override for the local sink exit.
    * ``recover``      -- clear rate overrides on a port (congestion cleared).
    * ``link_down``    -- take a link down (data/pause frames cannot traverse).
    * ``link_up``      -- bring a link back up.
    * ``link_recover`` -- link recovery/reset: link up, cancel in-flight
                          pause frames on it and clear the src gate timer.
    * ``inject_pause`` -- feed an external PauseFrame into a link; requires
                          ``link``, ``priority`` and ``duration`` (0 = XON).
    """

    time: int
    type: str
    target: str = ""
    priority: Optional[int] = None
    rate: Optional[int] = None
    sink_rate: Optional[int] = None
    duration: Optional[int] = None
    link: Optional[str] = None
    note: str = ""

    VALID_TYPES = (
        "congest",
        "recover",
        "link_down",
        "link_up",
        "link_recover",
        "inject_pause",
    )

    def validate(self, ports: Dict[str, PortConfig], links: Dict[str, LinkConfig]) -> None:
        if self.time < 0:
            raise ScenarioError("event time must be non-negative")
        if self.type not in self.VALID_TYPES:
            raise ScenarioError("unknown event type %r" % self.type)
        if self.type in ("congest", "recover"):
            if self.target not in ports:
                raise ScenarioError("event %s references unknown port %r" % (self.type, self.target))
            if self.rate is not None and self.rate < 0:
                raise ScenarioError("event rate must be non-negative")
            if self.sink_rate is not None and self.sink_rate < 0:
                raise ScenarioError("event sink_rate must be non-negative")
        elif self.type in ("link_down", "link_up", "link_recover"):
            link_id = self.target or self.link
            if link_id not in links:
                raise ScenarioError("event %s references unknown link %r" % (self.type, link_id))
        elif self.type == "inject_pause":
            link_id = self.link or self.target
            if link_id not in links:
                raise ScenarioError("inject_pause references unknown link %r" % link_id)
            if self.priority is None or not 0 <= self.priority <= 7:
                raise ScenarioError("inject_pause requires a priority in 0..7")
            if self.duration is None or self.duration < 0:
                raise ScenarioError("inject_pause requires a non-negative duration")


@dataclass
class Scenario:
    """A complete PFC simulation scenario."""

    name: str
    steps: int = 60
    tick_us: float = 1.0
    control_blocking: bool = True
    description: str = ""
    ports: List[PortConfig] = field(default_factory=list)
    links: List[LinkConfig] = field(default_factory=list)
    injections: List[Injection] = field(default_factory=list)
    events: List[SimEvent] = field(default_factory=list)

    def port_map(self) -> Dict[str, PortConfig]:
        return {p.port_id: p for p in self.ports}

    def link_map(self) -> Dict[str, LinkConfig]:
        return {l.link_id: l for l in self.links}

    def validate(self) -> None:
        if self.steps <= 0:
            raise ScenarioError("steps must be positive")
        if self.tick_us <= 0:
            raise ScenarioError("tick_us must be positive")
        if not self.ports:
            raise ScenarioError("scenario defines no ports")
        ports = self.port_map()
        if len(ports) != len(self.ports):
            raise ScenarioError("duplicate port_id in scenario")
        links = self.link_map()
        if len(links) != len(self.links):
            raise ScenarioError("duplicate link_id in scenario")
        for port in self.ports:
            port.tick_us = self.tick_us
            port.validate()
        for link in self.links:
            link.validate(ports)
        # Each port may be the src of at most one link and dst of at most one.
        src_seen: Dict[str, str] = {}
        dst_seen: Dict[str, str] = {}
        for link in self.links:
            if link.src in src_seen:
                raise ScenarioError(
                    "port %s is src of both %s and %s; the simulator models "
                    "one outgoing link per port" % (link.src, src_seen[link.src], link.link_id)
                )
            if link.dst in dst_seen:
                raise ScenarioError(
                    "port %s is dst of both %s and %s; the simulator models "
                    "one incoming link per port" % (link.dst, dst_seen[link.dst], link.link_id)
                )
            src_seen[link.src] = link.link_id
            dst_seen[link.dst] = link.link_id
        for injection in self.injections:
            injection.validate(ports)
        for event in self.events:
            event.validate(ports, links)
        self.events.sort(key=lambda e: e.time)


def _parse_priority_config(raw: Dict[str, Any], priority: int) -> PriorityConfig:
    return PriorityConfig(
        priority=priority,
        rate=(int(raw["rate"]) if raw.get("rate") is not None else None),
        xoff=int(raw.get("xoff", 100)),
        xon=int(raw.get("xon", 40)),
        headroom=int(raw.get("headroom", 200)),
        pause_duration=int(raw.get("pause_duration", 10)),
        refresh_interval=int(raw.get("refresh_interval", 4)),
    )


def scenario_from_dict(data: Dict[str, Any]) -> Scenario:
    """Build a :class:`Scenario` from a plain JSON-compatible dictionary."""
    if not isinstance(data, dict):
        raise ScenarioError("scenario JSON must be an object")
    tick_us = float(data.get("tick_us", 1.0))
    ports: List[PortConfig] = []
    for raw in data.get("ports", []):
        priorities = list(raw.get("priorities", [3]))
        overrides: Dict[int, PriorityConfig] = {}
        for prio_raw in raw.get("priority_configs", []):
            cfg = _parse_priority_config(prio_raw, int(prio_raw.get("priority", 3)))
            overrides[cfg.priority] = cfg
            if cfg.priority not in priorities:
                priorities.append(cfg.priority)
        initial_water = {int(k): int(v) for k, v in raw.get("initial_water", {}).items()}
        port = PortConfig(
            port_id=str(raw["port_id"]),
            node=str(raw.get("node", "")),
            rate=raw.get("rate"),
            rate_bps=raw.get("rate_bps"),
            tick_us=tick_us,
            priorities=priorities,
            xoff=int(raw.get("xoff", 100)),
            xon=int(raw.get("xon", 40)),
            headroom=int(raw.get("headroom", 200)),
            pause_duration=int(raw.get("pause_duration", 10)),
            refresh_interval=int(raw.get("refresh_interval", 4)),
            initial_water=initial_water,
            priority_overrides=overrides,
            sink_rate=int(raw.get("sink_rate", 0)),
        )
        ports.append(port)

    links = [
        LinkConfig(
            link_id=str(raw["link_id"]),
            src=str(raw["src"]),
            dst=str(raw["dst"]),
            delay=int(raw.get("delay", 1)),
            up=bool(raw.get("up", True)),
        )
        for raw in data.get("links", [])
    ]
    injections = [
        Injection(
            port=str(raw["port"]),
            priority=int(raw.get("priority", 3)),
            bytes_per_tick=int(raw["bytes_per_tick"]),
            start=int(raw.get("start", 0)),
            end=raw.get("end"),
        )
        for raw in data.get("injections", [])
    ]
    events = [
        SimEvent(
            time=int(raw["time"]),
            type=str(raw["type"]),
            target=str(raw.get("target", "")),
            priority=(int(raw["priority"]) if raw.get("priority") is not None else None),
            rate=(int(raw["rate"]) if raw.get("rate") is not None else None),
            sink_rate=(int(raw["sink_rate"]) if raw.get("sink_rate") is not None else None),
            duration=(int(raw["duration"]) if raw.get("duration") is not None else None),
            link=(str(raw["link"]) if raw.get("link") is not None else None),
            note=str(raw.get("note", "")),
        )
        for raw in data.get("events", [])
    ]
    scenario = Scenario(
        name=str(data.get("name", "unnamed")),
        steps=int(data.get("steps", 60)),
        tick_us=tick_us,
        control_blocking=bool(data.get("control_blocking", True)),
        description=str(data.get("description", "")),
        ports=ports,
        links=links,
        injections=injections,
        events=events,
    )
    scenario.validate()
    return scenario


def load_scenario(path: str) -> Scenario:
    """Load and validate a scenario from a JSON file."""
    if not os.path.exists(path):
        raise ScenarioError("scenario file not found: %s" % path)
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    return scenario_from_dict(data)
