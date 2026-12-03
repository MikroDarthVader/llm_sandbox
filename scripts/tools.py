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
                             "description": "agent names, without your own"},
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
] + CHAT_TOOLS_SCHEMA


def execute_tool(name, args, clock, container, round_n,
                 agent="", state_dir="state", hard_cap=8000, known_agents=None):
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