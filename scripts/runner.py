"""Entry point: load config, build world, run rounds, print summary."""
from __future__ import annotations

import json
import random
import sys
from pathlib import Path

from agents import StubAgent
from core import AgentState, WorldState
from round import run_round

# Windows consoles default to cp1251/cp866; force UTF-8 and line buffering.
try:
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
except Exception:
    pass


class ConsoleLogger:
    """ASCII only -- survives any terminal codepage."""

    def round_start(self, n, pool, each, order):
        print(f"\n=== ROUND {n} === pool {pool:.2f}s | {len(order)} agents "
              f"| {each:.2f}s each")
        print(f"    order: {' -> '.join(order)}")

    def turn_start(self, name, behavior, budget):
        print(f"\n  > {name} ({behavior}) budget {budget:.2f}s")

    def action(self, name, i, dt, cut=False):
        print(f"      action {i}: {dt:.2f}s{'  [CUT]' if cut else ''}")

    def turn_end(self, r):
        tag = "done" if r.ended_by == "done" else r.ended_by.upper()
        line = (f"  - {r.agent}: {tag} | {r.elapsed_s:.2f}s used "
                f"| {r.unused_s:.2f}s unused | {r.actions} actions")
        if r.note:
            line += f" | {r.note}"
        print(line)

    def round_end(self, n, wall, pool, results):
        print(f"\n=== ROUND {n} END === wall {wall:.2f}s of {pool:.2f}s "
              f"| {max(0.0, pool - wall):.2f}s saved")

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

    def piece(self, name, p):
        print(p, end="", flush=True)

    def generation(self, name, st):
        ttft = f"{st['ttft_s']:.2f}s" if st["ttft_s"] is not None else "-"
        think = f", think {st['reasoning']}" if st.get("reasoning") else ""
        print(f"\n      [gen: {st['tokens']} tok{think}, ttft {ttft}"
              f"{' , ABORTED' if st['aborted'] else ''}]")

    def tool(self, name, tool, args, res):
        cmd = str(args.get("command", args))[:80]
        out = str(res.get("output", res.get("error", "")))[:80].replace("\n", " ")
        print(f"\n      [tool {tool}: {cmd} -> exit={res.get('exit_code')} out={out!r}]")


def main():
    cfg = json.loads(Path("cfg.json").read_text(encoding="utf-8"))
    log = ConsoleLogger()

    world = WorldState(round=0,
                       agents=[AgentState(**a) for a in cfg["agents"]])
    if cfg.get("agent_type", "stub") == "llm":
        from llm import LLMClient
        from agents import LLMAgent
        client = LLMClient(cfg["llm"]["host"], int(cfg["llm"]["port"]))
        system = (Path("prompts/base_system.md").read_text(encoding="utf-8")
                  if Path("prompts/base_system.md").is_file()
                  else "You are an agent in a shared sandbox. No tools yet. Be brief.")
        task = (Path("prompts/user_task.md").read_text(encoding="utf-8")
                if Path("prompts/user_task.md").is_file()
                else "Write a 5-10 line plan for an RC circuit simulator in Python.")
        import os
        container = os.environ.get("CONTAINER_NAME", "")
        agents = [LLMAgent(s, client, cfg, system, task, container) for s in world.agents]
    else:
        stub_rng = random.Random(int(cfg["seed"]))
        agents = [StubAgent(s, stub_rng, cfg["stub"]) for s in world.agents]

    reports = []
    try:
        for r in range(1, int(cfg["rounds"]) + 1):
            world.round = r
            reports.append(run_round(world, agents, cfg, log))
    except KeyboardInterrupt:
        print("\n[interrupted]")
    if reports:
        log.summary(reports)


if __name__ == "__main__":
    main()