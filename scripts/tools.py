"""Tool registry and execution.

Each host subsystem module exposes the same small protocol:

    TOOL_NAMES    - names it answers to
    TOOLS_SCHEMA  - OpenAI-style function schemas
    apply(...)    - the dispatcher, returning a result dict or {"error": ...}

The registry below aggregates those modules, so adding a subsystem means
adding one entry to ``SUBSYSTEMS``. ``run_bash`` is the only tool that runs
inside the container; everything else acts on host state and never enters it.
"""
from __future__ import annotations

import os
import subprocess

import gov
import memory
import social
import status
from worlds import STATE_DIR

SUBSYSTEMS = (memory, social, gov, status)

RUN_BASH_SCHEMA = {"type": "function", "function": {
    "name": "run_bash",
    "description": "Run a bash command in the shared Ubuntu container. "
                   "Returns combined stdout+stderr. Files persist between rounds.",
    "parameters": {"type": "object", "properties": {
        "command": {"type": "string"},
        "max_output_chars": {"type": "integer",
                             "description": "output limit, default 500"}},
        "required": ["command"]}}}

TOOLS_SCHEMA = [RUN_BASH_SCHEMA] + [
    schema for module in SUBSYSTEMS for schema in module.TOOLS_SCHEMA]

TOOL_NAMES = {"run_bash"} | {
    name for module in SUBSYSTEMS for name in module.TOOL_NAMES}


def _run_bash(args, clock, container, hard_cap) -> dict:
    """One bash command inside the container, bounded by the turn clock."""
    command = str(args.get("command") or "")
    if not command.strip():
        return {"error": "empty command"}
    try:
        limit = int(args.get("max_output_chars", 500))
    except (TypeError, ValueError):
        limit = 500
    limit = max(1, min(limit, hard_cap))
    timeout = clock.remaining()
    if timeout <= 0.05:
        return {"error": "turn budget exhausted"}

    # `timeout` runs INSIDE the container: it kills the process there, not only
    # the local docker CLI. There is no separate bash limit: the turn budget is
    # the only bound. The outer timeout is a safety net for docker itself.
    docker = os.environ.get("LLM_SANDBOX_DOCKER", "docker")
    wrapped = [docker, "exec", container,
               "timeout", "-k", "2", f"{timeout:.2f}", "bash", "-lc", command]
    try:
        process = subprocess.run(wrapped, capture_output=True,
                                 timeout=timeout + 5.0,
                                 encoding="utf-8", errors="replace")
        output = (process.stdout or "") + (process.stderr or "")
        code = process.returncode
        timed_out = code in (124, 137)
    except subprocess.TimeoutExpired as exc:
        output = (exc.stdout or "") + (exc.stderr or "")
        code, timed_out = None, True
    except OSError as exc:
        return {"error": f"cannot run docker: {type(exc).__name__}: {exc}"}

    result = {"output": output[:limit], "exit_code": code}
    if len(output) > limit:
        result["truncated_chars"] = len(output) - limit
    if timed_out:
        result["note"] = "command killed by turn timer"
    return result


def _turn_meta(clock, round_n) -> dict:
    """Clock and round read after the call, as the next generation sees them."""
    return {"elapsed_s": round(clock.elapsed(), 2),
            "remaining_budget_s": round(clock.remaining(), 2), "round": round_n}


def execute_tool(name, args, clock, container, round_n, agent="",
                 state_dir=STATE_DIR, hard_cap=8000, known_agents=None,
                 agent_states=None, cfg=None) -> dict:
    """Dispatch one tool call to the container or to a host subsystem."""
    if not isinstance(args, dict):
        return {"error": "tool arguments must be an object",
                "_meta": _turn_meta(clock, round_n)}
    if name == "run_bash":
        result = _run_bash(args, clock, container, hard_cap)
    else:
        result = None
        for module in SUBSYSTEMS:
            if name in module.TOOL_NAMES:
                result = module.apply(state_dir, agent, name, args,
                                      round_n=round_n,
                                      known_agents=known_agents,
                                      agent_states=agent_states, cfg=cfg,
                                      clock=clock)
                break
        if result is None:
            result = {"error": f"unknown tool: {name}"}
    result["_meta"] = _turn_meta(clock, round_n)
    return result
