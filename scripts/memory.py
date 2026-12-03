"""Per-agent persistent memory: pool of notes on the host, never in container."""
from __future__ import annotations

import json
import os
from pathlib import Path

CHAR_LIMIT = 1600  # ~400 tokens at ~4 chars/token; exact tokenizer later


def _path(state_dir, agent):
    return Path(state_dir) / "agents" / f"{agent}.json"


def load(state_dir, agent):
    p = _path(state_dir, agent)
    if p.is_file():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"memory": [], "next_id": 1}


def save(state_dir, agent, data):
    path = _path(state_dir, agent)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def used(data):
    return sum(len(i["text"]) for i in data["memory"])


def render(data):
    """Snapshot for the system message. Called once per turn."""
    if not data["memory"]:
        return ("Your persistent memory is empty. Notes saved with memory_add "
                "survive between rounds; everything else is forgotten when "
                "your turn ends.")
    lines = [f"[{i['id']}] {i['text']}" for i in data["memory"]]
    pct = round(100 * used(data) / CHAR_LIMIT)
    return ("Your persistent memory (survives between rounds):\n"
            + "\n".join(lines) + f"\nMemory usage: {pct}% of limit.")


def apply(state_dir, agent, op, args):
    data = load(state_dir, agent)
    text = str(args.get("text", "")).strip()

    if op == "memory_add":
        if not text:
            return {"error": "empty text"}
        if used(data) + len(text) > CHAR_LIMIT:
            return {"error": f"memory full: {used(data)}/{CHAR_LIMIT} chars. "
                             "Update or delete notes first."}
        item = {"id": data["next_id"], "text": text}
        data["next_id"] += 1
        data["memory"].append(item)

    elif op in ("memory_update", "memory_delete"):
        try:
            mid = int(args.get("id"))
        except (TypeError, ValueError):
            return {"error": "id must be an integer"}
        item = next((i for i in data["memory"] if i["id"] == mid), None)
        if item is None:
            return {"error": f"no note with id {mid}"}
        if op == "memory_delete":
            data["memory"].remove(item)
        else:
            if not text:
                return {"error": "empty text"}
            if used(data) - len(item["text"]) + len(text) > CHAR_LIMIT:
                return {"error": "update would exceed memory limit"}
            item["text"] = text
    else:
        return {"error": f"unknown memory op: {op}"}

    save(state_dir, agent, data)
    return {"ok": True, "usage_pct": round(100 * used(data) / CHAR_LIMIT)}