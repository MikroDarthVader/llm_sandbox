"""GOV: time-budget voting and proposals, stored on the host.

Two mechanisms live here:
  * budget voting - every agent may give its share of the distributable pool
    D = TOTAL - N*MROT to other agents; votes decide the NEXT round's budgets;
  * proposals - spawn / archive / to-admin, closed by quorum + strict majority
    `PROPOSAL_WINDOW` rounds after creation and applied at the start of the
    following round.

Everything is wall-clock seconds and plain JSON under <state_dir>/gov.json; no
container, no model, no network. Agent-visible contract: docs/design.md IV-VI.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import stateio

STATE_NAME = "gov.json"
PROPOSAL_WINDOW = 10          # created on N, closes on N+10, applied on N+11
DEFAULT_TOTAL_POOL_S = 300.0
DEFAULT_MROT_S = 20.0
ADMIN_INBOX = Path("admin") / "inbox.jsonl"

TOOL_NAMES = ("vote_budget", "get_budget_votes", "propose_spawn",
              "propose_archive", "propose_to_admin", "list_proposals",
              "read_proposal", "vote_proposal")

TOOLS_SCHEMA = [
    {"type": "function", "function": {
        "name": "vote_budget",
        "description": "Give your share of the round's distributable time to "
                       "other living agents. You cannot vote for yourself and "
                       "cannot change the vote; it decides the next round's "
                       "budgets. An unused vote is spread over everyone.",
        "parameters": {"type": "object", "properties": {
            "names": {"type": "array", "items": {"type": "string"},
                      "description": "agent names from list_agents"}},
            "required": ["names"]}}},
    {"type": "function", "function": {
        "name": "get_budget_votes",
        "description": "Current percentages of the distributable pool per agent "
                       "and your own vote.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "propose_spawn",
        "description": "Propose adding a new agent with a sponsor prompt. "
                       "The proposal is voted on by the others; its id is "
                       "returned together with the round it closes.",
        "parameters": {"type": "object", "properties": {
            "prompt_extra": {"type": "string",
                             "description": "text for the new agent's prompt"}},
            "required": ["prompt_extra"]}}},
    {"type": "function", "function": {
        "name": "propose_archive",
        "description": "Propose making another agent terminating (grace period "
                       "first). The reason is shown to voters.",
        "parameters": {"type": "object", "properties": {
            "target_name": {"type": "string"},
            "reason": {"type": "string"}},
            "required": ["target_name", "reason"]}}},
    {"type": "function", "function": {
        "name": "propose_to_admin",
        "description": "Propose a collective message to the user/admin. "
                       "Limited to 500 tokens.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string"}},
            "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "list_proposals",
        "description": "Open proposals with their authors and vote counts.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "read_proposal",
        "description": "One proposal: params, anonymous vote counts, status and "
                       "the closing round.",
        "parameters": {"type": "object", "properties": {
            "proposal_id": {"type": "integer"}},
            "required": ["proposal_id"]}}},
    {"type": "function", "function": {
        "name": "vote_proposal",
        "description": "Vote yes or no on an open proposal. One vote per "
                       "proposal, cannot be changed.",
        "parameters": {"type": "object", "properties": {
            "proposal_id": {"type": "integer"},
            "decision": {"type": "string", "enum": ["yes", "no"]}},
            "required": ["proposal_id", "decision"]}}},
]

_VALID_KINDS = {"spawn", "archive", "admin"}
_ALIVE = ("active", "terminating")


# --------------------------------------------------------------------------- #
# State file
# --------------------------------------------------------------------------- #

def _path(state_dir) -> Path:
    return stateio.state_path(state_dir, STATE_NAME)


def _default() -> dict:
    return {"budget_votes": {}, "proposals": [], "next_proposal_id": 1,
            "deliveries": [], "events": {}, "spawn_queue": []}


def _load(state_dir) -> dict:
    data = _default()
    loaded = stateio.read_json(_path(state_dir), None)
    if isinstance(loaded, dict):
        data.update(loaded)
    return data


def _save(state_dir, data: dict) -> None:
    stateio.write_json_atomic(_path(state_dir), data, indent=1)


def _window(cfg: dict | None) -> int:
    gov_cfg = (cfg or {}).get("gov") or {}
    try:
        return max(0, int(gov_cfg.get("proposal_window_rounds", PROPOSAL_WINDOW)))
    except (TypeError, ValueError):
        return PROPOSAL_WINDOW


# --------------------------------------------------------------------------- #
# Budget voting
# --------------------------------------------------------------------------- #

def _split_share(votes: dict, alive: list[str], distributable: float) -> dict:
    """Seconds of D per name. Abstainers smear their share over everyone."""
    count = len(alive)
    alloc = {name: 0.0 for name in alive}
    if count == 0:
        return alloc
    share = distributable / count
    alive_set = set(alive)
    for agent in alive:
        chosen = [name for name in (votes.get(agent) or [])
                  if name in alive_set and name != agent]
        targets = chosen or list(alive)     # abstain -> everyone, self included
        part = share / len(targets)
        for name in targets:
            alloc[name] += part
    return alloc


def _budget_numbers(votes: dict, alive: list[str], total_pool_s: float,
                    mrot_s: float) -> tuple[dict, dict, bool]:
    """(budgets, percentages of D, equal_split?) for one set of votes."""
    count = len(alive)
    if count == 0:
        return {}, {}, False
    distributable = total_pool_s - count * mrot_s
    if distributable <= 0:                  # degenerate config: keep the world running
        each = total_pool_s / count
        return ({name: round(each, 3) for name in alive},
                {name: round(100.0 / count, 1) for name in alive}, True)
    alloc = _split_share(votes, alive, distributable)
    budgets = {name: round(mrot_s + alloc[name], 3) for name in alive}
    aspects = {name: round(alloc[name] / distributable * 100.0, 1)
               for name in alive}
    # Rounding drift: keep the published percentages summing to exactly 100.
    drift = round(100.0 - sum(aspects.values()), 1)
    if abs(drift) >= 0.05 and alive:
        top = max(alive, key=lambda name: aspects[name])
        aspects[top] = round(aspects[top] + drift, 1)
    return budgets, aspects, False


def vote_budget(state_dir, agent, round_n, names, alive_names,
                total_pool_s=DEFAULT_TOTAL_POOL_S, mrot_s=DEFAULT_MROT_S) -> dict:
    if not isinstance(names, list):
        return stateio.error("names must be a list of agents")
    cleaned: list[str] = []
    for raw in names:
        name = str(raw).strip()
        if not name:
            return stateio.error("empty agent name")
        if name == agent:
            return stateio.error("self in names")
        if name in cleaned:
            return stateio.error(f"duplicate: {name}")
        cleaned.append(name)
    if not cleaned:
        return stateio.error("no recipients")
    alive = list(alive_names or [])
    for name in cleaned:
        if name not in alive:
            return stateio.error(f"unknown agent: {name}")
    data = _load(state_dir)
    key = str(int(round_n))
    round_votes = data.setdefault("budget_votes", {}).setdefault(key, {})
    if agent in round_votes:
        return stateio.error("already voted")
    round_votes[agent] = cleaned
    _save(state_dir, data)
    return {"ok": True}


def get_budget_votes(state_dir, agent, round_n, alive_names,
                     total_pool_s=DEFAULT_TOTAL_POOL_S,
                     mrot_s=DEFAULT_MROT_S) -> dict:
    data = _load(state_dir)
    votes = data.get("budget_votes", {}).get(str(int(round_n)), {}) or {}
    alive = list(alive_names or [])
    _, aspects, degenerate = _budget_numbers(votes, alive, total_pool_s, mrot_s)
    return {"percentages": aspects, "your_vote": votes.get(agent),
            "equal_split": bool(alive) and (not votes or degenerate)}


def allocate(state_dir, round_n, alive_names, total_pool_s=DEFAULT_TOTAL_POOL_S,
             mrot_s=DEFAULT_MROT_S) -> dict:
    """Budgets for round_n from the votes cast in round_n-1."""
    data = _load(state_dir)
    votes = data.get("budget_votes", {}).get(str(int(round_n) - 1), {}) or {}
    alive = list(alive_names or [])
    if not alive:
        return {}
    if not votes:
        each = total_pool_s / len(alive)
        return {name: round(each, 3) for name in alive}
    budgets, _, _ = _budget_numbers(votes, alive, total_pool_s, mrot_s)
    return budgets


# --------------------------------------------------------------------------- #
# Proposals
# --------------------------------------------------------------------------- #

def _spawn_allowed(total_pool_s: float, mrot_s: float, n_alive: int) -> bool:
    return total_pool_s / (n_alive + 1) >= mrot_s


def _find(data: dict, proposal_id) -> dict | None:
    for proposal in data.get("proposals", []):
        if int(proposal["id"]) == int(proposal_id):
            return proposal
    return None


def _counts(proposal: dict) -> tuple[int, int]:
    votes = proposal.get("votes") or {}
    yes = sum(1 for decision in votes.values() if decision == "yes")
    no = sum(1 for decision in votes.values() if decision == "no")
    return yes, no


def _create(state_dir, proposer, kind, params, round_n, window) -> dict:
    if kind not in _VALID_KINDS:
        return stateio.error(f"unknown proposal type: {kind}")
    data = _load(state_dir)
    proposal_id = int(data.get("next_proposal_id", 1))
    data["next_proposal_id"] = proposal_id + 1
    proposal = {"id": proposal_id, "type": kind, "proposer": proposer,
                "params": params, "created_round": int(round_n),
                "closes_round": int(round_n) + int(window), "status": "open",
                "votes": {proposer: "yes"},        # proposer auto-yes
                "applied_round": None, "outcome": ""}
    data.setdefault("proposals", []).append(proposal)
    _save(state_dir, data)
    return {"proposal_id": proposal_id, "closes_round": proposal["closes_round"]}


def propose_spawn(state_dir, agent, round_n, prompt_extra, alive_names,
                  total_pool_s=DEFAULT_TOTAL_POOL_S, mrot_s=DEFAULT_MROT_S,
                  window=PROPOSAL_WINDOW) -> dict:
    if not _spawn_allowed(total_pool_s, mrot_s, len(list(alive_names or []))):
        return stateio.error("team at max size")
    prompt_extra = "" if prompt_extra is None else str(prompt_extra)
    return _create(state_dir, agent, "spawn", {"prompt_extra": prompt_extra},
                   round_n, window)


def propose_archive(state_dir, agent, round_n, target_name, reason,
                    agent_statuses, window=PROPOSAL_WINDOW) -> dict:
    target_name = "" if target_name is None else str(target_name).strip()
    statuses = dict(agent_statuses or {})
    if target_name not in statuses:
        return stateio.error(f"unknown agent: {target_name}")
    if target_name == agent:
        return stateio.error("self-archive not allowed")
    if statuses[target_name] == "terminating":
        return stateio.error("target already terminating")
    return _create(state_dir, agent, "archive",
                   {"target_name": target_name,
                    "reason": "" if reason is None else str(reason)},
                   round_n, window)


def propose_to_admin(state_dir, agent, round_n, text,
                     window=PROPOSAL_WINDOW) -> dict:
    text = "" if text is None else str(text)
    if not text.strip():
        return stateio.error("empty text")
    if len(text) > 2000:                       # ~500 tokens
        return stateio.error("text exceeds 500 tokens")
    return _create(state_dir, agent, "admin", {"text": text}, round_n, window)


def list_proposals(state_dir) -> dict:
    data = _load(state_dir)
    proposals = []
    for proposal in data.get("proposals", []):
        if proposal.get("status") != "open":
            continue
        yes, no = _counts(proposal)
        params = proposal.get("params") or {}
        preview = (params.get("prompt_extra") or params.get("reason")
                   or params.get("text") or params.get("target_name") or "")
        proposals.append({"id": proposal["id"], "type": proposal["type"],
                          "proposer": proposal["proposer"],
                          "preview": stateio.preview(preview),
                          "yes": yes, "no": no,
                          "closes_round": proposal["closes_round"]})
    proposals.sort(key=lambda item: item["id"])
    return {"proposals": proposals}


def read_proposal(state_dir, proposal_id) -> dict:
    chosen, problem = stateio.as_int(proposal_id, "proposal_id")
    if problem:
        return stateio.error(problem)
    data = _load(state_dir)
    proposal = _find(data, chosen)
    if proposal is None:
        return stateio.error("unknown proposal")
    yes, no = _counts(proposal)
    return {"id": proposal["id"], "type": proposal["type"],
            "proposer": proposal["proposer"], "params": proposal.get("params", {}),
            "yes": yes, "no": no, "votes": {"yes": yes, "no": no},
            "closes_round": proposal["closes_round"],
            "status": proposal.get("status", "open")}


def vote_proposal(state_dir, agent, proposal_id, decision) -> dict:
    chosen, problem = stateio.as_int(proposal_id, "proposal_id")
    if problem:
        return stateio.error(problem)
    decision = str(decision or "").strip().lower()
    if decision not in ("yes", "no"):
        return stateio.error("decision must be yes or no")
    data = _load(state_dir)
    proposal = _find(data, chosen)
    if proposal is None:
        return stateio.error("unknown proposal")
    if proposal.get("status") != "open":
        return stateio.error("closed")
    votes = proposal.setdefault("votes", {})
    if agent in votes:
        return stateio.error("already voted")
    votes[agent] = decision
    _save(state_dir, data)
    return {"ok": True}


# --------------------------------------------------------------------------- #
# Round hooks
# --------------------------------------------------------------------------- #

def _deliver(data: dict, agent: str, round_n: int, text: str) -> None:
    data.setdefault("deliveries", []).append(
        {"agent": agent, "round": int(round_n), "text": text})


def _result_text(proposal: dict, recipient: str, result: str) -> str:
    yes, no = _counts(proposal)
    if recipient == proposal["proposer"]:
        head = f"Your proposal {proposal['id']} ({proposal['type']})"
    else:
        head = (f"Proposal {proposal['id']} "
                f"(you voted {proposal['votes'].get(recipient, '?')})")
    return f"{head}: {result} (yes={yes}, no={no})"


def close_round(state_dir, alive_names, round_n) -> list[str]:
    """Close proposals whose window expired; deliver anonymous results."""
    data = _load(state_dir)
    alive = list(alive_names or [])
    summaries: list[str] = []
    changed = False
    for proposal in data.get("proposals", []):
        if proposal.get("status") != "open":
            continue
        if int(proposal["closes_round"]) > int(round_n):
            continue
        votes = proposal.get("votes") or {}
        proposer = proposal["proposer"]
        non_proposer_alive = [name for name in alive if name != proposer]
        quorum = math.ceil(len(non_proposer_alive) / 3)
        participant_others = sum(
            1 for name in votes
            if name != proposer and name in non_proposer_alive)
        yes_others = sum(1 for name, decision in votes.items()
                         if name != proposer and name in non_proposer_alive
                         and decision == "yes")
        no_others = sum(1 for name, decision in votes.items()
                        if name != proposer and name in non_proposer_alive
                        and decision == "no")
        passed = (True if not non_proposer_alive          # dictatorship of one
                  else participant_others >= quorum and yes_others > no_others)
        proposal["status"] = "passed" if passed else "rejected"
        result = "PASSED" if passed else "REJECTED"
        recipients = {proposer, *votes.keys()}
        for recipient in recipients:
            _deliver(data, recipient, int(round_n) + 1,
                     _result_text(proposal, recipient, result))
        yes, no = _counts(proposal)
        summaries.append(f"proposal {proposal['id']} ({proposal['type']}) "
                         f"closed: {result} (yes={yes}, no={no})")
        changed = True
    if changed:
        _save(state_dir, data)
    return summaries


def begin_round(state_dir, world, round_n, cfg: dict | None = None) -> list[str]:
    """Phase 0: apply passed proposals, deliver pending results to this round."""
    cfg = cfg or {}
    budget = cfg.get("budget") or {}
    total = float(budget.get("total_pool_s", DEFAULT_TOTAL_POOL_S))
    mrot = float(budget.get("mrot_s", DEFAULT_MROT_S))
    data = _load(state_dir)
    outcomes: list[str] = []
    # Simultaneous proposals on one target: bigger margin first, then older,
    # then id - the later ones then fail with "target already terminating".
    passed = [proposal for proposal in data.get("proposals", [])
              if proposal.get("status") == "passed"
              and proposal.get("applied_round") is None]
    passed.sort(key=lambda proposal: (-(_counts(proposal)[0] - _counts(proposal)[1]),
                                      proposal.get("created_round", 0),
                                      proposal["id"]))
    for proposal in passed:
        outcome = _apply(state_dir, data, proposal, world, round_n, total, mrot)
        proposal["applied_round"] = int(round_n)
        proposal["outcome"] = outcome
        for recipient in {proposal["proposer"], *proposal["votes"].keys()}:
            _deliver(data, recipient, int(round_n),
                     f"Proposal {proposal['id']} ({proposal['type']}) applied: "
                     f"{outcome}")
        outcomes.append(f"proposal {proposal['id']} ({proposal['type']}): "
                        f"{outcome}")
    # Deliver everything due this round and keep events bounded.
    current = data.setdefault("events", {}).setdefault(str(int(round_n)), {})
    due = [item for item in data.get("deliveries", [])
           if int(item.get("round", 0)) <= int(round_n)]
    data["deliveries"] = [item for item in data.get("deliveries", [])
                          if int(item.get("round", 0)) > int(round_n)]
    for item in due:
        current.setdefault(item["agent"], []).append(item["text"])
    for key in list(data.get("events", {})):
        try:
            if int(key) < int(round_n) - 1:      # keep the previous round too
                data["events"].pop(key, None)
        except (TypeError, ValueError):
            data["events"].pop(key, None)
    _save(state_dir, data)
    return outcomes


def _apply(state_dir, data: dict, proposal: dict, world, round_n: int,
           total_pool_s: float, mrot_s: float) -> str:
    kind = proposal["type"]
    params = proposal.get("params") or {}
    alive = [state for state in world.agents if state.status in _ALIVE]
    if kind == "spawn":
        if not _spawn_allowed(total_pool_s, mrot_s, len(alive)):
            return "not applied: team at max size"
        data.setdefault("spawn_queue", []).append(
            {"proposal_id": proposal["id"], "round": int(round_n),
             "prompt_extra": params.get("prompt_extra", "")})
        return "spawn approved (queued; agent creation arrives with LIFE)"
    if kind == "archive":
        target_name = params.get("target_name", "")
        target = next((state for state in world.agents
                       if state.name == target_name), None)
        if target is None:
            return f"not applied: unknown agent {target_name}"
        if target.status == "terminating":
            return "not applied: target already terminating"
        target.status = "terminating"
        return f"{target_name} is now terminating"
    if kind == "admin":
        inbox = Path(state_dir) / ADMIN_INBOX
        inbox.parent.mkdir(parents=True, exist_ok=True)
        with inbox.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"round": int(round_n),
                                     "proposal_id": proposal["id"],
                                     "proposer": proposal["proposer"],
                                     "text": params.get("text", "")},
                                    ensure_ascii=False) + "\n")
        return "delivered to the admin"
    return "not applied: unknown proposal type"


def apply_phase(world, state_dir, cfg: dict | None = None) -> list[str]:
    """Standard round hook: the apply phase of the current round."""
    return begin_round(state_dir, world, world.round, cfg)


def close_phase(world, state_dir, cfg: dict | None = None) -> list[str]:
    """Standard round hook: close proposals after the work phase."""
    return close_round(state_dir, [agent.name for agent in world.agents],
                       world.round)


# --------------------------------------------------------------------------- #
# System-message rendering
# --------------------------------------------------------------------------- #

def events_for(state_dir, agent, round_n) -> list[str]:
    data = _load(state_dir)
    events = data.get("events", {}).get(str(int(round_n)), {}) or {}
    return list(events.get(agent, []))


def render_events(state_dir, agent, round_n) -> str:
    items = events_for(state_dir, agent, round_n)
    if not items:
        return ""
    return "Events since your last turn:\n" + "\n".join(f"- {item}"
                                                        for item in items)


def render_open_proposals(state_dir) -> str:
    proposals = list_proposals(state_dir)["proposals"]
    if not proposals:
        return ""
    lines = ["Open proposals:"]
    for proposal in proposals:
        lines.append(f"- p{proposal['id']}: {proposal['type']} by "
                     f"{proposal['proposer']} — {proposal['preview']} — "
                     f"yes={proposal['yes']}, no={proposal['no']}, "
                     f"closes round {proposal['closes_round']}")
    return "\n".join(lines)


def render_section(state_dir, agent, round_n=0, cfg=None) -> str:
    """Context-section hook: this round's events and the open proposals."""
    blocks = (render_events(state_dir, agent, round_n),
              render_open_proposals(state_dir))
    return "\n\n".join(block for block in blocks if block)


