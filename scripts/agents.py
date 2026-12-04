"""Agent implementations.

Every agent is a real LLM agent: generate -> execute tool calls -> append the
results -> repeat, until the model stops or the turn clock cuts it off.
Scheduler tests use a tiny fake agent with the same protocol instead of shipping
a stub implementation.
"""
from __future__ import annotations

import json
from typing import Protocol

import context
from core import TurnClock, TurnResult
from tools import TOOLS_SCHEMA, execute_tool


class Agent(Protocol):
    """Swap point: a real LLM agent implements exactly this."""
    name: str

    def take_turn(self, clock: TurnClock, round_n: int, log) -> TurnResult: ...


class LLMAgent:
    """One agent's tool loop; it only does I/O through the LLM client and tools."""

    def __init__(self, state, client, cfg, system_prompt, task, container,
                 state_dir="state", agent_names=None, agent_states=None):
        self.name = state.name
        self.kind = "llm"
        self._client = client
        self._cfg = cfg
        self._system = system_prompt
        self._task = task
        self._container = container
        self._state_dir = state_dir
        self._agent_names = list(agent_names) if agent_names is not None else None
        self._agent_states = agent_states

    def _messages(self, clock: TurnClock, round_n: int) -> list[dict]:
        """System prompt (static base + context sections) and the turn message."""
        system = context.build_system_prompt(self._system, self._state_dir,
                                             self.name, round_n, self._cfg)
        user = context.build_user_message(
            self.name, round_n, clock.budget_s, self._task,
            getattr(self, "broadcast", ""))
        return [{"role": "system", "content": system},
                {"role": "user", "content": user}]

    def _sampling(self) -> dict:
        llm_cfg = self._cfg["llm"]
        return {key: llm_cfg[key]
                for key in ("temperature", "top_p", "top_k") if key in llm_cfg}

    def take_turn(self, clock: TurnClock, round_n: int, log) -> TurnResult:
        messages = self._messages(clock, round_n)
        actions = 0
        tokens = 0
        while True:
            if clock.remaining() <= 0.05:
                return TurnResult(self.name, clock.budget_s, clock.elapsed(),
                                  "timeout", actions, note=f"{tokens} tok")
            text, stats = self._client.chat(
                messages, clock,
                max_tokens=int(self._cfg["llm"].get("max_tokens", 400)),
                sampling=self._sampling(),
                on_piece=lambda piece: log.piece(self.name, piece),
                tools=TOOLS_SCHEMA)
            tokens += stats["tokens"]

            if stats["aborted"]:
                log.generation(self.name, stats)
                return TurnResult(self.name, clock.budget_s, clock.elapsed(),
                                  "timeout", actions, note=f"{tokens} tok")

            if stats["tool_calls"]:
                messages.append({"role": "assistant", "content": text or "",
                                 "tool_calls": stats["tool_calls"]})
                for call in stats["tool_calls"]:
                    try:
                        arguments = json.loads(
                            call["function"]["arguments"] or "{}")
                    except json.JSONDecodeError:
                        arguments = {}
                    result = execute_tool(
                        call["function"]["name"], arguments, clock,
                        self._container, round_n, agent=self.name,
                        state_dir=self._state_dir,
                        known_agents=self._agent_names,
                        agent_states=self._agent_states, cfg=self._cfg)
                    actions += 1
                    log.tool(self.name, call["function"]["name"], arguments,
                             result)
                    messages.append({"role": "tool", "tool_call_id": call["id"],
                                     "content": json.dumps(result,
                                                           ensure_ascii=False)})
                if stats.get("reasoning_text"):
                    log.reasoning(self.name, stats["reasoning_text"])
                continue                    # next generation, append-only

            log.generation(self.name, stats)
            return TurnResult(self.name, clock.budget_s, clock.elapsed(),
                              "done", actions, note=f"{tokens} tok")
