"""One round: shuffled order, per-agent hard timer, handoff, logging."""
from __future__ import annotations

import random
import time
from dataclasses import dataclass

import gov
from core import TurnClock, TurnResult, WorldState


@dataclass
class RoundReport:
    round_n: int
    pool_s: float
    wall_s: float
    results: list[TurnResult]

    @property
    def saved_s(self) -> float:
        return max(0.0, self.pool_s - self.wall_s)


def run_round(world: WorldState, agents: list, cfg: dict, log,
              state_dir="state") -> RoundReport:
    alive = agents  # filtering by status comes later, with lifecycle
    n = len(alive)
    budget_cfg = cfg.get("budget") or {}
    pool = float(budget_cfg["total_pool_s"])
    mrot = float(budget_cfg.get("mrot_s", gov.DEFAULT_MROT_S))
    # GOV: budgets come from the previous round's votes; equal split otherwise.
    budgets = gov.allocate(state_dir, world.round, [a.name for a in alive],
                           pool, mrot)
    if not budgets:
        budgets = {a.name: pool / n for a in alive}
    pool = round(sum(budgets.values()), 3)
    each = pool / n

    # Deterministic per-round shuffle: same seed + round -> same order.
    rng = random.Random(int(cfg["seed"]) + world.round)
    order = alive[:]
    rng.shuffle(order)

    log.round_start(world.round, pool, each, [a.name for a in order])
    t0 = time.monotonic()
    results: list[TurnResult] = []

    for agent in order:
        agent_budget = float(budgets.get(agent.name, each))
        clock = TurnClock(agent_budget)
        log.turn_start(agent.name, getattr(agent, "behavior", "?"), agent_budget)
        try:
            res = agent.take_turn(clock, world.round, log)
        except Exception as exc:                      # agent crashed
            res = TurnResult(agent.name, agent_budget, clock.elapsed(), "error",
                             note=f"{type(exc).__name__}: {exc}")
        results.append(res)
        log.turn_end(res)
        # Handoff is implicit: next iteration starts a fresh clock.

    wall = time.monotonic() - t0
    log.round_end(world.round, wall, pool, results)
    return RoundReport(world.round, pool, wall, results)