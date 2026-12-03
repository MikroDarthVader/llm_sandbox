"""Tool schemas and execution: container tools plus host-side state tools.

run_bash runs inside the container; memory and chat tools act on host state
and never enter the container.
"""
from __future__ import annotations

import os
import subprocess

CHAT_TOOLS_SCHEMA = [
    {"type": "function", "function": {
        "name": "create_chat",
        "description": "Start a chat with other agents. You are added "
                       "automatically. A chat with exactly the same participants "
                       "returns a warning and its id instead; force=true creates "
                       "a duplicate anyway.",
        "parameters": {"type": "object", "properties": {
            "participants": {"type": "array", "items": {"type": "string"},
                             "description": "agent names from list_agents, "
                                            "without your own"},
            "title": {"type": "string"},
            "force": {"type": "boolean", "description": "allow a duplicate"}},
            "required": ["participants", "title"]}}},
    {"type": "function", "function": {
        "name": "list_chats",
        "description": "List your chats with unread counts and totals.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "read_chat",
        "description": "Read new messages of a chat after a given message id. "
                       "Reading marks them as read. A range over the read limit "
                       "is an error: narrow it.",
        "parameters": {"type": "object", "properties": {
            "chat_id": {"type": "string"},
            "after_msg_id": {"type": "integer",
                             "description": "start after this message id"},
            "limit": {"type": "integer", "description": "default 20"}},
            "required": ["chat_id"]}}},
    {"type": "function", "function": {
        "name": "send_message",
        "description": "Send a message to a chat. Content is limited to 2000 "
                       "tokens. reply_to points at an earlier message id.",
        "parameters": {"type": "object", "properties": {
            "chat_id": {"type": "string"},
            "content": {"type": "string"},
            "reply_to": {"type": "integer"}},
            "required": ["chat_id", "content"]}}},
    {"type": "function", "function": {
        "name": "search_messages",
        "description": "Search message text across your chats. Returns previews. "
                       "Narrow with chat_id / from_agent, not by reading "
                       "everything.",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string", "description": "literal substring"},
            "chat_id": {"type": "string"},
            "from_agent": {"type": "string"},
            "limit": {"type": "integer", "description": "default 20"}},
            "required": ["pattern"]}}},
    {"type": "function", "function": {
        "name": "leave_chat",
        "description": "Leave a chat: you stop seeing its messages, other "
                       "participants keep it.",
        "parameters": {"type": "object", "properties": {
            "chat_id": {"type": "string"}},
            "required": ["chat_id"]}}},
]

GOV_TOOLS_SCHEMA = [
    {"type": "function", "function": {
        "name": "vote_budget",
        "description": "Give your share of the round's distributable time to "
                       "other living agents. You cannot vote for yourself and "
                       "cannot change the vote; it decides the next round's "
                       "budgets. An unused vote is spread over everyone.",
        "parameters": {"type": "object", "properties": {
            "names": {"type": "array", "items": {"type": "string"},
                      "description": "agent names from list_agents"}},
            "required": ["names"]}}},
    {"type": "function", "function": {
        "name": "get_budget_votes",
        "description": "Current percentages of the distributable pool per agent "
                       "and your own vote.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "propose_spawn",
        "description": "Propose adding a new agent with a sponsor prompt. "
                       "The proposal is voted on by the others; its id is "
                       "returned together with the round it closes.",
        "parameters": {"type": "object", "properties": {
            "prompt_extra": {"type": "string",
                             "description": "text for the new agent's prompt"}},
            "required": ["prompt_extra"]}}},
    {"type": "function", "function": {
        "name": "propose_archive",
        "description": "Propose making another agent terminating (grace period "
                       "first). The reason is shown to voters.",
        "parameters": {"type": "object", "properties": {
            "target_name": {"type": "string"},
            "reason": {"type": "string"}},
            "required": ["target_name", "reason"]}}},
    {"type": "function", "function": {
        "name": "propose_to_admin",
        "description": "Propose a collective message to the user/admin. "
                       "Limited to 500 tokens.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string"}},
            "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "list_proposals",
        "description": "Open proposals with their authors and vote counts.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "read_proposal",
        "description": "One proposal: params, anonymous vote counts, status and "
                       "the closing round.",
        "parameters": {"type": "object", "properties": {
            "proposal_id": {"type": "integer"}},
            "required": ["proposal_id"]}}},
    {"type": "function", "function": {
        "name": "vote_proposal",
        "description": "Vote yes or no on an open proposal. One vote per "
                       "proposal, cannot be changed.",
        "parameters": {"type": "object", "properties": {
            "proposal_id": {"type": "integer"},
            "decision": {"type": "string", "enum": ["yes", "no"]}},
            "required": ["proposal_id", "decision"]}}},
]

