"""Read-only world queries: roster, round summary and the turn clock.

These are the only tools that never change state; they exist so an agent can
learn what the interface needs (who else is here, what round it is, how much of
its own turn budget is left) without guessing names.
"""
from __future__ import annotations

import gov
import social
import stateio

TOOL_NAMES = ("list_agents", "read_state", "get_budget")

TOOLS_SCHEMA = [
    {"type": "function", "function": {
        "name": "list_agents",
        "description": "List the agents in the world: names, birth round and "
                       "status. Use these names in chats and votes.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "read_state",
        "description": "This round at a glance: round number, your budget, pool "
                       "total, active/terminating counts, open proposals, unread "
                       "chats.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "get_budget",
        "description": "Remaining and elapsed seconds of your current turn.",
        "parameters": {"type": "object", "properties": {}}}},
]


def list_agents(agent_states=None, known_agents=None) -> dict:
    """The roster, so an agent can address the others by their real names."""
    if agent_states:
        roster = [{"name": state.name,
                   "born_round": int(getattr(state, "born_round", 0)),
                   "status": getattr(state, "status", "active")}
                  for state in agent_states]
    else:
        roster = [{"name": name, "born_round": 0, "status": "active"}
                  for name in (known_agents or [])]
    return {"agents": roster}


def get_budget(clock) -> dict:
    if clock is None:
        return stateio.error("no turn clock")
    return {"remaining_s": round(clock.remaining(), 2),
            "elapsed_s": round(clock.elapsed(), 2)}


def read_state(state_dir, agent, round_n, clock=None,
               total_pool_s=gov.DEFAULT_TOTAL_POOL_S, agent_states=None,
               known_agents=None) -> dict:
    statuses = {state.name: state.status for state in (agent_states or [])}
    if not statuses:
        statuses = {name: "active" for name in (known_agents or [])}
    open_proposals = sum(1 for proposal in gov.list_proposals(state_dir)["proposals"])
    return {"round": int(round_n),
            "your_budget_s": round(clock.budget_s, 2) if clock else None,
            "pool_total": total_pool_s,
            "active": sum(1 for value in statuses.values() if value == "active"),
            "terminating": sum(1 for value in statuses.values()
                               if value == "terminating"),
            "open_proposals": open_proposals,
            "unread_chats": social.unread_counts(state_dir, agent)}


def apply(state_dir, agent, op, args, *, round_n=0, known_agents=None,
          agent_states=None, cfg=None, clock=None) -> dict:
    """Tool dispatcher; the extra keyword arguments are the subsystem protocol."""
    budget = (cfg or {}).get("budget") or {}
    total = float(budget.get("total_pool_s", gov.DEFAULT_TOTAL_POOL_S))
    if op == "list_agents":
        return list_agents(agent_states, known_agents)
    if op == "get_budget":
        return get_budget(clock)
    if op == "read_state":
        return read_state(state_dir, agent, round_n, clock, total,
                          agent_states, known_agents)
    return stateio.error(f"unknown status op: {op}")


def render_section(state_dir, agent, round_n=0, cfg=None) -> str:
    """Status has nothing to add to the system message."""
    return ""
