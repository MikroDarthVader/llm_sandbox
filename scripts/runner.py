"""Entry point: world persistence, the round loop, logging and pause/broadcast.

The runner owns only the world container around rounds: it loads (or resumes)
`world_state/world.json`, reports each round to the console and the JSONL
journal, saves after every round, and handles Ctrl+C / the optional pause.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import time
from dataclasses import asdict, fields
from pathlib import Path

from agents import LLMAgent
from core import AgentState, WorldState
from llm import LLMClient, server_ok
from round import run_round
from tools import TOOLS_SCHEMA
from worlds import STATE_DIR

import runlog

try:
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
except Exception:                                   # noqa: BLE001
    pass

STATE = Path(STATE_DIR)
_stop = {"flag": False}
PAUSE_HINT = ("      [pause pending] the round finishes, then the pause menu opens; "
              "Ctrl+C again = exit now (this round is not counted)")


def _sigint(sig, frm):
    if _stop["flag"]:
        raise KeyboardInterrupt          # second Ctrl+C = hard exit
    _stop["flag"] = True
    print("\n[ctrl+c] pause requested: finishing the current round, "
          "then the pause menu opens")
    print("[ctrl+c] press Ctrl+C again to exit now "
          "(the current round is not counted)")


class Logger:
    """Console (ASCII) + `world_state/logs/log.jsonl` + the HTML run log."""

    def __init__(self):
        (STATE / "logs").mkdir(parents=True, exist_ok=True)
        self._f = open(STATE / "logs" / "log.jsonl", "a", encoding="utf-8")
        self._buf: dict[str, list[str]] = {}
        self._html = runlog.Renderer(STATE / "logs" / "run.html")
        self._html_broken = False
        print(f"[log] human run log: {STATE / 'logs' / 'run.html'}")

    @staticmethod
    def _pause_pending() -> None:
        if _stop["flag"]:
            print(PAUSE_HINT)

    @staticmethod
    def _redacted(cfg: dict) -> dict:
        """Config copy safe to log: the llama-server token never enters logs."""
        safe = {key: value for key, value in cfg.items() if key != "llm"}
        safe["llm"] = {key: value for key, value in (cfg.get("llm") or {}).items()
                       if key != "api_key"}
        return safe

    def _j(self, event, **kw):
        record = {"t": round(time.time(), 3), "event": event, **kw}
        self._f.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._f.flush()
        if self._html_broken:
            return
        try:
            self._html.add(record)
        except OSError as exc:                      # a log must not kill the run
            self._html_broken = True
            print(f"      [warn] human run log disabled: {exc}")

    def run_start(self, world_name, cfg, base_prompt, tools, agent_names,
                  resumed_round):
        """The shared starting point: machine-independent settings and the prompt."""
        self._j("run_start", world=world_name,
                started=time.strftime("%Y-%m-%dT%H:%M:%S"),
                resumed_round=int(resumed_round), cfg=self._redacted(cfg),
                agents=list(agent_names), tools=list(tools),
                base_prompt=base_prompt)

    def prompt(self, name, round_n, budget_s, sections, user):
        """What one agent is given at the start of its turn."""
        self._j("prompt", agent=name, round=int(round_n),
                budget_s=round(float(budget_s), 2),
                sections=[{"module": module, "text": text}
                          for module, text in sections],
                user=user)

    def close(self) -> None:
        """Close both sinks; the process may exit right after the last round."""
        try:
            self._f.close()
        finally:
            self._html.close()

    def round_start(self, n, pool, each, order):
        print(f"\n=== ROUND {n} === pool {pool:.2f}s | {len(order)} agents "
              f"| {each:.2f}s each")
        print(f"    order: {' -> '.join(order)}")
        self._j("round_start", round=n, pool_s=pool, each_s=each, order=order)
        self._pause_pending()

    def turn_start(self, name, budget):
        print(f"\n  > {name} budget {budget:.2f}s")

    def warn(self, text):
        print(f"\n      [warn] {text}")
        self._j("warn", text=text)

    def piece(self, name, piece):
        print(piece, end="", flush=True)
        self._buf.setdefault(name, []).append(piece)

    def reasoning(self, name, text):
        """Hidden thinking is its own event so it never mixes into `gen` text."""
        self._j("reasoning", agent=name, text=text)

    def generation(self, name, stats):
        ttft = f"{stats['ttft_s']:.2f}s" if stats["ttft_s"] is not None else "-"
        think = f", think {stats['reasoning']}" if stats.get("reasoning") else ""
        calls = len(stats.get("tool_calls") or [])
        tool_part = f", {calls} tool call(s)" if calls else ""
        text = "".join(self._buf.pop(name, []))
        empty = not text and not calls and not stats["aborted"]
        print(f"\n      [gen: {stats['tokens']} tok{think}{tool_part}, ttft {ttft}"
              f"{' , ABORTED' if stats['aborted'] else ''}"
              f"{' , EMPTY' if empty else ''}]")
        self._j("gen", agent=name, text=text,
                tokens=stats["tokens"], reasoning=stats.get("reasoning", 0),
                ttft_s=stats["ttft_s"], aborted=stats["aborted"],
                finish=stats.get("finish"), calls=calls, empty=empty)
        if stats.get("reasoning_text"):
            self.reasoning(name, stats["reasoning_text"])

    def tool(self, name, tool, args, res):
        argument = str(args.get("command", args))[:80]
        if tool.startswith("memory_"):
            info = res.get("error") or f"ok usage={res.get('usage_pct')}%"
            print(f"\n      [tool {tool}: {argument} -> {info}]")
        else:
            out = str(res.get("output", res.get("error", "")))[:80].replace("\n", " ")
            print(f"\n      [tool {tool}: {argument} -> exit={res.get('exit_code')} "
                  f"out={out!r}]")
        self._j("tool", agent=name, tool=tool, args=args, res=res)

    def gov(self, text):
        """Proposal/budget events that are not tied to one agent action."""
        print(f"\n      [gov: {text}]")
        self._j("gov", text=text)

    def turn_end(self, result):
        tag = "done" if result.ended_by == "done" else result.ended_by.upper()
        line = (f"  - {result.agent}: {tag} | {result.elapsed_s:.2f}s used "
                f"| {result.unused_s:.2f}s unused | {result.actions} actions")
        if result.note:
            line += f" | {result.note}"
        print(line)
        self._j("turn", agent=result.agent, budget_s=result.budget_s,
                elapsed_s=result.elapsed_s, ended_by=result.ended_by,
                actions=result.actions, note=result.note)
        self._pause_pending()

    def round_end(self, n, wall, pool, results):
        print(f"\n=== ROUND {n} END === wall {wall:.2f}s of {pool:.2f}s "
              f"| {max(0.0, pool - wall):.2f}s saved")
        self._j("round_end", round=n, wall_s=wall, pool_s=pool)
        self._pause_pending()

    def summary(self, reports):
        wall = sum(report.wall_s for report in reports)
        pool = sum(report.pool_s for report in reports)
        saved = pool - wall
        share = f" ({100 * saved / pool:.0f}%)" if pool else ""
        print(f"\n=== SUMMARY === {len(reports)} rounds | wall {wall:.2f}s "
              f"of {pool:.2f}s | {saved:.2f}s saved{share}")
        per: dict[str, dict] = {}
        for report in reports:
            for result in report.results:
                totals = per.setdefault(result.agent, dict(
                    actions=0, used=0.0, unused=0.0, timeouts=0))
                totals["actions"] += result.actions
                totals["used"] += result.elapsed_s
                totals["unused"] += result.unused_s
                totals["timeouts"] += int(result.ended_by == "timeout")
        for name, totals in per.items():
            print(f"    {name:<10} {totals['actions']:>4} actions | "
                  f"{totals['used']:>7.2f}s used | "
                  f"{totals['unused']:>7.2f}s unused | "
                  f"{totals['timeouts']} timeouts")
        self._j("summary", rounds=len(reports), wall_s=round(wall, 2),
                pool_s=round(pool, 2), agents=per)


def _agent_state(data: dict) -> AgentState:
    """Tolerant world.json reader: old/extra keys (for example `behavior`) are ignored."""
    known = {field.name for field in fields(AgentState)}
    return AgentState(**{key: value for key, value in data.items() if key in known})


def load_world(cfg: dict) -> WorldState:
    path = STATE / "world.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            world = WorldState(round=int(data["round"]),
                               agents=[_agent_state(agent)
                                       for agent in data["agents"]])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            sys.exit(f"error: {STATE}/world.json is unreadable ({exc}); "
                     "fix it or remove it to start from cfg.json")
        print(f"[resume] world.json found: continuing after round {world.round}")
        return world
    return WorldState(round=0, agents=[AgentState(name=entry["name"])
                                       for entry in cfg["agents"]])


def save_world(world: WorldState) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = STATE / "world.json.tmp"
    tmp.write_text(json.dumps({"round": world.round,
                               "agents": [asdict(agent) for agent in world.agents]},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE / "world.json")


def load_broadcast(round_n: int) -> str:
    path = STATE / "admin" / "broadcast.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            print(f"[warn] broadcast.json unreadable ({exc}); ignoring it")
            return ""
        if data.get("for_round") == round_n:
            return data.get("text", "")
    return ""


def save_broadcast(text: str, round_n: int) -> None:
    path = STATE / "admin" / "broadcast.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"for_round": round_n, "text": text},
                              ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def pause(world: WorldState) -> bool:
    """False = save & quit. Typed text becomes the next round's broadcast."""
    print(f"\n--- pause after round {world.round} (world saved) ---")
    print("  Enter = continue; 'exit' = quit; any other text = message to all "
          "agents in the next round")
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


