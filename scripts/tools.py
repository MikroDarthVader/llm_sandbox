"""Tool execution inside the sandbox container."""
from __future__ import annotations

import os
import subprocess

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
]


def execute_tool(name, args, clock, container, round_n,
                 agent="", state_dir="world_state", hard_cap=8000):
    meta = {"elapsed_s": round(clock.elapsed(), 2),
            "remaining_budget_s": round(clock.remaining(), 2), "round": round_n}
    if not isinstance(args, dict):
        return {"error": "tool arguments must be an object", "_meta": meta}
    if name.startswith("memory_"):
        import memory
        res = memory.apply(state_dir, agent, name, args)
        res["_meta"] = meta
        return res
    if name != "run_bash":
        return {"error": f"unknown tool: {name}", "_meta": meta}

    cmd = str(args.get("command") or "")
    if not cmd.strip():
        return {"error": "empty command", "_meta": meta}
    try:
        limit = int(args.get("max_output_chars", 500))
    except (TypeError, ValueError):
        limit = 500
    limit = max(1, min(limit, hard_cap))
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
    except OSError as e:
        return {"error": f"cannot run docker: {type(e).__name__}: {e}", "_meta": meta}

    res = {"output": out[:limit], "exit_code": code, "_meta": meta}
    if len(out) > limit:
        res["truncated_chars"] = len(out) - limit
    if timed_out:
        res["note"] = "command killed by turn timer"
    return res