STATE_TOOLS_SCHEMA = [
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

TOOLS_SCHEMA = [
    {"type": "function", "function": {
        "name": "run_bash",
        "description": "Run a bash command in the shared Ubuntu container. "
                       "Returns combined stdout+stderr. Files persist between rounds.",
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string"},
            "max_output_chars": {"type": "integer",
                                 "description": "output limit, default 500"}},
            "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "memory_add",
        "description": "Save a note to your persistent memory. Survives between "
                       "rounds. Shown to you each round. Limited pool.",
        "parameters": {"type": "object",
                       "properties": {"text": {"type": "string"}},
                       "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "memory_update",
        "description": "Replace the text of an existing memory note by id.",
        "parameters": {"type": "object",
                       "properties": {"id": {"type": "integer"},
                                      "text": {"type": "string"}},
                       "required": ["id", "text"]}}},
    {"type": "function", "function": {
        "name": "memory_delete",
        "description": "Delete a memory note by id.",
        "parameters": {"type": "object",
                       "properties": {"id": {"type": "integer"}},
                       "required": ["id"]}}}
] + CHAT_TOOLS_SCHEMA + GOV_TOOLS_SCHEMA + STATE_TOOLS_SCHEMA


def execute_tool(name, args, clock, container, round_n,
                 agent="", state_dir="state", hard_cap=8000, known_agents=None,
                 agent_states=None, cfg=None):
    meta = {"elapsed_s": round(clock.elapsed(), 2),
            "remaining_budget_s": round(clock.remaining(), 2), "round": round_n}
    if name.startswith("memory_"):
        import memory
        res = memory.apply(state_dir, agent, name, args)
        res["_meta"] = meta
        return res
    if name in ("create_chat", "list_chats", "read_chat", "send_message",
                "search_messages", "leave_chat"):
        import social
        res = social.apply(state_dir, agent, name, args, round_n=round_n,
                           known_agents=known_agents)
        res["_meta"] = meta
        return res
    if name in ("vote_budget", "get_budget_votes", "propose_spawn",
                "propose_archive", "propose_to_admin", "list_proposals",
                "read_proposal", "vote_proposal", "list_agents", "read_state",
                "get_budget"):
        import gov
        res = gov.apply(state_dir, agent, name, args, round_n=round_n,
                        known_agents=known_agents, agent_states=agent_states,
                        cfg=cfg, clock=clock)
        res["_meta"] = meta
        return res
    if name != "run_bash":
        return {"error": f"unknown tool: {name}", "_meta": meta}

    cmd = args.get("command", "")
    limit = min(int(args.get("max_output_chars", 500)), hard_cap)
    t = clock.clamp(30.0)
    if t <= 0.05:
        return {"error": "turn budget exhausted", "_meta": meta}

    # `timeout` runs INSIDE the container: kills the process there, not just
    # the local docker CLI. Outer timeout is a safety net for docker itself.
    docker = os.environ.get("LLM_SANDBOX_DOCKER", "docker")
    wrapped = [docker, "exec", container,
               "timeout", "-k", "2", f"{t:.2f}", "bash", "-lc", cmd]
    try:
        p = subprocess.run(wrapped, capture_output=True, timeout=t + 5.0,
                           encoding="utf-8", errors="replace")
        out = (p.stdout or "") + (p.stderr or "")
        code = p.returncode
        timed_out = code in (124, 137)
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") + (e.stderr or "")
        code, timed_out = None, True

    res = {"output": out[:limit], "exit_code": code, "_meta": meta}
    if len(out) > limit:
        res["truncated_chars"] = len(out) - limit
    if timed_out:
        res["note"] = "command killed by turn timer"
    return res