"""Agent implementations.

StubAgent stands in for the real LLM agent so the scheduler can be tested
without a model, container or tool dispatcher. Three behaviours cover the
three timing cases that matter:

    fast   - finishes early, leaves budget unused  (round gets shorter)
    greedy - works until the clock cuts it off     (hard cutoff)
    idle   - does nothing                          (world still runs)
"""
from __future__ import annotations

import random
import time
from typing import Protocol

from core import AgentState, TurnClock, TurnResult


class Agent(Protocol):
    """Swap point: a real LLM agent implements exactly this."""
    name: str

    def take_turn(self, clock: TurnClock, round_n: int, log) -> TurnResult: ...


class StubAgent:
    def __init__(self, state: AgentState, rng: random.Random, stub_cfg: dict):
        self.name = state.name
        self.behavior = state.behavior
        self._rng = rng
        self._min = float(stub_cfg["action_min_s"])
        self._max = float(stub_cfg["action_max_s"])
        self._fast_n = int(stub_cfg["fast_max_actions"])

    def take_turn(self, clock: TurnClock, round_n: int, log) -> TurnResult:
        if self.behavior == "idle":
            return TurnResult(self.name, clock.budget_s, clock.elapsed(), "done", 0)

        limit = self._fast_n if self.behavior == "fast" else 10**9
        actions = 0

        while actions < limit:
            left = clock.remaining()
            if left <= 0.0:
                return TurnResult(self.name, clock.budget_s, clock.elapsed(),
                                  "timeout", actions)

            want = self._rng.uniform(self._min, self._max)
            if want > left:
                # Blocking call would overrun the budget: cut mid-flight.
                time.sleep(left)
                actions += 1
                log.action(self.name, actions, left, cut=True)
                return TurnResult(self.name, clock.budget_s, clock.elapsed(),
                                  "timeout", actions)

            time.sleep(want)
            actions += 1
            log.action(self.name, actions, want)

        return TurnResult(self.name, clock.budget_s, clock.elapsed(), "done", actions)

class LLMAgent:
    """One streaming generation per turn. Tools come in the next iteration."""

    def __init__(self, state, client, llm_cfg: dict, system_prompt: str, task: str):
        self.name = state.name
        self.behavior = "llm"
        self._client = client
        self._cfg = llm_cfg
        self._system = system_prompt
        self._task = task

    def take_turn(self, clock: TurnClock, round_n: int, log) -> TurnResult:
        messages = [
            {"role": "system", "content": self._system},
            {"role": "user", "content":
                f"Your name: {self.name}. Round {round_n}.\nTask: {self._task}"},
        ]
        text, st = self._client.chat(
            messages, clock,
            max_tokens=int(self._cfg.get("max_tokens", 400)),
            sampling={k: self._cfg[k] for k in ("temperature", "top_p", "top_k")
                      if k in self._cfg},
            on_piece=lambda p: log.piece(self.name, p),
        )
        log.generation(self.name, st)
        return TurnResult(
            self.name, clock.budget_s, clock.elapsed(),
            "timeout" if st["aborted"] else "done",
            actions=0, note=f"{st['tokens']} tok")