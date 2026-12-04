"""Per ``(port, priority)`` PFC state machine.

The machine keeps two independent axes:

1. **Local congestion FSM** (``NORMAL`` <-> ``ASSERTING``).  It watches the
   local queue water level with XOFF/XON hysteresis and decides when the port
   must emit a PFC PAUSE (first crossing), a periodic refresh PAUSE, or a
   zero-duration XON frame.

2. **Receive gate timer** (``RUNNING`` <-> ``PAUSED``).  A PAUSE frame
   received from the downstream peer arms ``tx_timer``; while it is positive
   the port must not transmit that priority on its outgoing link.  A
   zero-duration frame (XON) clears the timer immediately; refresh frames
   extend/refresh it (``max`` semantics).

Time is counted in integer ticks.  A PAUSE with duration ``D`` received at
the start of tick ``t`` blocks transmission on ticks ``t .. t + D - 1``
because the timer is decremented once at the end of each tick.

This is a simulation model of 802.1Qbb-style PFC, not a real MAC
implementation.
"""

from enum import Enum
from typing import Optional

from .model import PriorityConfig


class GateState(str, Enum):
    """Transmission gate state for the port's outgoing link."""

    RUNNING = "RUNNING"
    PAUSED = "PAUSED"


class CongestionState(str, Enum):
    """Local queue congestion assertion state."""

    NORMAL = "NORMAL"
    ASSERTING = "ASSERTING"


class ActionKind(str, Enum):
    NONE = "none"
    SEND_PAUSE = "send_pause"
    SEND_XON = "send_xon"


class FrameKind(str, Enum):
    ASSERT = "assert"
    REFRESH = "refresh"
    XON = "xon"
    INJECTED = "injected"


class PFCAction:
    """Decision returned by :meth:`PFCStateMachine.evaluate_queue`."""

    __slots__ = ("kind", "duration", "frame_kind")

    def __init__(self, kind: ActionKind, duration: int = 0, frame_kind: FrameKind = FrameKind.ASSERT):
        self.kind = kind
        self.duration = duration
        self.frame_kind = frame_kind

    def __repr__(self):
        return "PFCAction(%s, duration=%d, frame=%s)" % (
            self.kind.value,
            self.duration,
            self.frame_kind.value,
        )


NO_ACTION = PFCAction(ActionKind.NONE)


class PFCStateMachine:
    """Deterministic PFC controller for one port/priority queue."""

    def __init__(self, port_id: str, priority: int, config: PriorityConfig):
        self.port_id = port_id
        self.priority = priority
        self.config = config

        # Local congestion assertion axis.
        self.congestion_state = CongestionState.NORMAL
        self.asserted = False
        self.last_send_tick: Optional[int] = None
        self.assert_count = 0
        self.refresh_count = 0
        self.xon_count = 0

        # Remote pause gate axis.
        self.gate_state = GateState.RUNNING
        self.tx_timer = 0
        self.received_pause_count = 0
        self.received_xon_count = 0
        self.last_received_duration = 0
        self.last_receive_tick: Optional[int] = None

    @property
    def transmitting_allowed(self) -> bool:
        """True when the local transmitter may send this priority."""
        return self.tx_timer == 0

    @property
    def paused(self) -> bool:
        return self.tx_timer > 0

    def receive_pause(self, duration: int, tick: int) -> int:
        """Process an incoming PFC frame and return the new gate timer."""
        self.last_receive_tick = tick
        self.last_received_duration = duration
        if duration <= 0:
            # XON / explicit resume.
            self.tx_timer = 0
            self.gate_state = GateState.RUNNING
            self.received_xon_count += 1
        else:
            # Refresh uses max() so a longer/newer pause extends an existing
            # one; a shorter frame never cuts an active pause short.
            self.tx_timer = max(self.tx_timer, duration)
            self.gate_state = GateState.PAUSED
            self.received_pause_count += 1
        return self.tx_timer

    def force_clear_gate(self) -> None:
        """Clear the transmit gate (used by link recovery/reset events)."""
        self.tx_timer = 0
        self.gate_state = GateState.RUNNING

    def end_tick(self) -> None:
        """Decrement the pause timer once after the tick's transmissions."""
        if self.tx_timer > 0:
            self.tx_timer -= 1
        if self.tx_timer == 0:
            self.gate_state = GateState.RUNNING
        else:
            self.gate_state = GateState.PAUSED

    def evaluate_queue(self, water: int, tick: int) -> PFCAction:
        """Evaluate queue watermark and return the frame to emit, if any.

        Call once per tick *after* arrivals/drops and *before* transmission.
        """
        cfg = self.config
        if not self.asserted:
            if water >= cfg.xoff:
                # First crossing of XOFF: assert PFC immediately.
                self.asserted = True
                self.congestion_state = CongestionState.ASSERTING
                self.last_send_tick = tick
                self.assert_count += 1
                return PFCAction(ActionKind.SEND_PAUSE, cfg.pause_duration, FrameKind.ASSERT)
            return NO_ACTION

        # Already asserting: use XON hysteresis to avoid threshold flapping.
        if water <= cfg.xon:
            self.asserted = False
            self.congestion_state = CongestionState.NORMAL
            self.last_send_tick = None
            self.xon_count += 1
            return PFCAction(ActionKind.SEND_XON, 0, FrameKind.XON)

        if self.last_send_tick is None or tick - self.last_send_tick >= cfg.refresh_interval:
            self.last_send_tick = tick
            self.refresh_count += 1
            return PFCAction(ActionKind.SEND_PAUSE, cfg.pause_duration, FrameKind.REFRESH)
        return NO_ACTION

    def snapshot(self) -> dict:
        return {
            "port_id": self.port_id,
            "priority": self.priority,
            "congestion_state": self.congestion_state.value,
            "gate_state": self.gate_state.value,
            "asserted": self.asserted,
            "tx_timer": self.tx_timer,
            "assert_count": self.assert_count,
            "refresh_count": self.refresh_count,
            "xon_count": self.xon_count,
            "received_pause_count": self.received_pause_count,
            "received_xon_count": self.received_xon_count,
        }
