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


def build_prompt(base: str, state_dir, agent: str, round_n: int,
                 cfg: dict | None = None) -> tuple[str, list[tuple[str, str]]]:
    """System message plus its labelled sections, in prompt order.

    Returns ``(system_text, sections)`` where each section is
    ``(module_name, block)``. The runner logs the shared base once and the
    sections per turn, so a reader can see exactly what each agent was given
    without repeating the static constitution in every turn.
    """
    sections: list[tuple[str, str]] = []
    for module in CONTEXT_MODULES:
        block = module.render_section(state_dir, agent, round_n, cfg)
        if block:
            sections.append((module.__name__.rsplit(".", 1)[-1], block))
    system = "\n\n".join([base] + [text for _, text in sections])
    return system, sections


def build_system_prompt(base: str, state_dir, agent: str, round_n: int,
                        cfg: dict | None = None) -> str:
    """Base prompt plus every non-empty section of the registered subsystems."""
    return build_prompt(base, state_dir, agent, round_n, cfg)[0]


def build_user_message(agent: str, round_n: int, budget_s: float, task: str,
                       broadcast: str = "") -> str:
    """The volatile part of the prompt: identity, round, budget, task.

    The message ends with the task; there is no extra initiator line. The
    EOS-only tool loop is handled by the single nudge after an empty final
    (agents.py); the model-specific chat-template patch was rejected (U-013).
    """
    message = (f"Your name: {agent}. Round {round_n}. "
               f"Your budget: {budget_s:.1f}s.")
    if broadcast:
        message += f"\nMessage from the user: {broadcast}"
    return message + f"\nTask: {task}"
