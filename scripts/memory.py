"""Per-agent persistent memory: a pool of notes on the host.

Memory is the only thing that automatically survives between rounds. The agent
sees the whole pool in its system message and edits it with three write-only
tools; there are no read tools by design.
"""
from __future__ import annotations

import stateio

CHAR_LIMIT = 1600  # ~400 tokens at ~4 chars/token; exact tokenizer later

TOOL_NAMES = ("memory_add", "memory_update", "memory_delete")

TOOLS_SCHEMA = [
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
                       "required": ["id"]}}},
]


def _path(state_dir, agent):
    return stateio.state_path(state_dir, "agents", f"{agent}.json")


def load(state_dir, agent) -> dict:
    data = stateio.read_json(_path(state_dir, agent),
                             {"memory": [], "next_id": 1})
    if not isinstance(data, dict) or "memory" not in data:
        return {"memory": [], "next_id": 1}
    data.setdefault("next_id", 1)
    return data


def save(state_dir, agent, data) -> None:
    stateio.write_json_atomic(_path(state_dir, agent), data, indent=1)


def used(data) -> int:
    return sum(len(item["text"]) for item in data["memory"])


def render(data) -> str:
    """Snapshot for the system message; called once per turn."""
    if not data["memory"]:
        return ("Your persistent memory is empty. Notes saved with memory_add "
                "survive between rounds; everything else is forgotten when "
                "your turn ends.")
    lines = [f"[{item['id']}] {item['text']}" for item in data["memory"]]
    percent = round(100 * used(data) / CHAR_LIMIT)
    return ("Your persistent memory (survives between rounds):\n"
            + "\n".join(lines) + f"\nMemory usage: {percent}% of limit.")


def render_section(state_dir, agent, round_n=0, cfg=None) -> str:
    """Context-section hook: the memory snapshot shown in every turn."""
    return render(load(state_dir, agent))


def apply(state_dir, agent, op, args, *, round_n=0, known_agents=None,
          agent_states=None, cfg=None, clock=None) -> dict:
    """Tool dispatcher; the extra keyword arguments are the subsystem protocol."""
    data = load(state_dir, agent)
    text = str(args.get("text", "")).strip()

    if op == "memory_add":
        if not text:
            return stateio.error("empty text")
        if used(data) + len(text) > CHAR_LIMIT:
            return stateio.error(
                f"memory full: {used(data)}/{CHAR_LIMIT} chars. "
                "Update or delete notes first.")
        item = {"id": data["next_id"], "text": text}
        data["next_id"] += 1
        data["memory"].append(item)

    elif op in ("memory_update", "memory_delete"):
        note_id, problem = stateio.as_int(args.get("id"), "id")
        if problem:
            return stateio.error(problem)
        item = next((entry for entry in data["memory"]
                     if entry["id"] == note_id), None)
        if item is None:
            return stateio.error(f"no note with id {note_id}")
        if op == "memory_delete":
            data["memory"].remove(item)
        else:
            if not text:
                return stateio.error("empty text")
            if used(data) - len(item["text"]) + len(text) > CHAR_LIMIT:
                return stateio.error("update would exceed memory limit")
            item["text"] = text
    else:
        return stateio.error(f"unknown memory op: {op}")

    save(state_dir, agent, data)
    return {"ok": True, "usage_pct": round(100 * used(data) / CHAR_LIMIT)}
