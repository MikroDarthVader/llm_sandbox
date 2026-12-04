"""Assemble the per-turn prompt from the registered context sections.

Each host subsystem exposes ``render_section(state_dir, agent, round_n, cfg)``
and returns a block for the system message (or an empty string to stay silent).
This module owns the section order; agents only call the two builders below, so
adding a subsystem to the prompt means adding one module to ``CONTEXT_MODULES``.
"""
from __future__ import annotations

import gov
import memory
import social

# Order is information priority: the static constitution first, then "what
# happened since your last turn", then durable state, then notifications.
CONTEXT_MODULES = (gov, memory, social)


def build_system_prompt(base: str, state_dir, agent: str, round_n: int,
                        cfg: dict | None = None) -> str:
    """Base prompt plus every non-empty section of the registered subsystems."""
    sections = [base]
    for module in CONTEXT_MODULES:
        block = module.render_section(state_dir, agent, round_n, cfg)
        if block:
            sections.append(block)
    return "\n\n".join(sections)


def build_user_message(agent: str, round_n: int, budget_s: float, task: str,
                       broadcast: str = "") -> str:
    """The volatile part of the prompt: identity, round, budget, task."""
    message = (f"Your name: {agent}. Round {round_n}. "
               f"Your budget: {budget_s:.1f}s.")
    if broadcast:
        message += f"\nMessage from the user: {broadcast}"
    return message + f"\nTask: {task}"
