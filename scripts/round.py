"""One round: shuffled order, per-agent hard timer, handoff, logging."""
from __future__ import annotations

import random
import time
from dataclasses import dataclass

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


def run_round(world: WorldState, agents: list, cfg: dict, log) -> RoundReport:
    alive = agents  # filtering by status comes later, with lifecycle
    n = len(alive)
    pool = float(cfg["budget"]["total_pool_s"])
    if n == 0:
        log.round_start(world.round, pool, 0.0, [])
        return RoundReport(world.round, pool, 0.0, [])
    each = pool / n

    # Deterministic per-round shuffle: same seed + round -> same order.
    rng = random.Random(int(cfg["seed"]) + world.round)
    order = alive[:]
    rng.shuffle(order)

    log.round_start(world.round, pool, each, [a.name for a in order])
    t0 = time.monotonic()
    results: list[TurnResult] = []

    for agent in order:
        clock = TurnClock(each)
        log.turn_start(agent.name, each)
        try:
            res = agent.take_turn(clock, world.round, log)
        except Exception as exc:                      # agent crashed
            res = TurnResult(agent.name, each, clock.elapsed(), "error",
                             note=f"{type(exc).__name__}: {exc}")
        results.append(res)
        log.turn_end(res)
        # Handoff is implicit: next iteration starts a fresh clock.

    wall = time.monotonic() - t0
    log.round_end(world.round, wall, pool, results)
    return RoundReport(world.round, pool, wall, results)