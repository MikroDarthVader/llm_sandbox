"""Entry point: world persistence, round loop, console+jsonl logging, pause/broadcast."""
from __future__ import annotations

import json
import signal
import sys
import time
from dataclasses import asdict, fields
from pathlib import Path

from core import AgentState, WorldState
from round import run_round

try:
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
except Exception:
    pass

STATE = Path("state")
_stop = {"flag": False}


def _sigint(sig, frm):
    if _stop["flag"]:
        raise KeyboardInterrupt          # second Ctrl+C = hard exit
    _stop["flag"] = True
    print("\n[stop requested: finishing current round, then pause]")


class Logger:
    """Console (ASCII) + state/log.jsonl mirror. Full generation texts kept."""

    def __init__(self):
        STATE.mkdir(exist_ok=True)
        self._f = open(STATE / "log.jsonl", "a", encoding="utf-8")
        self._buf = {}

    def _j(self, event, **kw):
        self._f.write(json.dumps({"t": round(time.time(), 3), "event": event, **kw},
                                 ensure_ascii=False) + "\n")
        self._f.flush()

    def round_start(self, n, pool, each, order):
        print(f"\n=== ROUND {n} === pool {pool:.2f}s | {len(order)} agents "
              f"| {each:.2f}s each")
        print(f"    order: {' -> '.join(order)}")
        self._j("round_start", round=n, pool_s=pool, each_s=each, order=order)

    def turn_start(self, name, behavior, budget):
        print(f"\n  > {name} ({behavior}) budget {budget:.2f}s")

    def action(self, name, i, dt, cut=False):
        print(f"      action {i}: {dt:.2f}s{'  [CUT]' if cut else ''}")

    def piece(self, name, p):
        print(p, end="", flush=True)
        self._buf.setdefault(name, []).append(p)

    def reasoning(self, name, text):
        """Hidden thinking is its own event: it stays in the turn context, but
        must not be mixed into the visible `gen` text."""
        self._j("reasoning", agent=name, text=text)

    def generation(self, name, st):
        ttft = f"{st['ttft_s']:.2f}s" if st["ttft_s"] is not None else "-"
        think = f", think {st['reasoning']}" if st.get("reasoning") else ""
        print(f"\n      [gen: {st['tokens']} tok{think}, ttft {ttft}"
              f"{' , ABORTED' if st['aborted'] else ''}]")
        self._j("gen", agent=name, text="".join(self._buf.pop(name, [])),
                tokens=st["tokens"], reasoning=st.get("reasoning", 0),
                ttft_s=st["ttft_s"], aborted=st["aborted"], finish=st.get("finish"))
        if st.get("reasoning_text"):
            self.reasoning(name, st["reasoning_text"])

    def tool(self, name, tool, args, res):
        cmd = str(args.get("command", args))[:80]
        if tool.startswith("memory_"):
            info = res.get("error") or f"ok usage={res.get('usage_pct')}%"
            print(f"\n      [tool {tool}: {cmd} -> {info}]")
        else:
            out = str(res.get("output", res.get("error", "")))[:80].replace("\n", " ")
            print(f"\n      [tool {tool}: {cmd} -> exit={res.get('exit_code')} out={out!r}]")
        self._j("tool", agent=name, tool=tool, args=args, res=res)

    def gov(self, text):
        """Proposal/budget events that are not tied to one agent action."""
        print(f"\n      [gov: {text}]")
        self._j("gov", text=text)

    def turn_end(self, r):
        tag = "done" if r.ended_by == "done" else r.ended_by.upper()
        line = (f"  - {r.agent}: {tag} | {r.elapsed_s:.2f}s used "
                f"| {r.unused_s:.2f}s unused | {r.actions} actions")
        if r.note:
            line += f" | {r.note}"
        print(line)
        self._j("turn", agent=r.agent, budget_s=r.budget_s, elapsed_s=r.elapsed_s,
                ended_by=r.ended_by, actions=r.actions, note=r.note)

    def round_end(self, n, wall, pool, results):
        print(f"\n=== ROUND {n} END === wall {wall:.2f}s of {pool:.2f}s "
              f"| {max(0.0, pool - wall):.2f}s saved")
        self._j("round_end", round=n, wall_s=wall, pool_s=pool)

    def summary(self, reports):
        wall = sum(r.wall_s for r in reports)
        pool = sum(r.pool_s for r in reports)
        print(f"\n=== SUMMARY === {len(reports)} rounds | wall {wall:.2f}s "
              f"of {pool:.2f}s | {pool - wall:.2f}s saved "
              f"({100 * (pool - wall) / pool:.0f}%)")
        per = {}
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


