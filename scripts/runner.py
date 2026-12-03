"""Entry point: world persistence, round loop, console+jsonl logging, pause/broadcast."""
from __future__ import annotations

import json
import os
import random
import signal
import sys
import time
from dataclasses import asdict, fields
from pathlib import Path

from agents import LLMAgent
from core import AgentState, WorldState
from llm import server_ok
from round import run_round

try:
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
except Exception:                                # noqa: BLE001
    pass

STATE = Path("world_state")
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
    """Console (ASCII) + world_state/logs/log.jsonl mirror. Full generation texts kept."""

    def __init__(self):
        STATE.mkdir(parents=True, exist_ok=True)
        (STATE / "logs").mkdir(parents=True, exist_ok=True)
        self._f = open(STATE / "logs" / "log.jsonl", "a", encoding="utf-8")
        self._buf: dict[str, list[str]] = {}

    @staticmethod
    def _pause_pending() -> None:
        if _stop["flag"]:
            print(PAUSE_HINT)

    def _j(self, event, **kw):
        self._f.write(json.dumps({"t": round(time.time(), 3), "event": event, **kw},
                                 ensure_ascii=False) + "\n")
        self._f.flush()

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

    def piece(self, name, p):
        print(p, end="", flush=True)
        self._buf.setdefault(name, []).append(p)

    def generation(self, name, st):
        ttft = f"{st['ttft_s']:.2f}s" if st["ttft_s"] is not None else "-"
        think = f", think {st['reasoning']}" if st.get("reasoning") else ""
        print(f"\n      [gen: {st['tokens']} tok{think}, ttft {ttft}"
              f"{' , ABORTED' if st['aborted'] else ''}]")
        self._j("gen", agent=name, text="".join(self._buf.pop(name, [])),
                tokens=st["tokens"], reasoning=st.get("reasoning", 0),
                ttft_s=st["ttft_s"], aborted=st["aborted"], finish=st.get("finish"))

    def tool(self, name, tool, args, res):
        cmd = str(args.get("command", args))[:80]
        if tool.startswith("memory_"):
            info = res.get("error") or f"ok usage={res.get('usage_pct')}%"
            print(f"\n      [tool {tool}: {cmd} -> {info}]")
        else:
            out = str(res.get("output", res.get("error", "")))[:80].replace("\n", " ")
            print(f"\n      [tool {tool}: {cmd} -> exit={res.get('exit_code')} out={out!r}]")
        self._j("tool", agent=name, tool=tool, args=args, res=res)

    def turn_end(self, r):
        tag = "done" if r.ended_by == "done" else r.ended_by.upper()
        line = (f"  - {r.agent}: {tag} | {r.elapsed_s:.2f}s used "
                f"| {r.unused_s:.2f}s unused | {r.actions} actions")
        if r.note:
            line += f" | {r.note}"
        print(line)
        self._j("turn", agent=r.agent, budget_s=r.budget_s, elapsed_s=r.elapsed_s,
                ended_by=r.ended_by, actions=r.actions, note=r.note)
        self._pause_pending()

    def round_end(self, n, wall, pool, results):
        print(f"\n=== ROUND {n} END === wall {wall:.2f}s of {pool:.2f}s "
              f"| {max(0.0, pool - wall):.2f}s saved")
        self._j("round_end", round=n, wall_s=wall, pool_s=pool)
        self._pause_pending()

    def summary(self, reports):
        wall = sum(r.wall_s for r in reports)
        pool = sum(r.pool_s for r in reports)
        saved = pool - wall
        share = f" ({100 * saved / pool:.0f}%)" if pool else ""
        print(f"\n=== SUMMARY === {len(reports)} rounds | wall {wall:.2f}s "
              f"of {pool:.2f}s | {saved:.2f}s saved{share}")
        per: dict[str, dict] = {}
        for rep in reports:
            for r in rep.results:
                s = per.setdefault(r.agent, dict(actions=0, used=0.0,
                                                 unused=0.0, timeouts=0))
                s["actions"] += r.actions
                s["used"] += r.elapsed_s
                s["unused"] += r.unused_s
                s["timeouts"] += (r.ended_by == "timeout")
        for name, s in per.items():
            print(f"    {name:<10} {s['actions']:>4} actions | "
                  f"{s['used']:>7.2f}s used | {s['unused']:>7.2f}s unused | "
                  f"{s['timeouts']} timeouts")


def _agent_state(data: dict) -> AgentState:
    """Tolerant world.json reader: old/extra keys (for example `behavior`) are ignored."""
    known = {field.name for field in fields(AgentState)}
    return AgentState(**{key: value for key, value in data.items() if key in known})


def load_world(cfg) -> WorldState:
    path = STATE / "world.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            world = WorldState(round=int(data["round"]),
                               agents=[_agent_state(a) for a in data["agents"]])
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            sys.exit(f"error: world_state/world.json is unreadable ({exc}); "
                     "fix it or remove it to start from cfg.json")
        print(f"[resume] world.json found: continuing after round {world.round}")
        return world
    return WorldState(round=0, agents=[AgentState(name=a["name"])
                                       for a in cfg["agents"]])


def save_world(world):
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = STATE / "world.json.tmp"
    tmp.write_text(json.dumps({"round": world.round,
                               "agents": [asdict(a) for a in world.agents]},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE / "world.json")


def load_broadcast(round_n):
    path = STATE / "admin" / "broadcast.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[warn] broadcast.json unreadable ({exc}); ignoring it")
            return ""
        if data.get("for_round") == round_n:
            return data.get("text", "")
    return ""


def save_broadcast(text, round_n):
    path = STATE / "admin" / "broadcast.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"for_round": round_n, "text": text},
                              ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def pause(world):
    """False = save & quit. Typed text becomes next round's broadcast."""
    print(f"\n--- pause after round {world.round} (world saved) ---")
    print("  Enter = continue; 'exit' = quit; any other text = message to all "
          "agents in the next round")
    print("  Ctrl+C now = save and quit (the world stays saved)")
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


def _env_port() -> int | None:
    raw = os.environ.get("LLM_SANDBOX_LLM_PORT", "")
    return int(raw) if raw.isdigit() else None


def load_cfg() -> dict:
    """World cfg.json plus the machine part.

    One owner per fact, in this order for the server address:
      1. LLM_SANDBOX_LLM_PORT from the launcher (run.py passes the host setup.json),
      2. setup.json copied into the world (a moved world may carry a stale one),
      3. cfg.json llm.port (project fallback).
    A stale copied snapshot can therefore never override the live host config.
    """
    cfg = json.loads(Path("cfg.json").read_text(encoding="utf-8"))
    llm = cfg.setdefault("llm", {})
    port = _env_port()
    machine_file = Path("setup.json")
    if port is None and machine_file.is_file():
        try:
            machine = json.loads(machine_file.read_text(encoding="utf-8"))
            port = int(machine.get("port") or 0) or None
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(f"[warn] setup.json unreadable ({exc}); using cfg.json llm.port")
    if port is not None:
        llm["port"] = port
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
    client_host, client_port = cfg["llm"]["host"], int(cfg["llm"]["port"])
    if not server_ok(client_host, client_port):
        print(f"error: llama-server is not reachable on {client_host}:{client_port} "
              "- run 'python setup.py' (or run the world through run.py)")
        return 1
    from llm import LLMClient
    client = LLMClient(client_host, client_port)
    container = os.environ.get("CONTAINER_NAME", "")
    agents = [LLMAgent(state, client, cfg, system, task, container)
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
                reports.append(run_round(world, agents, cfg, log))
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
