"""Agent implementations: the LLM tool loop.

The scheduler is tested with a fake agent implementing the Agent protocol, so no
stub lives in production code: only LLMAgent remains. The prompt is assembled by
`context`, the tools are executed by the `tools` registry; this module only
drives the generate -> tool -> append cycle and enforces the turn clock.
"""
from __future__ import annotations

import json
import time
from typing import Protocol

import context
from core import AgentState, TurnClock, TurnResult
from tools import TOOLS_SCHEMA, execute_tool
from worlds import STATE_DIR


class Agent(Protocol):
    """Swap point for the scheduler: a real agent implements exactly this."""
    name: str

    def take_turn(self, clock: TurnClock, round_n: int, log) -> TurnResult: ...


# A weak model sometimes ends a continuation with EOS only: zero content tokens.
# The turn is not over, so nudge it once with an explicit user instruction; the
# live probe (2026-12-07) recovered all such replies into text answers.
EMPTY_FINAL_NUDGE = ("You ended your turn without an answer. Give a short "
                     "final text now.")


class LLMAgent:
    """Tool loop: generate -> execute tool calls -> append results -> repeat."""

    RETRIES = 2          # design promised one retry, then forfeit the turn

    def __init__(self, state: AgentState, client, cfg, system_prompt, task,
                 container, state_dir=STATE_DIR, agent_names=None,
                 agent_states=None):
        self.name = state.name
        self._client = client
        self._cfg = cfg
        self._system = system_prompt
        self._task = task
        self._container = container
        self._state_dir = state_dir
        self._agent_names = list(agent_names) if agent_names is not None else None
        self._agent_states = agent_states

    def _chat(self, messages, clock, log, tools):
        last: Exception | None = None
        for attempt in range(self.RETRIES):
            try:
                llm_cfg = self._cfg["llm"]
                return self._client.chat(
                    messages, clock,
                    max_tokens=int(llm_cfg.get("max_tokens", 400)),
                    sampling={key: llm_cfg[key]
                              for key in ("temperature", "top_p", "top_k")
                              if key in llm_cfg},
                    on_piece=lambda piece: log.piece(self.name, piece),
                    tools=tools)
            except Exception as exc:            # noqa: BLE001 - retried below
                last = exc
                if attempt + 1 >= self.RETRIES or clock.remaining() <= 0.05:
                    raise
                log.warn(f"{self.name}: LLM call failed ({type(exc).__name__}: "
                         f"{exc}); retrying once")
                time.sleep(min(2.0, clock.remaining()))
        raise last if last else RuntimeError("LLM call failed")

    def _messages(self, clock: TurnClock,
                  round_n: int) -> tuple[list[dict], list[tuple[str, str]]]:
        """System prompt (static base + context sections) and the turn message."""
        system, sections = context.build_prompt(self._system, self._state_dir,
                                                self.name, round_n, self._cfg)
        user = context.build_user_message(
            self.name, round_n, clock.budget_s, self._task,
            getattr(self, "broadcast", ""))
        return ([{"role": "system", "content": system},
                 {"role": "user", "content": user}], sections)

    def take_turn(self, clock: TurnClock, round_n: int, log) -> TurnResult:
        messages, sections = self._messages(clock, round_n)
        log.prompt(self.name, round_n, clock.budget_s, sections,
                   messages[1]["content"])
        actions = 0
        tokens = 0
        nudged = False

        while True:
            if clock.remaining() <= 0.05:
                return TurnResult(self.name, clock.budget_s, clock.elapsed(),
                                  "timeout", actions, note=f"{tokens} tok")
            text, stats = self._chat(messages, clock, log, TOOLS_SCHEMA)
            tokens += stats["tokens"]
            log.generation(self.name, stats)      # every request, tool or final

            if stats["aborted"]:
                return TurnResult(self.name, clock.budget_s, clock.elapsed(),
                                  "timeout", actions, note=f"{tokens} tok")

            if stats["tool_calls"]:
                messages.append({"role": "assistant", "content": text or "",
                                 "tool_calls": stats["tool_calls"]})
                for call in stats["tool_calls"]:
                    name = call["function"]["name"]
                    arguments = self._parse_args(call["function"].get("arguments"))
                    try:
                        result = execute_tool(
                            name, arguments, clock, self._container, round_n,
                            agent=self.name, state_dir=self._state_dir,
                            known_agents=self._agent_names,
                            agent_states=self._agent_states, cfg=self._cfg)
                    except Exception as exc:  # noqa: BLE001 - a tool must not kill the turn
                        result = {"error": f"{type(exc).__name__}: {exc}"}
                    actions += 1
                    log.tool(self.name, name, arguments, result)
                    messages.append({"role": "tool", "tool_call_id": call["id"],
                                     "content": json.dumps(result,
                                                           ensure_ascii=False)})
                continue                    # next generation, append-only

            if not text.strip() and not nudged:
                nudged = True
                log.warn(f"{self.name}: empty final response; asking for a text "
                         "answer")
                messages.append({"role": "user", "content": EMPTY_FINAL_NUDGE})
                continue

            return TurnResult(self.name, clock.budget_s, clock.elapsed(),
                              "done", actions, note=f"{tokens} tok")

    @staticmethod
    def _parse_args(raw) -> dict:
        try:
            arguments = json.loads(raw or "{}")
        except json.JSONDecodeError:
            return {}
        return arguments if isinstance(arguments, dict) else {}