def _agent_state(entry: dict) -> AgentState:
    """Tolerate state written by older versions (extra keys are dropped)."""
    known = {f.name for f in fields(AgentState)}
    return AgentState(**{k: v for k, v in entry.items() if k in known})


def load_world(cfg):
    p = STATE / "world.json"
    if p.is_file():
        d = json.loads(p.read_text(encoding="utf-8"))
        w = WorldState(round=d["round"],
                       agents=[_agent_state(a) for a in d["agents"]])
        print(f"[resume] world.json found: continuing after round {w.round}")
        return w
    return WorldState(round=0, agents=[_agent_state(a) for a in cfg["agents"]])


def save_world(w):
    STATE.mkdir(exist_ok=True)
    tmp = STATE / "world.json.tmp"
    tmp.write_text(json.dumps({"round": w.round,
                               "agents": [asdict(a) for a in w.agents]},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE / "world.json")


def load_broadcast(round_n):
    p = STATE / "admin" / "broadcast.json"
    if p.is_file():
        d = json.loads(p.read_text(encoding="utf-8"))
        if d.get("for_round") == round_n:
            return d.get("text", "")
    return ""


def save_broadcast(text, round_n):
    p = STATE / "admin" / "broadcast.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"for_round": round_n, "text": text},
                            ensure_ascii=False), encoding="utf-8")


def pause(world):
    """False = save & quit. Typed text becomes next round's broadcast."""
    print(f"\n--- pause after round {world.round} (world saved) ---")
    try:
        msg = input("broadcast to agents (Enter=continue, 'exit'=quit): ").strip()
    except EOFError:
        return True
    if msg.lower() == "exit":
        return False
    if msg:
        save_broadcast(msg, world.round + 1)
        print(f"[broadcast saved for round {world.round + 1}]")
    return True


def load_cfg() -> dict:
    """World cfg.json plus the machine part from setup.json.

    setup.json is the single owner of the llama-server address (setup.py writes
    it). cfg.json llm.host/port stays a fallback for worlds copied without it.
    """
    cfg = json.loads(Path("cfg.json").read_text(encoding="utf-8"))
    machine_file = Path("setup.json")
    if machine_file.is_file():
        try:
            machine = json.loads(machine_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[warn] setup.json unreadable ({exc}); using cfg.json llm.*")
            machine = {}
        llm = cfg.setdefault("llm", {})
        if machine.get("port"):
            llm["port"] = int(machine["port"])
        llm["host"] = "127.0.0.1"
        if machine.get("api_key"):
            llm["api_key"] = str(machine["api_key"])
    return cfg


def main():
    cfg = load_cfg()
    log = Logger()
    world = load_world(cfg)
    import gov

    from llm import LLMClient
    from agents import LLMAgent
    client = LLMClient(cfg["llm"]["host"], int(cfg["llm"]["port"]),
                       str(cfg["llm"].get("api_key") or ""))
    system = (Path("prompts/base_system.md").read_text(encoding="utf-8")
              if Path("prompts/base_system.md").is_file()
              else "You are an agent in a shared sandbox. No tools yet. Be brief.")
    task = (Path("prompts/user_task.md").read_text(encoding="utf-8")
            if Path("prompts/user_task.md").is_file()
            else "Write a 5-10 line plan for an RC circuit simulator in Python.")
    import os
    container = os.environ.get("CONTAINER_NAME", "")
    agent_names = [s.name for s in world.agents]
    agents = [LLMAgent(s, client, cfg, system, task, container,
                       agent_names=agent_names,
                       agent_states=world.agents) for s in world.agents]

    signal.signal(signal.SIGINT, _sigint)
    reports = []
    total = int(cfg["rounds"])          # TOTAL target rounds for this world
    try:
        while world.round < total:
            world.round += 1
            # GOV phase 0: apply passed proposals, deliver last round's results.
            for line in gov.begin_round(STATE, world, world.round, cfg):
                log.gov(line)
            bc = load_broadcast(world.round)
            for a in agents:
                a.broadcast = bc        # LLMAgent prepends it to the user message
            if bc:
                print(f"[broadcast for round {world.round}: {bc[:80]!r}]")
            reports.append(run_round(world, agents, cfg, log, state_dir=STATE))
            # GOV close: quorum/majority, anonymous results for the next round.
            for line in gov.close_round(STATE, [a.name for a in world.agents],
                                        world.round):
                log.gov(line)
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