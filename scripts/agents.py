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
    """Tool loop: generate -> execute tool calls -> append results -> repeat."""

    def __init__(self, state, client, cfg, system_prompt, task, container, state_dir="state"):
        self.name = state.name
        self.behavior = "llm"
        self._client = client
        self._cfg = cfg
        self._system = system_prompt
        self._task = task
        self._container = container
        self._state_dir = state_dir

    def take_turn(self, clock: TurnClock, round_n: int, log) -> TurnResult:
        import json
        from tools import TOOLS_SCHEMA, execute_tool

        llm_cfg = self._cfg["llm"]
        import memory
        snapshot = memory.render(memory.load(self._state_dir, self.name))
        bc = getattr(self, "broadcast", "")
        user = f"Your name: {self.name}. Round {round_n}."
        if bc:
            user += f"\nMessage from the user: {bc}"
        user += f"\nTask: {self._task}"
        messages = [
            {"role": "system", "content": self._system + "\n\n" + snapshot},
            {"role": "user", "content": user},
        ]
        actions = 0
        tokens = 0

        while True:
            if clock.remaining() <= 0.05:
                return TurnResult(self.name, clock.budget_s, clock.elapsed(),
                                  "timeout", actions, note=f"{tokens} tok")
            text, st = self._client.chat(
                messages, clock,
                max_tokens=int(llm_cfg.get("max_tokens", 400)),
                sampling={k: llm_cfg[k] for k in ("temperature", "top_p", "top_k")
                          if k in llm_cfg},
                on_piece=lambda p: log.piece(self.name, p),
                tools=TOOLS_SCHEMA)
            tokens += st["tokens"]

            if st["aborted"]:
                log.generation(self.name, st)
                return TurnResult(self.name, clock.budget_s, clock.elapsed(),
                                  "timeout", actions, note=f"{tokens} tok")

            if st["tool_calls"]:
                messages.append({"role": "assistant", "content": text or "",
                                 "tool_calls": st["tool_calls"]})
                for tc in st["tool_calls"]:
                    try:
                        args = json.loads(tc["function"]["arguments"] or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    res = execute_tool(tc["function"]["name"], args, clock,
                                       self._container, round_n,
                                       agent=self.name, state_dir=self._state_dir)
                    actions += 1
                    log.tool(self.name, tc["function"]["name"], args, res)
                    messages.append({"role": "tool", "tool_call_id": tc["id"],
                                     "content": json.dumps(res, ensure_ascii=False)})
                continue                          # next generation, append-only

            log.generation(self.name, st)
            return TurnResult(self.name, clock.budget_s, clock.elapsed(),
                              "done", actions, note=f"{tokens} tok")