def _env_int(name: str) -> int | None:
    raw = os.environ.get(name, "")
    return int(raw) if raw.isdigit() else None


def load_cfg() -> dict:
    """World cfg.json plus the machine part.

    One owner per fact, in this order for the server address, token and context:
      1. LLM_SANDBOX_LLM_PORT / LLM_SANDBOX_API_KEY / LLM_SANDBOX_LLM_CTX from
         the launcher (run.py passes the live host setup.json values),
      2. setup.json copied into the world (a moved world may carry a stale one),
      3. cfg.json llm.port (project fallback).
    """
    cfg = json.loads(Path("cfg.json").read_text(encoding="utf-8-sig"))
    llm = cfg.setdefault("llm", {})
    port = _env_int("LLM_SANDBOX_LLM_PORT")
    api_key = os.environ.get("LLM_SANDBOX_API_KEY") or None
    context = _env_int("LLM_SANDBOX_LLM_CTX")
    machine_file = Path("setup.json")
    if machine_file.is_file() and (port is None or api_key is None or context is None):
        try:
            machine = json.loads(machine_file.read_text(encoding="utf-8-sig"))
            if port is None:
                port = int(machine.get("port") or 0) or None
            if api_key is None:
                api_key = str(machine.get("api_key") or "") or None
            if context is None:
                context = int(machine.get("ctx") or 0) or None
        except (OSError, ValueError) as exc:
            print(f"[warn] setup.json unreadable ({exc}); using cfg.json llm.*")
    if port is not None:
        llm["port"] = port
    if api_key:
        llm["api_key"] = api_key
    if context is not None:
        llm["context_tokens"] = context
    llm["host"] = "127.0.0.1"
    return cfg


