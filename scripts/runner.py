"""Entry point: world persistence, the round loop, logging and pause/broadcast.

The runner owns only the world container around rounds: it loads (or resumes)
`state/world.json`, reports each round to the console and `state/log.jsonl`,
saves after every round, and handles Ctrl+C / the optional per-round pause.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import time
from dataclasses import asdict, fields
from pathlib import Path

import stateio
from core import AgentState, WorldState
from round import run_round

try:
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
except Exception:                                  # noqa: BLE001 - best effort
    pass

STATE = Path("state")
_stop = {"flag": False}


def _sigint(sig, frame) -> None:
    if _stop["flag"]:
        raise KeyboardInterrupt          # second Ctrl+C = hard exit
    _stop["flag"] = True
    print("\n[stop requested: finishing current round, then pause]")


class Logger:
    """Console (ASCII) + `state/log.jsonl` mirror. Full generation texts kept."""

    def __init__(self):
        STATE.mkdir(exist_ok=True)
        self._file = open(STATE / "log.jsonl", "a", encoding="utf-8")
        self._buffer: dict[str, list[str]] = {}

    def _journal(self, event: str, **payload) -> None:
        record = {"t": round(time.time(), 3), "event": event, **payload}
        self._file.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._file.flush()

    def round_start(self, n, pool, each, order) -> None:
        print(f"\n=== ROUND {n} === pool {pool:.2f}s | {len(order)} agents "
              f"| {each:.2f}s each")
        print(f"    order: {' -> '.join(order)}")
        self._journal("round_start", round=n, pool_s=pool, each_s=each,
                      order=order)

    def turn_start(self, name, kind, budget) -> None:
        print(f"\n  > {name} ({kind}) budget {budget:.2f}s")

    def action(self, name, index, duration, cut=False) -> None:
        print(f"      action {index}: {duration:.2f}s{'  [CUT]' if cut else ''}")

    def piece(self, name, piece) -> None:
        print(piece, end="", flush=True)
        self._buffer.setdefault(name, []).append(piece)

    def reasoning(self, name, text) -> None:
        """Hidden thinking is its own event so it never mixes into `gen` text."""
        self._journal("reasoning", agent=name, text=text)

    def generation(self, name, stats) -> None:
        ttft = (f"{stats['ttft_s']:.2f}s"
                if stats["ttft_s"] is not None else "-")
        think = f", think {stats['reasoning']}" if stats.get("reasoning") else ""
        print(f"\n      [gen: {stats['tokens']} tok{think}, ttft {ttft}"
              f"{' , ABORTED' if stats['aborted'] else ''}]")
        self._journal("gen", agent=name,
                      text="".join(self._buffer.pop(name, [])),
                      tokens=stats["tokens"], reasoning=stats.get("reasoning", 0),
                      ttft_s=stats["ttft_s"], aborted=stats["aborted"],
                      finish=stats.get("finish"))
        if stats.get("reasoning_text"):
            self.reasoning(name, stats["reasoning_text"])

    def tool(self, name, tool, args, result) -> None:
        argument = str(args.get("command", args))[:80]
        if tool.startswith("memory_"):
            info = result.get("error") or f"ok usage={result.get('usage_pct')}%"
            print(f"\n      [tool {tool}: {argument} -> {info}]")
        else:
            output = str(result.get("output", result.get("error", "")))[:80]
            print(f"\n      [tool {tool}: {argument} -> "
                  f"exit={result.get('exit_code')} out={output.replace(chr(10), ' ')!r}]")
        self._journal("tool", agent=name, tool=tool, args=args, res=result)

    def gov(self, text) -> None:
        """Proposal/budget events that are not tied to one agent action."""
        print(f"\n      [gov: {text}]")
        self._journal("gov", text=text)

    def turn_end(self, result) -> None:
        tag = "done" if result.ended_by == "done" else result.ended_by.upper()
        line = (f"  - {result.agent}: {tag} | {result.elapsed_s:.2f}s used "
                f"| {result.unused_s:.2f}s unused | {result.actions} actions")
        if result.note:
            line += f" | {result.note}"
        print(line)
        self._journal("turn", agent=result.agent, budget_s=result.budget_s,
                      elapsed_s=result.elapsed_s, ended_by=result.ended_by,
                      actions=result.actions, note=result.note)

    def round_end(self, n, wall, pool, results) -> None:
        print(f"\n=== ROUND {n} END === wall {wall:.2f}s of {pool:.2f}s "
              f"| {max(0.0, pool - wall):.2f}s saved")
        self._journal("round_end", round=n, wall_s=wall, pool_s=pool)

    def summary(self, reports) -> None:
        wall = sum(report.wall_s for report in reports)
        pool = sum(report.pool_s for report in reports)
        percent = f"({100 * (pool - wall) / pool:.0f}%)" if pool else ""
        print(f"\n=== SUMMARY === {len(reports)} rounds | wall {wall:.2f}s "
              f"of {pool:.2f}s | {pool - wall:.2f}s saved {percent}")
        per_agent: dict[str, dict] = {}
        for report in reports:
            for result in report.results:
                totals = per_agent.setdefault(result.agent, dict(
                    actions=0, used=0.0, unused=0.0, timeouts=0))
                totals["actions"] += result.actions
                totals["used"] += result.elapsed_s
                totals["unused"] += result.unused_s
                totals["timeouts"] += int(result.ended_by == "timeout")
        for name, totals in per_agent.items():
            print(f"    {name:<10} {totals['actions']:>4} actions | "
                  f"{totals['used']:>7.2f}s used | "
                  f"{totals['unused']:>7.2f}s unused | "
                  f"{totals['timeouts']} timeouts")


def _agent_state(entry: dict) -> AgentState:
    """Tolerate state written by older versions (unknown keys are dropped)."""
    known = {field.name for field in fields(AgentState)}
    return AgentState(**{key: value for key, value in entry.items()
                         if key in known})


def load_world(cfg: dict) -> WorldState:
    saved = stateio.read_json(STATE / "world.json", None)
    if isinstance(saved, dict) and "round" in saved:
        world = WorldState(round=saved["round"],
                           agents=[_agent_state(entry)
                                   for entry in saved["agents"]])
        print(f"[resume] world.json found: continuing after round {world.round}")
        return world
    return WorldState(round=0,
                      agents=[_agent_state(entry) for entry in cfg["agents"]])


def save_world(world: WorldState) -> None:
    stateio.write_json_atomic(
        STATE / "world.json",
        {"round": world.round,
         "agents": [asdict(agent) for agent in world.agents]}, indent=1)


def load_broadcast(round_n: int) -> str:
    data = stateio.read_json(STATE / "admin" / "broadcast.json", None)
    if isinstance(data, dict) and data.get("for_round") == round_n:
        return data.get("text", "")
    return ""


def save_broadcast(text: str, round_n: int) -> None:
    stateio.write_json_atomic(STATE / "admin" / "broadcast.json",
                              {"for_round": round_n, "text": text})


def pause(world: WorldState) -> bool:
    """False = save & quit. Typed text becomes the next round's broadcast."""
    print(f"\n--- pause after round {world.round} (world saved) ---")
    try:
        message = input("broadcast to agents (Enter=continue, 'exit'=quit): ").strip()
    except EOFError:
        return True
    if message.lower() == "exit":
        return False
    if message:
        save_broadcast(message, world.round + 1)
        print(f"[broadcast saved for round {world.round + 1}]")
    return True


