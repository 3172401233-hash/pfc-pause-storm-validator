"""PFC pause-storm simulator for RoCE-style priority flow control.

This package is a *discrete-time simulation* of IEEE 802.1Qbb-style PFC
behaviour: per-priority queues, PFC PAUSE/XON frames, pause refresh,
hop-by-hop pause propagation, headroom overflow/drops, deadlock rings and
link/congestion recovery.

Every frame, queue and rate in this package is simulated abstractly; no real
network device or wire protocol is involved.

Public API::

    from pfc_sim import Scenario, load_scenario, Simulator, run_scenario, analyze
"""

from .model import (
    Injection,
    LinkConfig,
    PortConfig,
    PriorityConfig,
    Scenario,
    SimEvent,
    ScenarioError,
    load_scenario,
    rate_from_bps,
)
from .state_machine import PFCStateMachine, PFCAction, GateState, CongestionState
from .engine import Simulator, SimulationResult, TickSnapshot, PortTickState, PauseFrame, DataChunk, run_scenario
from .analysis import analyze, build_report, format_report

__all__ = [
    "Injection",
    "LinkConfig",
    "PortConfig",
    "PriorityConfig",
    "Scenario",
    "SimEvent",
    "ScenarioError",
    "load_scenario",
    "rate_from_bps",
    "PFCStateMachine",
    "PFCAction",
    "GateState",
    "CongestionState",
    "Simulator",
    "SimulationResult",
    "TickSnapshot",
    "PortTickState",
    "PauseFrame",
    "DataChunk",
    "run_scenario",
    "analyze",
    "build_report",
    "format_report",
]

__version__ = "1.0.0"
