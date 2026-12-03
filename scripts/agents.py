"""Agent implementations.

Every agent is a real LLM agent. Tests exercise the scheduler through the
tiny fake agent in tests/test_runtime.py, so no stub implementation ships
with the project.
"""
from __future__ import annotations

from typing import Protocol

from core import TurnClock, TurnResult


class Agent(Protocol):
    """Swap point: a real LLM agent implements exactly this."""
    name: str

    def take_turn(self, clock: TurnClock, round_n: int, log) -> TurnResult: ...


class LLMAgent:
    """Tool loop: generate -> execute tool calls -> append results -> repeat."""

    def __init__(self, state, client, cfg, system_prompt, task, container,
                 state_dir="state", agent_names=None, agent_states=None):
        self.name = state.name
        self.behavior = "llm"
        self._client = client
        self._cfg = cfg
        self._system = system_prompt
        self._task = task
        self._container = container
        self._state_dir = state_dir
        self._agent_names = list(agent_names) if agent_names is not None else None
        self._agent_states = agent_states

    def take_turn(self, clock: TurnClock, round_n: int, log) -> TurnResult:
        import json
        from tools import TOOLS_SCHEMA, execute_tool

        llm_cfg = self._cfg["llm"]
        import gov
        import memory
        import social
        snapshot = memory.render(memory.load(self._state_dir, self.name))
        notifications = social.render_notifications(self._state_dir, self.name)
        events = gov.render_events(self._state_dir, self.name, round_n)
        open_proposals = gov.render_open_proposals(self._state_dir)
        bc = getattr(self, "broadcast", "")
        user = f"Your name: {self.name}. Round {round_n}. " \
               f"Your budget: {clock.budget_s:.1f}s."
        if bc:
            user += f"\nMessage from the user: {bc}"
        user += f"\nTask: {self._task}"
        sections = [self._system]
        if events:
            sections.append(events)
        if open_proposals:
            sections.append(open_proposals)
        sections.append(snapshot)
        if notifications:
            sections.append(notifications)
        messages = [
            {"role": "system", "content": "\n\n".join(sections)},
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
                                       agent=self.name, state_dir=self._state_dir,
                                       known_agents=self._agent_names,
                                       agent_states=self._agent_states,
                                       cfg=self._cfg)
                    actions += 1
                    log.tool(self.name, tc["function"]["name"], args, res)
                    messages.append({"role": "tool", "tool_call_id": tc["id"],
                                     "content": json.dumps(res, ensure_ascii=False)})
                if st.get("reasoning_text"):
                    log.reasoning(self.name, st["reasoning_text"])
                continue                          # next generation, append-only

            log.generation(self.name, st)
            return TurnResult(self.name, clock.budget_s, clock.elapsed(),
                              "done", actions, note=f"{tokens} tok")
