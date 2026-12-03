"""Agent implementations: the LLM tool loop.

The scheduler is tested with a fake agent implementing the Agent protocol, so no
stub lives in production code: only LLMAgent remains.
"""
from __future__ import annotations

import json
import time
from typing import Protocol

from core import AgentState, TurnClock, TurnResult


class Agent(Protocol):
    """Swap point for the scheduler: a real agent implements exactly this."""
    name: str

    def take_turn(self, clock: TurnClock, round_n: int, log) -> TurnResult: ...


class LLMAgent:
    """Tool loop: generate -> execute tool calls -> append results -> repeat."""

    RETRIES = 2          # design promised one retry, then forfeit the turn

    def __init__(self, state: AgentState, client, cfg, system_prompt, task,
                 container, state_dir="world_state"):
        self.name = state.name
        self._client = client
        self._cfg = cfg
        self._system = system_prompt
        self._task = task
        self._container = container
        self._state_dir = state_dir

    def _chat(self, messages, clock, log, tools):
        last: Exception | None = None
        for attempt in range(self.RETRIES):
            try:
                llm_cfg = self._cfg["llm"]
                return self._client.chat(
                    messages, clock,
                    max_tokens=int(llm_cfg.get("max_tokens", 400)),
                    sampling={k: llm_cfg[k] for k in ("temperature", "top_p", "top_k")
                              if k in llm_cfg},
                    on_piece=lambda p: log.piece(self.name, p),
                    tools=tools)
            except Exception as exc:            # noqa: BLE001 - retried below
                last = exc
                if attempt + 1 >= self.RETRIES or clock.remaining() <= 0.05:
                    raise
                log.warn(f"{self.name}: LLM call failed ({type(exc).__name__}: "
                         f"{exc}); retrying once")
                time.sleep(min(2.0, clock.remaining()))
        raise last if last else RuntimeError("LLM call failed")

    def take_turn(self, clock: TurnClock, round_n: int, log) -> TurnResult:
        import memory
        from tools import TOOLS_SCHEMA, execute_tool

        snapshot = memory.render(memory.load(self._state_dir, self.name))
        broadcast = getattr(self, "broadcast", "")
        user = f"Your name: {self.name}. Round {round_n}."
        if broadcast:
            user += f"\nMessage from the user: {broadcast}"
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
            text, st = self._chat(messages, clock, log, TOOLS_SCHEMA)
            tokens += st["tokens"]

            if st["aborted"]:
                log.generation(self.name, st)
                return TurnResult(self.name, clock.budget_s, clock.elapsed(),
                                  "timeout", actions, note=f"{tokens} tok")

            if st["tool_calls"]:
                messages.append({"role": "assistant", "content": text or "",
                                 "tool_calls": st["tool_calls"]})
                for call in st["tool_calls"]:
                    name = call["function"]["name"]
                    args = self._parse_args(call["function"].get("arguments"))
                    try:
                        result = execute_tool(name, args, clock, self._container,
                                              round_n, agent=self.name,
                                              state_dir=self._state_dir)
                    except Exception as exc:    # noqa: BLE001 - a tool must not kill the turn
                        result = {"error": f"{type(exc).__name__}: {exc}"}
                    actions += 1
                    log.tool(self.name, name, args, result)
                    messages.append({"role": "tool", "tool_call_id": call["id"],
                                     "content": json.dumps(result, ensure_ascii=False)})
                continue                          # next generation, append-only

            log.generation(self.name, st)
            return TurnResult(self.name, clock.budget_s, clock.elapsed(),
                              "done", actions, note=f"{tokens} tok")

    @staticmethod
    def _parse_args(raw) -> dict:
        try:
            args = json.loads(raw or "{}")
        except json.JSONDecodeError:
            return {}
        return args if isinstance(args, dict) else {}