def read_required(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        sys.exit(f"error: cannot read {path}: {exc} (a world must be deployed by "
                 "deploy.py, not launched from the bare repository)")


def main() -> int:
    cfg = load_cfg()
    log = Logger()
    world = load_world(cfg)

    system = read_required("prompts/base_system.md")
    task = read_required("prompts/user_task.md")
    log.run_start(Path.cwd().name, cfg, system,
                  [schema["function"]["name"] for schema in TOOLS_SCHEMA],
                  [state.name for state in world.agents], world.round)
    client_host = cfg["llm"]["host"]
    client_port = int(cfg["llm"]["port"])
    if not server_ok(client_host, client_port):
        print(f"error: llama-server is not reachable on {client_host}:{client_port} "
              "- run 'python setup.py' (or run the world through run.py)")
        return 1
    client = LLMClient(client_host, client_port,
                       str(cfg["llm"].get("api_key") or ""))
    container = os.environ.get("CONTAINER_NAME", "")
    agent_names = [state.name for state in world.agents]
    agents = [LLMAgent(state, client, cfg, system, task, container,
                       agent_names=agent_names, agent_states=world.agents)
              for state in world.agents]

    signal.signal(signal.SIGINT, _sigint)
    reports = []
    total = int(cfg["rounds"])
    if not agents:
        print("[done] no agents left - the simulation ends")
        return 0
    try:
        while world.round < total:
            world.round += 1
            broadcast = load_broadcast(world.round)
            for agent in agents:
                agent.broadcast = broadcast
            if broadcast:
                print(f"[broadcast for round {world.round}: {broadcast[:80]!r}]")
            try:
                reports.append(run_round(world, agents, cfg, log, state_dir=STATE))
            except KeyboardInterrupt:
                # The round was interrupted mid-flight: do not count it, so a
                # resume replays it instead of silently skipping it.
                world.round -= 1
                print(f"\n[hard stop] round {world.round + 1} was not completed; "
                      "it will replay on resume")
                raise
            save_world(world)
            if _stop["flag"]:
                _stop["flag"] = False
                if not pause(world):
                    break
    except KeyboardInterrupt:
        print("\n[hard stop]")
        print("[hard stop] the current round was not counted and is replayed on "
              "resume; the lock was released, the world stays saved")
        save_world(world)
    if reports:
        log.summary(reports)
    return 0


if __name__ == "__main__":
    sys.exit(main())