def load_cfg() -> dict:
    """World cfg.json plus the machine part from setup.json.

    setup.json is the single owner of the llama-server address (setup.py writes
    it). cfg.json llm.host/port stays a fallback for worlds copied without it.
    """
    cfg = json.loads(Path("cfg.json").read_text(encoding="utf-8-sig"))
    machine_part = Path("setup.json")
    machine = stateio.read_json(machine_part, None)
    if machine is None:
        if machine_part.is_file():
            print("[warn] setup.json unreadable; using cfg.json llm.*")
        return cfg
    llm = cfg.setdefault("llm", {})
    if machine.get("port"):
        llm["port"] = int(machine["port"])
    llm["host"] = "127.0.0.1"
    if machine.get("api_key"):
        llm["api_key"] = str(machine["api_key"])
    return cfg


def main() -> None:
    from agents import LLMAgent
    from llm import LLMClient

    cfg = load_cfg()
    log = Logger()
    world = load_world(cfg)
    client = LLMClient(cfg["llm"]["host"], int(cfg["llm"]["port"]),
                       str(cfg["llm"].get("api_key") or ""))
    system = (Path("prompts/base_system.md").read_text(encoding="utf-8")
              if Path("prompts/base_system.md").is_file()
              else "You are an agent in a shared sandbox. No tools yet. Be brief.")
    task = (Path("prompts/user_task.md").read_text(encoding="utf-8")
            if Path("prompts/user_task.md").is_file()
            else "Write a 5-10 line plan for an RC circuit simulator in Python.")
    container = os.environ.get("CONTAINER_NAME", "")
    agent_names = [agent.name for agent in world.agents]
    agents = [LLMAgent(state, client, cfg, system, task, container,
                       agent_names=agent_names, agent_states=world.agents)
              for state in world.agents]

    signal.signal(signal.SIGINT, _sigint)
    reports = []
    total = int(cfg["rounds"])
    try:
        while world.round < total:
            world.round += 1
            broadcast = load_broadcast(world.round)
            for agent in agents:
                agent.broadcast = broadcast
            if broadcast:
                print(f"[broadcast for round {world.round}: {broadcast[:80]!r}]")
            reports.append(run_round(world, agents, cfg, log, state_dir=STATE))
            save_world(world)
            if _stop["flag"] or cfg.get("pause_each_round", False):
                _stop["flag"] = False
                if not pause(world):
                    break
    except KeyboardInterrupt:
        print("\n[hard stop]")
        save_world(world)
    if reports:
        log.summary(reports)


if __name__ == "__main__":
    main()
