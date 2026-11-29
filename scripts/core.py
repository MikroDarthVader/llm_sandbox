"""Core primitives: turn clock, turn result, minimal state.

No I/O beyond time. Everything else builds on this module.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Literal

EndReason = Literal["done", "timeout", "error"]


class TurnClock:
    """Hard wall-clock budget for a single agent turn.

    Monotonic time: system clock adjustments cannot extend or shorten a turn.
    Every blocking call should receive `clock.clamp(own_timeout)` so the
    budget is enforced *inside* long operations, not only between them.
    """

    __slots__ = ("budget_s", "_t0", "_deadline")

    def __init__(self, budget_s: float):
        self.budget_s = float(budget_s)
        self._t0 = time.monotonic()
        self._deadline = self._t0 + self.budget_s

    def remaining(self) -> float:
        return max(0.0, self._deadline - time.monotonic())

    def elapsed(self) -> float:
        return time.monotonic() - self._t0

    def expired(self) -> bool:
        return time.monotonic() >= self._deadline

    def clamp(self, wanted_s: float) -> float:
        """Largest safe timeout for a blocking call."""
        return max(0.0, min(wanted_s, self.remaining()))


@dataclass
class TurnResult:
    agent: str
    budget_s: float
    elapsed_s: float
    ended_by: EndReason
    actions: int = 0
    note: str = ""

    @property
    def unused_s(self) -> float:
        return max(0.0, self.budget_s - self.elapsed_s)


@dataclass
class AgentState:
    name: str
    born_round: int = 0
    status: str = "active"          # active | terminating
    behavior: str = "fast"          # stub-only, removed when LLM lands


@dataclass
class WorldState:
    round: int = 0
    agents: list[AgentState] = field(default_factory=list)

    def alive(self) -> list[AgentState]:
        return [a for a in self.agents if a.status in ("active", "terminating")]