# --------------------------------------------------------------------------- #
# Tool dispatcher
# --------------------------------------------------------------------------- #

def apply(state_dir, agent, op, args, *, round_n=0, known_agents=None,
          agent_states=None, cfg=None, clock=None) -> dict:
    """Tool dispatcher; the extra keyword arguments are the subsystem protocol."""
    cfg = cfg or {}
    budget = cfg.get("budget") or {}
    total = float(budget.get("total_pool_s", DEFAULT_TOTAL_POOL_S))
    mrot = float(budget.get("mrot_s", DEFAULT_MROT_S))
    statuses = {state.name: state.status for state in (agent_states or [])}
    if not statuses:
        statuses = {name: "active" for name in (known_agents or [])}
    alive = [name for name, status in statuses.items() if status in _ALIVE]
    window = _window(cfg)
    args = args or {}

    if op == "vote_budget":
        return vote_budget(state_dir, agent, round_n, args.get("names"), alive,
                           total, mrot)
    if op == "get_budget_votes":
        return get_budget_votes(state_dir, agent, round_n, alive, total, mrot)
    if op == "propose_spawn":
        return propose_spawn(state_dir, agent, round_n, args.get("prompt_extra"),
                             alive, total, mrot, window)
    if op == "propose_archive":
        return propose_archive(state_dir, agent, round_n, args.get("target_name"),
                               args.get("reason"), statuses, window)
    if op == "propose_to_admin":
        return propose_to_admin(state_dir, agent, round_n, args.get("text"),
                                window)
    if op == "list_proposals":
        return list_proposals(state_dir)
    if op == "read_proposal":
        return read_proposal(state_dir, args.get("proposal_id"))
    if op == "vote_proposal":
        return vote_proposal(state_dir, agent, args.get("proposal_id"),
                             args.get("decision"))
    return stateio.error(f"unknown gov op: {op}")
