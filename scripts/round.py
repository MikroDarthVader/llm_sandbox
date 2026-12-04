"""One round = three phases: apply, work, close.

Apply: GOV applies passed proposals, delivers results and (via the previous
round's votes) assigns budgets. Work: agents take turns in a deterministic
shuffled order under hard per-turn clocks. Close: proposals whose window
expired are decided and their results queued for the next round.
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass

import gov
from core import TurnClock, TurnResult, WorldState
from worlds import STATE_DIR


@dataclass
class RoundReport:
    round_n: int
    pool_s: float
    wall_s: float
    results: list[TurnResult]

    @property
    def saved_s(self) -> float:
        return max(0.0, self.pool_s - self.wall_s)


def _log_phase(log, lines) -> None:
    for line in lines:
        log.gov(line)


def _budgets(world: WorldState, agents: list, cfg: dict,
             state_dir: str) -> dict[str, float]:
    """Per-agent budgets: previous round's votes, equal split as fallback."""
    count = len(agents)
    budget_cfg = cfg.get("budget") or {}
    pool = float(budget_cfg["total_pool_s"])
    mrot = float(budget_cfg.get("mrot_s", gov.DEFAULT_MROT_S))
    budgets = gov.allocate(state_dir, world.round,
                           [agent.name for agent in agents], pool, mrot)
    if not budgets:
        budgets = {agent.name: pool / count for agent in agents}
    return {name: float(value) for name, value in budgets.items()}


def _work_phase(world: WorldState, agents: list, budgets: dict[str, float],
                cfg: dict, log) -> list[TurnResult]:
    """Agents act one after another; every turn has its own hard clock."""
    rng = random.Random(int(cfg["seed"]) + world.round)
    order = list(agents)
    rng.shuffle(order)
    results: list[TurnResult] = []
    for agent in order:
        budget = float(budgets.get(agent.name, 0.0))
        clock = TurnClock(budget)
        log.turn_start(agent.name, budget)
        try:
            result = agent.take_turn(clock, world.round, log)
        except Exception as exc:                    # an agent must not break the round
            result = TurnResult(agent.name, budget, clock.elapsed(), "error",
                                note=f"{type(exc).__name__}: {exc}")
        results.append(result)
        log.turn_end(result)
    return results


def run_round(world: WorldState, agents: list, cfg: dict, log,
              state_dir=STATE_DIR) -> RoundReport:
    """Run the full apply -> work -> close cycle for the current world round."""
    pool = float((cfg.get("budget") or {})["total_pool_s"])
    count = len(agents)
    if count == 0:
        log.round_start(world.round, pool, 0.0, [])
        return RoundReport(world.round, pool, 0.0, [])

    _log_phase(log, gov.apply_phase(world, state_dir, cfg))
    budgets = _budgets(world, agents, cfg, state_dir)
    pool = round(sum(budgets.values()), 3)
    each = pool / count

    rng = random.Random(int(cfg["seed"]) + world.round)
    order = list(agents)
    rng.shuffle(order)
    log.round_start(world.round, pool, each, [agent.name for agent in order])

    started = time.monotonic()
    results = _work_phase(world, agents, budgets, cfg, log)
    _log_phase(log, gov.close_phase(world, state_dir, cfg))
    wall = time.monotonic() - started
    log.round_end(world.round, wall, pool, results)
    return RoundReport(world.round, pool, wall, results)
