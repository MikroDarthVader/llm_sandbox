"""Offline checks for scripts/gov.py: budget voting, proposals, round hooks.

Covers docs/design.md IV-VI (time budget, single voting rule, proposals)
without Docker, a model server or network. Every test owns a throw-away
directory under the repository; real state/, worlds/ and checkpoints/ are
never touched.

    python tests/test_gov.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import REPO, check, finish, workdir  # noqa: E402  (import path set above)

sys.path.insert(0, str(REPO / "scripts"))

import core                      # noqa: E402
import gov                       # noqa: E402


def load_json(state_dir) -> dict:
    return json.loads((Path(state_dir) / "gov.json").read_text(encoding="utf-8"))


def near(left, right, tol=1e-3) -> bool:
    return abs(float(left) - float(right)) <= tol


def status_map(names) -> dict:
    return {name: "active" for name in names}


def cfg(total=300.0, mrot=20.0, window=10) -> dict:
    return {"budget": {"total_pool_s": total, "mrot_s": mrot},
            "gov": {"proposal_window_rounds": window}}


ALIVE3 = ["Alice", "Bob", "Carol"]


# --------------------------------------------------------------------------- #
# 1. Budget voting: errors, success, one vote per round
# --------------------------------------------------------------------------- #
print("\n-- budget voting --")
vote_dir = workdir()
check("vote_budget: names must be a list",
      gov.vote_budget(str(vote_dir), "Alice", 1, "Bob", ALIVE3)
      == {"error": "names must be a list of agents"})
check("vote_budget: missing names",
      gov.vote_budget(str(vote_dir), "Alice", 1, None, ALIVE3)
      == {"error": "names must be a list of agents"})
check("vote_budget: empty name",
      gov.vote_budget(str(vote_dir), "Alice", 1, [""], ALIVE3)
      == {"error": "empty agent name"})
check("vote_budget: whitespace-only name",
      gov.vote_budget(str(vote_dir), "Alice", 1, ["   "], ALIVE3)
      == {"error": "empty agent name"})
check("vote_budget: self in names",
      gov.vote_budget(str(vote_dir), "Alice", 1, ["Alice"], ALIVE3)
      == {"error": "self in names"})
check("vote_budget: duplicate name",
      gov.vote_budget(str(vote_dir), "Alice", 1, ["Bob", "Bob"], ALIVE3)
      == {"error": "duplicate: Bob"})
check("vote_budget: duplicate after trimming",
      gov.vote_budget(str(vote_dir), "Alice", 1, ["Bob", " Bob "], ALIVE3)
      == {"error": "duplicate: Bob"})
check("vote_budget: empty recipient list",
      gov.vote_budget(str(vote_dir), "Alice", 1, [], ALIVE3)
      == {"error": "no recipients"})
check("vote_budget: unknown recipient",
      gov.vote_budget(str(vote_dir), "Alice", 1, ["Zed"], ALIVE3)
      == {"error": "unknown agent: Zed"})
check("vote_budget: success",
      gov.vote_budget(str(vote_dir), "Alice", 1, ["Bob"], ALIVE3)
      == {"ok": True})
check("vote_budget: one vote per round",
      gov.vote_budget(str(vote_dir), "Alice", 1, ["Carol"], ALIVE3)
      == {"error": "already voted"})
check("vote_budget: a different agent may vote in the same round",
      gov.vote_budget(str(vote_dir), "Bob", 1, ["Carol"], ALIVE3)
      == {"ok": True})
check("vote_budget: the same agent may vote in the next round",
      gov.vote_budget(str(vote_dir), "Alice", 2, ["Carol"], ALIVE3)
      == {"ok": True})

# allocate(round N) must read the votes of round N-1 only.
round2 = gov.allocate(str(vote_dir), 2, ALIVE3, 300, 20)
check("vote_budget: round-2 budgets come from round-1 votes",
      near(round2["Bob"], 133.333) and near(round2["Carol"], 133.333)
      and near(round2["Alice"], 33.333), round2)
round3 = gov.allocate(str(vote_dir), 3, ALIVE3, 300, 20)
check("vote_budget: votes are isolated per round",
      near(round3["Carol"], 166.667) and near(round3["Bob"], 66.667),
      round3)
view1 = gov.get_budget_votes(str(vote_dir), "Alice", 1, ALIVE3)
view2 = gov.get_budget_votes(str(vote_dir), "Alice", 2, ALIVE3)
check("vote_budget: get_budget_votes honours the round number",
      view1["your_vote"] == ["Bob"] and view2["your_vote"] == ["Carol"],
      (view1["your_vote"], view2["your_vote"]))


# --------------------------------------------------------------------------- #
# 2. Budget math: the worked example, targeting, abstention, fallbacks
# --------------------------------------------------------------------------- #
print("\n-- budget math --")
example = workdir()
check("budget example: Alice votes Bob",
      gov.vote_budget(str(example), "Alice", 1, ["Bob"], ALIVE3)
      == {"ok": True})
check("budget example: Bob votes Alice and Carol",
      gov.vote_budget(str(example), "Bob", 1, ["Alice", "Carol"], ALIVE3)
      == {"ok": True})
# Carol abstains. The whole 300 s round budget is split by votes (no MROT base).
view = gov.get_budget_votes(str(example), "Carol", 1, ALIVE3)
percent = view["percentages"]
check("budget example: percentages 27.8 / 44.4 / 27.8",
      abs(percent["Alice"] - 27.8) <= 0.05
      and abs(percent["Bob"] - 44.4) <= 0.05
      and abs(percent["Carol"] - 27.8) <= 0.05, percent)
check("budget example: percentages sum to 100",
      abs(sum(percent.values()) - 100.0) <= 0.2, sum(percent.values()))
budgets = gov.allocate(str(example), 2, ALIVE3, 300, 20)
check("budget example: round-2 budgets 83.333 / 133.333 / 83.333",
      near(budgets["Alice"], 83.333) and near(budgets["Bob"], 133.333)
      and near(budgets["Carol"], 83.333), budgets)
check("budget example: budgets sum to the pool",
      abs(sum(budgets.values()) - 300.0) <= 0.02, sum(budgets.values()))
check("budget example: an abstainer has no recorded vote",
      view["your_vote"] is None, view["your_vote"])
check("budget example: a no-vote round is flagged as a flat split",
      gov.get_budget_votes(str(workdir()), "Alice", 1, ALIVE3)["equal_split"]
      is True)
alice_view = gov.get_budget_votes(str(example), "Alice", 1, ALIVE3)
check("budget example: a voter sees its own vote",
      alice_view["your_vote"] == ["Bob"], alice_view["your_vote"])
check("budget example: a voted round is not a flat split",
      alice_view["equal_split"] is False, alice_view)

one = workdir()
gov.vote_budget(str(one), "Alice", 1, ["Bob"], ALIVE3)
one_budgets = gov.allocate(str(one), 2, ALIVE3, 300, 20)
check("budget: a single target collects the whole share",
      near(one_budgets["Bob"], 166.667)
      and near(one_budgets["Alice"], 66.667)
      and near(one_budgets["Carol"], 66.667), one_budgets)
check("budget: abstainers smear their share over everyone, self included",
      one_budgets["Carol"] > 0.0 and one_budgets["Bob"] > one_budgets["Carol"],
      one_budgets)

several = workdir()
gov.vote_budget(str(several), "Alice", 1, ["Bob", "Carol"], ALIVE3)
several_budgets = gov.allocate(str(several), 2, ALIVE3, 300, 20)
check("budget: a share is split evenly over several names",
      near(several_budgets["Bob"], 116.667)
      and near(several_budgets["Carol"], 116.667)
      and near(several_budgets["Alice"], 66.667), several_budgets)
check("budget: each of several targets gains half the voter share",
      near(several_budgets["Bob"] - several_budgets["Alice"], 50.0)
      and near(several_budgets["Carol"] - several_budgets["Alice"], 50.0),
      several_budgets)

empty = workdir()
empty_budgets = gov.allocate(str(empty), 2, ALIVE3, 300, 20)
check("budget: no votes -> equal split of the pool",
      all(near(empty_budgets[name], 100.0) for name in ALIVE3),
      empty_budgets)
empty_view = gov.get_budget_votes(str(empty), "Alice", 1, ALIVE3)
empty_percent = empty_view["percentages"]
check("budget: no votes -> equal percentages 100/N",
      all(abs(empty_percent[name] - 100.0 / 3) <= 0.2 for name in ALIVE3),
      empty_percent)
check("budget: no votes -> percentages sum to 100",
      abs(sum(empty_percent.values()) - 100.0) <= 0.2,
      sum(empty_percent.values()))
check("get_budget_votes: no votes -> equal_split is True",
      empty_view["equal_split"] is True, empty_view)
check("get_budget_votes: no votes -> your_vote is None",
      empty_view["your_vote"] is None, empty_view['your_vote'])

degenerate = workdir()
gov.vote_budget(str(degenerate), "Alice", 1, ["Bob"], ALIVE3)
degenerate_budgets = gov.allocate(str(degenerate), 2, ALIVE3, 45, 20)
check("budget: a small pool still splits by votes (no MROT base)",
      near(degenerate_budgets["Bob"], 25.0)
      and near(degenerate_budgets["Alice"], 10.0)
      and near(degenerate_budgets["Carol"], 10.0), degenerate_budgets)
check("budget: no negative budgets",
      all(value >= 0.0 for value in degenerate_budgets.values()),
      degenerate_budgets)
check("budget: budgets sum to the total",
      near(sum(degenerate_budgets.values()), 45.0),
      sum(degenerate_budgets.values()))
degenerate_view = gov.get_budget_votes(str(degenerate), "Alice", 1, ALIVE3,
                                       45, 20)
check("get_budget_votes: percentages are of the whole pool",
      abs(degenerate_view["percentages"]["Bob"] - 55.6) <= 0.2
      and abs(degenerate_view["percentages"]["Alice"] - 22.2) <= 0.2,
      degenerate_view["percentages"])
check("get_budget_votes: a voted small pool is not a flat split",
      degenerate_view["equal_split"] is False, degenerate_view)

# A vote cast for a terminating agent must count: terminating agents are alive.
term = workdir()
term_states = [core.AgentState("Alice"),
               core.AgentState("Bob", status="terminating"),
               core.AgentState("Carol")]
term_cfg = cfg()
term_vote = gov.apply(str(term), "Alice", "vote_budget", {"names": ["Bob"]},
                      round_n=1, agent_states=term_states, cfg=term_cfg)
check("budget: voting for a terminating agent is allowed",
      term_vote == {"ok": True}, term_vote)
term_view = gov.apply(str(term), "Bob", "get_budget_votes", {}, round_n=1,
                      agent_states=term_states, cfg=term_cfg)
check("budget: terminating agents appear in the percentages",
      set(term_view["percentages"]) == {"Alice", "Bob", "Carol"},
      term_view["percentages"])
term_budgets = gov.allocate(str(term), 2, ALIVE3, 300, 20)
check("budget: terminating agents get a full budget",
      near(term_budgets["Bob"], 166.667), term_budgets)

# get_budget_votes is the anonymous view: percentages + own vote only.
check("get_budget_votes: only percentages, own vote and the flag",
      set(view) == {"percentages", "your_vote", "equal_split"},
      sorted(view))
check("get_budget_votes: percentages are plain numbers",
      all(isinstance(value, (int, float))
          for value in view["percentages"].values()),
      view["percentages"])


# --------------------------------------------------------------------------- #
# 3. Proposals: creation, ids, auto-yes, reading and listing
# --------------------------------------------------------------------------- #
print("\n-- proposals --")
built = workdir()
spawn = gov.propose_spawn(str(built), "Alice", 2, "Be helpful", ALIVE3,
                          300, 20, window=10)
check("propose_spawn: id and closing round",
      spawn == {"proposal_id": 1, "closes_round": 12}, spawn)
archive = gov.propose_archive(str(built), "Bob", 3, "Carol", "quiet",
                              status_map(ALIVE3), window=5)
check("propose_archive: id and closing round",
      archive == {"proposal_id": 2, "closes_round": 8}, archive)
admin = gov.propose_to_admin(str(built), "Carol", 4, "hello admin", window=10)
check("propose_to_admin: id and closing round",
      admin == {"proposal_id": 3, "closes_round": 14}, admin)

raw = load_json(str(built))
raw_proposals = raw["proposals"]
check("proposals: ids are monotonic from 1",
      [item["id"] for item in raw_proposals] == [1, 2, 3],
      [item["id"] for item in raw_proposals])
check("proposals: types are recorded",
      [item["type"] for item in raw_proposals] == ["spawn", "archive", "admin"],
      [item["type"] for item in raw_proposals])
check("proposals: created_round is recorded",
      [item["created_round"] for item in raw_proposals] == [2, 3, 4],
      [item["created_round"] for item in raw_proposals])
check("proposals: all start open",
      all(item["status"] == "open" for item in raw_proposals),
      [item["status"] for item in raw_proposals])
check("proposals: proposer auto-yes is recorded on creation",
      raw_proposals[0]["votes"] == {"Alice": "yes"}
      and raw_proposals[1]["votes"] == {"Bob": "yes"}
      and raw_proposals[2]["votes"] == {"Carol": "yes"},
      [item["votes"] for item in raw_proposals])
check("proposals: spawn params are recorded",
      raw_proposals[0]["params"] == {"prompt_extra": "Be helpful"},
      raw_proposals[0]["params"])
check("proposals: archive params are recorded",
      raw_proposals[1]["params"] == {"target_name": "Carol",
                                     "reason": "quiet"},
      raw_proposals[1]["params"])
check("proposals: admin params are recorded",
      raw_proposals[2]["params"] == {"text": "hello admin"},
      raw_proposals[2]["params"])

read_spawn = gov.read_proposal(str(built), 1)
check("read_proposal: open proposal shape",
      read_spawn == {"id": 1, "type": "spawn", "proposer": "Alice",
                     "params": {"prompt_extra": "Be helpful"},
                     "yes": 1, "no": 0, "votes": {"yes": 1, "no": 0},
                     "closes_round": 12, "status": "open"}, read_spawn)
check("read_proposal: unknown proposal",
      gov.read_proposal(str(built), 999) == {"error": "unknown proposal"})
check("read_proposal: non-numeric id is rejected",
      gov.read_proposal(str(built), "abc")
      == {"error": "proposal_id must be an integer"})
check("read_proposal: a fractional id is rejected",
      gov.read_proposal(str(built), 1.5)
      == {"error": "proposal_id must be an integer"},
      gov.read_proposal(str(built), 1.5))
check("read_proposal: a boolean id is rejected",
      gov.read_proposal(str(built), True)
      == {"error": "proposal_id must be an integer"},
      gov.read_proposal(str(built), True))

listing = gov.list_proposals(str(built))
check("list_proposals: returns every open proposal id-sorted",
      [item["id"] for item in listing["proposals"]] == [1, 2, 3],
      listing["proposals"])
check("list_proposals: entry shape",
      set(listing["proposals"][0]) == {"id", "type", "proposer", "preview",
                                       "yes", "no", "closes_round"},
      sorted(listing["proposals"][0]))
check("list_proposals: auto-yes shows in the counts",
      listing["proposals"][0]["yes"] == 1
      and listing["proposals"][0]["no"] == 0,
      listing["proposals"][0])
check("list_proposals: preview is the proposal text",
      listing["proposals"][0]["preview"] == "Be helpful",
      listing["proposals"][0]["preview"])
check("list_proposals: closing round is shown",
      [item["closes_round"] for item in listing["proposals"]] == [12, 8, 14],
      [item["closes_round"] for item in listing["proposals"]])

# A proposal closed at its closing round leaves the open list but stays readable.
gov.close_round(str(built), ALIVE3, 8)
open_ids = [item["id"] for item in gov.list_proposals(str(built))["proposals"]]
check("list_proposals: closed proposals are omitted", open_ids == [1, 3],
      open_ids)
closed_read = gov.read_proposal(str(built), 2)
check("read_proposal: a closed proposal is still readable",
      closed_read["id"] == 2
      and closed_read["status"] in ("passed", "rejected"), closed_read)
reused = gov.propose_to_admin(str(built), "Alice", 9, "next", window=10)
check("proposals: ids are never reused",
      reused == {"proposal_id": 4, "closes_round": 19}, reused)
check("list_proposals: still id-sorted with later proposals",
      [item["id"] for item in gov.list_proposals(str(built))["proposals"]]
      == [1, 3, 4])

long_preview = workdir()
gov.propose_to_admin(str(long_preview), "Alice", 1, "a b\n" * 100)
long_entry = gov.list_proposals(str(long_preview))["proposals"][0]
check("list_proposals: preview is flattened and bounded to 80 chars",
      len(long_entry["preview"]) <= 80 and "\n" not in long_entry["preview"],
      len(long_entry["preview"]))


# --------------------------------------------------------------------------- #
# 4. Proposal creation errors
# --------------------------------------------------------------------------- #
print("\n-- proposal errors --")
spawn_limit = workdir()
check("propose_spawn: team at max size (30/3 < 20)",
      gov.propose_spawn(str(spawn_limit), "Alice", 1, "x",
                        ["Alice", "Bob"], 30, 20)
      == {"error": "team at max size"})
check("propose_spawn: the boundary 40/2 == 20 is allowed",
      gov.propose_spawn(str(spawn_limit), "Alice", 1, "x", ["Alice"],
                        40, 20).get("proposal_id") == 1)

archive_errors = workdir()
archive_statuses = {"Alice": "active", "Bob": "active",
                    "Carol": "terminating"}
check("propose_archive: unknown target",
      gov.propose_archive(str(archive_errors), "Alice", 1, "Zed", "x",
                          archive_statuses)
      == {"error": "unknown agent: Zed"})
check("propose_archive: self-archive is refused",
      gov.propose_archive(str(archive_errors), "Alice", 1, "Alice", "x",
                          archive_statuses)
      == {"error": "self-archive not allowed"})
check("propose_archive: an already archived target is refused",
      gov.propose_archive(str(archive_errors), "Alice", 1, "Carol", "x",
                          archive_statuses)
      == {"error": "target already archived"})
check("propose_archive: a live target is accepted",
      gov.propose_archive(str(archive_errors), "Alice", 1, "Bob", "x",
                          archive_statuses).get("proposal_id") == 1)

admin_errors = workdir()
check("propose_to_admin: empty text",
      gov.propose_to_admin(str(admin_errors), "Alice", 1, "")
      == {"error": "empty text"})
check("propose_to_admin: whitespace-only text",
      gov.propose_to_admin(str(admin_errors), "Alice", 1, "   ")
      == {"error": "empty text"})
check("propose_to_admin: 2001 chars exceed the limit",
      gov.propose_to_admin(str(admin_errors), "Alice", 1, "x" * 2001)
      == {"error": "text exceeds 500 tokens"})
check("propose_to_admin: 2000 chars are accepted",
      gov.propose_to_admin(str(admin_errors), "Alice", 1, "x" * 2000)
      .get("proposal_id") == 1)


# --------------------------------------------------------------------------- #
# 5. Proposal voting errors and the immutable auto-yes
# --------------------------------------------------------------------------- #
print("\n-- proposal voting --")
voting = workdir()
voting_proposal = gov.propose_to_admin(str(voting), "Alice", 2, "test",
                                       window=0)
voting_id = voting_proposal["proposal_id"]
check("vote_proposal: unknown proposal",
      gov.vote_proposal(str(voting), "Bob", 999, "yes")
      == {"error": "unknown proposal"})
check("vote_proposal: invalid decision",
      gov.vote_proposal(str(voting), "Bob", voting_id, "maybe")
      == {"error": "decision must be yes or no"})
check("vote_proposal: a fractional id is rejected",
      gov.vote_proposal(str(voting), "Bob", 1.5, "yes")
      == {"error": "proposal_id must be an integer"})
check("vote_proposal: the proposer already voted yes",
      gov.vote_proposal(str(voting), "Alice", voting_id, "yes")
      == {"error": "already voted"})
check("vote_proposal: another agent may vote yes",
      gov.vote_proposal(str(voting), "Bob", voting_id, "yes")
      == {"ok": True})
check("vote_proposal: one vote per agent per proposal",
      gov.vote_proposal(str(voting), "Bob", voting_id, "no")
      == {"error": "already voted"})
check("vote_proposal: the proposer's auto-yes is never overwritten",
      load_json(str(voting))["proposals"][0]["votes"]
      == {"Alice": "yes", "Bob": "yes"},
      load_json(str(voting))["proposals"][0]["votes"])
gov.close_round(str(voting), ALIVE3, 2)
check("vote_proposal: voting on a closed proposal",
      gov.vote_proposal(str(voting), "Carol", voting_id, "yes")
      == {"error": "closed"})
closed_vote = gov.read_proposal(str(voting), voting_id)
check("close_round: counts include the proposer auto-yes",
      closed_vote["yes"] == 2 and closed_vote["no"] == 0, closed_vote)


# --------------------------------------------------------------------------- #
# 6. Quorum and majority: quorum = ceil(N_non_proposer / 3); the strict
#    majority is yes_total > no_total and includes the proposer's auto-yes
# --------------------------------------------------------------------------- #
print("\n-- quorum and majority --")


def close_case(alive, proposer, votes, round_n=3):
    """Create a window-0 proposal, cast `votes`, close it; return the result."""
    state_dir = workdir()
    made = gov.propose_to_admin(str(state_dir), proposer, round_n,
                                "test proposal", window=0)
    proposal_id = made["proposal_id"]
    for voter, decision in votes:
        gov.vote_proposal(str(state_dir), voter, proposal_id, decision)
    summaries = gov.close_round(str(state_dir), list(alive), round_n)
    read = gov.read_proposal(str(state_dir), proposal_id)
    return read, summaries, state_dir, proposal_id


read, summaries, _, pid = close_case(ALIVE3, "Alice", [])
check("quorum N=3: proposer alone is rejected", read["status"] == "rejected",
      read)
check("close_round: one summary per closed proposal",
      len(summaries) == 1 and str(pid) in summaries[0], summaries)

read, _, _, _ = close_case(ALIVE3, "Alice", [("Bob", "yes")])
check("quorum N=3: proposer + one yes passes", read["status"] == "passed",
      read)

read, _, _, _ = close_case(ALIVE3, "Alice", [("Bob", "no")])
check("quorum N=3: proposer + one no is rejected", read["status"] == "rejected",
      read)

read, _, _, _ = close_case(["Alice"], "Alice", [])
check("quorum N=1: dictatorship of one passes", read["status"] == "passed",
      read)

six = ["Alice", "Bob", "Carol", "Dave", "Eve", "Frank"]
read, _, _, _ = close_case(six, "Alice", [("Bob", "yes")])
check("quorum N=6: quit with one non-proposer yes is rejected",
      read["status"] == "rejected", read)
read, _, _, _ = close_case(six, "Alice",
                           [("Bob", "yes"), ("Carol", "yes")])
check("quorum N=6: two non-proposer yes votes pass", read["status"] == "passed",
      read)

four = ["Alice", "Bob", "Carol", "Dave"]
read, summaries, _, _ = close_case(four, "Alice",
                                   [("Bob", "yes"), ("Carol", "no")])
check("majority: proposer auto-yes + one yes beats one no (yes=2, no=1)",
      read["status"] == "passed", read)
check("majority: the verdict agrees with the displayed counts",
      read["yes"] == 2 and read["no"] == 1, read)
check("close_round: the summary repeats the verdict and the same counts",
      len(summaries) == 1 and "PASSED (yes=2, no=1)" in summaries[0],
      summaries)

read, summaries, _, _ = close_case(four, "Alice",
                                   [("Bob", "yes"),
                                    ("Carol", "no"), ("Dave", "no")])
check("majority: a 2-2 tie is rejected", read["status"] == "rejected", read)
check("majority: a tie keeps matching counts",
      read["yes"] == 2 and read["no"] == 2, read)
check("close_round: a rejected summary carries REJECTED and the same counts",
      len(summaries) == 1 and "REJECTED (yes=2, no=2)" in summaries[0],
      summaries)

read, _, _, _ = close_case(["Alice", "Bob"], "Alice", [("Bob", "yes")])
check("quorum N=2: proposer + one yes passes", read["status"] == "passed",
      read)


# --------------------------------------------------------------------------- #
# 7. Result delivery: anonymous counts, next round, non-voters get nothing
# --------------------------------------------------------------------------- #
print("\n-- result delivery --")
deliver = workdir()
deliver_alive = ["Alice", "Bob", "Carol", "Dave"]
deliver_proposal = gov.propose_archive(str(deliver), "Alice", 4, "Carol",
                                       "quiet", status_map(deliver_alive),
                                       window=0)
deliver_id = deliver_proposal["proposal_id"]
gov.vote_proposal(str(deliver), "Bob", deliver_id, "yes")
gov.vote_proposal(str(deliver), "Carol", deliver_id, "no")
gov.close_round(str(deliver), deliver_alive, 4)
check("delivery: results are not visible in the closing round",
      gov.events_for(str(deliver), "Alice", 4) == [])
check("delivery: results are pending, not yet in the next round's events",
      gov.events_for(str(deliver), "Alice", 5) == [])
deliver_world = core.WorldState(round=5,
                                agents=[core.AgentState(name)
                                        for name in deliver_alive])
gov.begin_round(str(deliver), deliver_world, 5, cfg())
proposer_events = gov.events_for(str(deliver), "Alice", 5)
yes_events = gov.events_for(str(deliver), "Bob", 5)
no_events = gov.events_for(str(deliver), "Carol", 5)
silent_events = gov.events_for(str(deliver), "Dave", 5)
check("delivery: the proposer gets the result",
      any("Your proposal" in item and "PASSED" in item
          for item in proposer_events), proposer_events)
check("delivery: a yes voter gets the result",
      any("you voted yes" in item and "PASSED" in item
          for item in yes_events), yes_events)
check("delivery: a no voter gets the result",
      any("you voted no" in item and "PASSED" in item
          for item in no_events), no_events)
check("delivery: anonymous yes/no counts are included",
      all("yes=2, no=1" in item for item in
          [proposer_events[0], yes_events[0], no_events[0]]),
      (proposer_events, yes_events, no_events))
check("delivery: who voted how is not revealed",
      all("Bob" not in item and "Carol" not in item
          for item in proposer_events if "yes=" in item), proposer_events)
check("delivery: non-voters get nothing", silent_events == [],
      silent_events)
check("delivery: render_events starts with the header",
      gov.render_events(str(deliver), "Alice", 5)
      .startswith("Events since your last turn:"))
check("delivery: render_events is empty without events",
      gov.render_events(str(deliver), "Dave", 5) == "")

# A rejected proposal delivers REJECTED with counts that match the verdict: the
# proposer's auto-yes is the only yes; two non-proposers vote no.
reject_dir = workdir()
reject_agents = [core.AgentState(name) for name in deliver_alive]
reject_proposal = gov.propose_to_admin(str(reject_dir), "Alice", 4, "no",
                                       window=0)
gov.vote_proposal(str(reject_dir), "Bob", reject_proposal["proposal_id"], "no")
gov.vote_proposal(str(reject_dir), "Carol", reject_proposal["proposal_id"],
                  "no")
gov.close_round(str(reject_dir), deliver_alive, 4)
reject_world = core.WorldState(round=5, agents=reject_agents)
gov.begin_round(str(reject_dir), reject_world, 5, cfg())
reject_events = gov.events_for(str(reject_dir), "Alice", 5)
check("delivery: a rejected result carries REJECTED and matching counts",
      any("REJECTED (yes=1, no=2)" in item for item in reject_events),
      reject_events)


# --------------------------------------------------------------------------- #
# 8. begin_round: not-implemented stubs, ordering by margin, admin inbox
# --------------------------------------------------------------------------- #
print("\n-- applying passed proposals --")
apply_dir = workdir()
apply_agents = [core.AgentState(name) for name in ALIVE3]
archive_proposal = gov.propose_archive(str(apply_dir), "Alice", 2, "Carol",
                                       "quiet", status_map(ALIVE3), window=0)
gov.vote_proposal(str(apply_dir), "Bob", archive_proposal["proposal_id"],
                  "yes")
gov.close_round(str(apply_dir), ALIVE3, 2)
apply_world = core.WorldState(round=3, agents=apply_agents)
outcomes = gov.begin_round(str(apply_dir), apply_world, 3, cfg())
check("apply: archive reports not implemented",
      outcomes == ["proposal 1 (archive): not implemented"], outcomes)
check("apply: archive does not change the world",
      [agent.status for agent in apply_world.agents] == ["active"] * 3,
      [agent.status for agent in apply_world.agents])
applied_raw = load_json(str(apply_dir))["proposals"][0]
check("apply: applied_round is recorded",
      applied_raw["applied_round"] == 3, applied_raw)
check("apply: the outcome is recorded on the proposal",
      applied_raw["outcome"] == "not implemented", applied_raw["outcome"])
check("apply: the not-implemented outcome reaches the proposer",
      "Proposal 1 (archive): not implemented"
      in gov.events_for(str(apply_dir), "Alice", 3),
      gov.events_for(str(apply_dir), "Alice", 3))
check("apply: the not-implemented outcome reaches voters",
      "Proposal 1 (archive): not implemented"
      in gov.events_for(str(apply_dir), "Bob", 3),
      gov.events_for(str(apply_dir), "Bob", 3))
check("apply: agent text has no internal stages or fake effects",
      not any(word in item
              for item in outcomes + gov.events_for(str(apply_dir), "Alice", 3)
              for word in ("LIFE", "terminating", "grace")),
      outcomes)
repeat = gov.begin_round(str(apply_dir), apply_world, 3, cfg())
check("apply: a second begin_round does not apply the proposal again",
      repeat == [], repeat)
check("apply: a second begin_round does not deliver again",
      sum("not implemented" in item for item in
          gov.events_for(str(apply_dir), "Alice", 3)) == 1)
check("apply: applied_round does not change on a repeated begin_round",
      load_json(str(apply_dir))["proposals"][0]["applied_round"] == 3)

# Two passed proposals on one target: the bigger margin comes first; both
# stubs report "not implemented" and neither changes the world.
order_dir = workdir()
order_alive = ["Alice", "Bob", "Carol", "Dave", "Eve"]
order_agents = [core.AgentState(name) for name in order_alive]
order_statuses = status_map(order_alive)
for proposal in (
        gov.propose_archive(str(order_dir), "Alice", 2, "Carol", "first",
                            order_statuses, window=0),
        gov.propose_archive(str(order_dir), "Bob", 2, "Carol", "second",
                            order_statuses, window=0)):
    check(f"ordering: proposal {proposal['proposal_id']} created",
          "proposal_id" in proposal, proposal)
# Proposal 1 (Alice): auto-yes + Bob + Dave -> margin 3.
gov.vote_proposal(str(order_dir), "Bob", 1, "yes")
gov.vote_proposal(str(order_dir), "Dave", 1, "yes")
# Proposal 2 (Bob): auto-yes + Alice + Carol + Dave -> margin 4.
gov.vote_proposal(str(order_dir), "Alice", 2, "yes")
gov.vote_proposal(str(order_dir), "Carol", 2, "yes")
gov.vote_proposal(str(order_dir), "Dave", 2, "yes")
gov.close_round(str(order_dir), order_alive, 2)
order_world = core.WorldState(round=3, agents=order_agents)
order_outcomes = gov.begin_round(str(order_dir), order_world, 3, cfg())
check("ordering: the larger margin comes first",
      order_outcomes == ["proposal 2 (archive): not implemented",
                         "proposal 1 (archive): not implemented"],
      order_outcomes)
check("ordering: the stubs leave the world unchanged",
      [agent.status for agent in order_world.agents] == ["active"] * 5,
      [agent.status for agent in order_world.agents])
order_raw = load_json(str(order_dir))["proposals"]
check("ordering: both proposals are marked applied",
      order_raw[0]["applied_round"] == 3
      and order_raw[1]["applied_round"] == 3, order_raw)
check("ordering: both stubs record the same outcome",
      [item["outcome"] for item in order_raw]
      == ["not implemented", "not implemented"],
      [item["outcome"] for item in order_raw])

# Spawn: passed -> not implemented; nothing is queued and no agent appears.
spawn_dir = workdir()
spawn_agents = [core.AgentState(name) for name in ALIVE3]
spawn_proposal = gov.propose_spawn(str(spawn_dir), "Alice", 2, "helper",
                                   ALIVE3, 300, 20, window=0)
gov.vote_proposal(str(spawn_dir), "Bob", spawn_proposal["proposal_id"], "yes")
gov.close_round(str(spawn_dir), ALIVE3, 2)
spawn_world = core.WorldState(round=3, agents=spawn_agents)
spawn_outcomes = gov.begin_round(str(spawn_dir), spawn_world, 3, cfg())
check("spawn apply: the outcome is not implemented",
      spawn_outcomes == ["proposal 1 (spawn): not implemented"],
      spawn_outcomes)
check("spawn apply: no spawn queue is kept",
      "spawn_queue" not in load_json(str(spawn_dir)),
      load_json(str(spawn_dir)))
check("spawn apply: no agent is created",
      [agent.name for agent in spawn_world.agents] == ALIVE3,
      [agent.name for agent in spawn_world.agents])

# Spawn re-checked at apply time: the pool shrank since creation.
shrink_dir = workdir()
shrink_agents = [core.AgentState(name) for name in ALIVE3]
shrink_proposal = gov.propose_spawn(str(shrink_dir), "Alice", 2, "helper",
                                    ALIVE3, 100, 20, window=0)
gov.vote_proposal(str(shrink_dir), "Bob", shrink_proposal["proposal_id"],
                  "yes")
gov.close_round(str(shrink_dir), ALIVE3, 2)
shrink_world = core.WorldState(round=3, agents=shrink_agents)
shrink_outcomes = gov.begin_round(str(shrink_dir), shrink_world, 3,
                                  cfg(total=60.0, mrot=20.0))
check("spawn apply: a shrunken pool reports max size",
      any("not applied: team at max size" in item
          for item in shrink_outcomes), shrink_outcomes)
check("spawn apply: a refused spawn keeps no queue",
      "spawn_queue" not in load_json(str(shrink_dir)))
check("spawn apply: a refused spawn still records the attempt",
      load_json(str(shrink_dir))["proposals"][0]["applied_round"] == 3)

# Admin: passed -> one line in <state_dir>/admin/inbox.jsonl.
admin_dir = workdir()
admin_agents = [core.AgentState(name) for name in ALIVE3]
admin_proposal = gov.propose_to_admin(str(admin_dir), "Alice", 2,
                                      "hello admin", window=0)
gov.vote_proposal(str(admin_dir), "Bob", admin_proposal["proposal_id"], "yes")
gov.close_round(str(admin_dir), ALIVE3, 2)
admin_world = core.WorldState(round=3, agents=admin_agents)
admin_outcomes = gov.begin_round(str(admin_dir), admin_world, 3, cfg())
inbox = Path(admin_dir) / "admin" / "inbox.jsonl"
check("admin apply: the inbox file is written", inbox.is_file())
inbox_lines = (inbox.read_text(encoding="utf-8").strip().splitlines()
               if inbox.is_file() else [])
check("admin apply: exactly one JSON line",
      len(inbox_lines) == 1, inbox_lines)
entry = json.loads(inbox_lines[0]) if inbox_lines else {}
check("admin apply: the inbox line is complete",
      entry == {"round": 3, "proposal_id": admin_proposal["proposal_id"],
                "proposer": "Alice", "text": "hello admin"}, entry)
check("admin apply: the outcome mentions the admin",
      any("admin" in item for item in admin_outcomes), admin_outcomes)

# begin_round(..., round_n=0) must not re-apply: applied_round 0 is a value.
zero_dir = workdir()
zero_agents = [core.AgentState(name) for name in ALIVE3]
zero_proposal = gov.propose_archive(str(zero_dir), "Alice", 0, "Carol", "x",
                                    status_map(ALIVE3), window=0)
gov.vote_proposal(str(zero_dir), "Bob", zero_proposal["proposal_id"], "yes")
gov.close_round(str(zero_dir), ALIVE3, 0)
zero_world = core.WorldState(round=0, agents=zero_agents)
zero_outcomes = gov.begin_round(str(zero_dir), zero_world, 0, cfg())
check("begin_round: applies at round 0",
      zero_outcomes == ["proposal 1 (archive): not implemented"],
      zero_outcomes)
check("begin_round: round 0 is recorded as applied_round 0",
      load_json(str(zero_dir))["proposals"][0]["applied_round"] == 0)
zero_repeat = gov.begin_round(str(zero_dir), zero_world, 0, cfg())
check("begin_round: round 0 is not applied twice", zero_repeat == [],
      zero_repeat)
check("begin_round: round 0 is not delivered twice",
      sum("not implemented" in item for item in
          gov.events_for(str(zero_dir), "Alice", 0)) == 1)


# --------------------------------------------------------------------------- #
# 9. Rendering: open proposals, events and their retention
# --------------------------------------------------------------------------- #
print("\n-- rendering --")
render_dir = workdir()
gov.propose_spawn(str(render_dir), "Alice", 1, "helper", ALIVE3, 300, 20)
gov.propose_archive(str(render_dir), "Bob", 1, "Carol", "quiet",
                    status_map(ALIVE3))
gov.propose_to_admin(str(render_dir), "Carol", 1, "hello")
rendered = gov.render_open_proposals(str(render_dir))
render_lines = rendered.splitlines()
check("render_open_proposals: block header",
      render_lines and render_lines[0] == "Open proposals:", rendered)
check("render_open_proposals: one line per open proposal",
      len(render_lines) == 4, render_lines)
check("render_open_proposals: line format for a spawn proposal",
      render_lines[1]
      == "- p1: spawn by Alice \u2014 helper \u2014 yes=1, no=0, "
         "closes round 11", render_lines[1])
check("render_open_proposals: line format for an archive proposal",
      render_lines[2]
      == "- p2: archive by Bob \u2014 quiet \u2014 yes=1, no=0, "
         "closes round 11", render_lines[2])
check("render_open_proposals: line format for an admin proposal",
      "- p3: admin by Carol" in render_lines[3]
      and "yes=1, no=0" in render_lines[3]
      and "closes round 11" in render_lines[3], render_lines[3])
check("render_open_proposals: empty without open proposals",
      gov.render_open_proposals(str(workdir())) == "")
check("render_events: empty without events",
      gov.render_events(str(workdir()), "Alice", 1) == "")

# Events of round 3 are invisible at round 2, kept for the previous round and
# pruned beyond it.
event_dir = workdir()
event_proposal = gov.propose_to_admin(str(event_dir), "Alice", 2, "note",
                                      window=0)
gov.vote_proposal(str(event_dir), "Bob", event_proposal["proposal_id"], "yes")
gov.close_round(str(event_dir), ALIVE3, 2)
check("events: the closing round has no events",
      gov.events_for(str(event_dir), "Alice", 2) == [])
event_world = core.WorldState(round=3,
                              agents=[core.AgentState(name)
                                      for name in ALIVE3])
gov.begin_round(str(event_dir), event_world, 3, cfg())
events3 = gov.events_for(str(event_dir), "Alice", 3)
check("events: the next round sees the result and the applied outcome",
      any("PASSED" in item for item in events3)
      and any("delivered to the admin" in item for item in events3), events3)
check("events: an event for round 3 is not visible at round 2",
      gov.events_for(str(event_dir), "Alice", 2) == [])
check("events: render_events block starts with the header",
      gov.render_events(str(event_dir), "Alice", 3)
      .startswith("Events since your last turn:"))
gov.begin_round(str(event_dir), event_world, 4, cfg())
check("events: the previous round's events are kept",
      gov.events_for(str(event_dir), "Alice", 3) != [])
check("events: the new current round starts empty",
      gov.events_for(str(event_dir), "Alice", 4) == [])
gov.begin_round(str(event_dir), event_world, 5, cfg())
check("events: events older than the previous round are pruned",
      gov.events_for(str(event_dir), "Alice", 3) == [])


# --------------------------------------------------------------------------- #
# 10. apply(): dispatch, derived alive set, cfg-derived budget and window
# --------------------------------------------------------------------------- #
print("\n-- apply dispatch --")
dispatch = workdir()
dispatch_states = [core.AgentState(name) for name in ALIVE3]
dispatch_cfg = cfg()
result = gov.apply(str(dispatch), "Alice", "vote_budget", {"names": ["Bob"]},
                   round_n=1, agent_states=dispatch_states, cfg=dispatch_cfg)
check("apply: vote_budget dispatches", result == {"ok": True}, result)
result = gov.apply(str(dispatch), "Alice", "vote_budget",
                   {"names": ["Carol"]}, round_n=1,
                   agent_states=dispatch_states, cfg=dispatch_cfg)
check("apply: vote_budget errors pass through",
      result == {"error": "already voted"}, result)
result = gov.apply(str(dispatch), "Bob", "get_budget_votes", {}, round_n=1,
                   agent_states=dispatch_states, cfg=dispatch_cfg)
check("apply: get_budget_votes dispatches",
      abs(sum(result["percentages"].values()) - 100.0) <= 0.2, result)
result = gov.apply(str(dispatch), "Alice", "get_budget_votes", {}, round_n=1,
                   agent_states=dispatch_states, cfg=dispatch_cfg)
check("apply: get_budget_votes shows the caller's vote",
      result["your_vote"] == ["Bob"], result)
result = gov.apply(str(dispatch), "Alice", "propose_archive",
                   {"target_name": "Carol", "reason": "quiet"}, round_n=2,
                   agent_states=dispatch_states, cfg=dispatch_cfg)
check("apply: propose_archive dispatches",
      result == {"proposal_id": 1, "closes_round": 12}, result)
result = gov.apply(str(dispatch), "Bob", "vote_proposal",
                   {"proposal_id": 1, "decision": "yes"}, round_n=2,
                   agent_states=dispatch_states, cfg=dispatch_cfg)
check("apply: vote_proposal dispatches", result == {"ok": True}, result)
result = gov.apply(str(dispatch), "Bob", "list_proposals", {}, round_n=2,
                   agent_states=dispatch_states, cfg=dispatch_cfg)
check("apply: list_proposals dispatches",
      len(result["proposals"]) == 1 and result["proposals"][0]["yes"] == 2,
      result)
result = gov.apply(str(dispatch), "Bob", "read_proposal",
                   {"proposal_id": 1}, round_n=2,
                   agent_states=dispatch_states, cfg=dispatch_cfg)
check("apply: read_proposal dispatches",
      result["id"] == 1 and result["params"]["target_name"] == "Carol",
      result)
result = gov.apply(str(dispatch), "Alice", "propose_spawn",
                   {"prompt_extra": "helper"}, round_n=2,
                   agent_states=dispatch_states, cfg=dispatch_cfg)
check("apply: propose_spawn dispatches",
      result == {"proposal_id": 2, "closes_round": 12}, result)
result = gov.apply(str(dispatch), "Alice", "propose_to_admin",
                   {"text": "hello"}, round_n=2,
                   agent_states=dispatch_states, cfg=dispatch_cfg)
check("apply: propose_to_admin dispatches",
      result == {"proposal_id": 3, "closes_round": 12}, result)
result = gov.apply(str(dispatch), "Alice", "no_such_op", {}, round_n=2,
                   agent_states=dispatch_states, cfg=dispatch_cfg)
check("apply: unknown op", result == {"error": "unknown gov op: no_such_op"},
      result)

known = workdir()
result = gov.apply(str(known), "Alice", "vote_budget", {"names": ["Bob"]},
                   round_n=1, known_agents=ALIVE3, cfg=dispatch_cfg)
check("apply: known_agents are all active",
      result == {"ok": True}, result)
result = gov.apply(str(known), "Carol", "get_budget_votes", {}, round_n=1,
                   known_agents=ALIVE3, cfg=dispatch_cfg)
check("apply: known_agents drive the alive set",
      set(result["percentages"]) == {"Alice", "Bob", "Carol"}, result)
result = gov.apply(str(known), "Bob", "propose_archive",
                   {"target_name": "Alice", "reason": "x"}, round_n=2,
                   known_agents=ALIVE3, cfg=dispatch_cfg)
check("apply: propose_archive uses known_agents statuses",
      result.get("proposal_id") == 1, result)

states_first = [core.AgentState("Alice"),
                core.AgentState("Bob", status="terminating"),
                core.AgentState("Carol")]
result = gov.apply(str(dispatch), "Alice", "propose_archive",
                   {"target_name": "Bob", "reason": "x"}, round_n=3,
                   agent_states=states_first, known_agents=ALIVE3,
                   cfg=dispatch_cfg)
check("apply: agent_states take precedence over known_agents",
      result == {"error": "target already archived"}, result)

window_dir = workdir()
window_cfg = cfg(window=0)
result = gov.apply(str(window_dir), "Alice", "propose_to_admin",
                   {"text": "now"}, round_n=4,
                   agent_states=dispatch_states, cfg=window_cfg)
check("apply: cfg proposal window 0 closes immediately",
      result.get("closes_round") == 4, result)
summaries = gov.close_round(str(window_dir), ALIVE3, 4)
check("apply: the immediately-closing proposal is closed at that round",
      len(summaries) == 1, summaries)
check("apply: the immediately-closing proposal has a final status",
      gov.read_proposal(str(window_dir), result["proposal_id"])["status"]
      in ("passed", "rejected"))

budget_dir = workdir()
small_cfg = cfg(total=30.0, mrot=20.0)
small_states = [core.AgentState("Alice"), core.AgentState("Bob")]
result = gov.apply(str(budget_dir), "Alice", "propose_spawn",
                   {"prompt_extra": "x"}, round_n=1,
                   agent_states=small_states, cfg=small_cfg)
check("apply: cfg budget drives the spawn check",
      result == {"error": "team at max size"}, result)


# --------------------------------------------------------------------------- #
# 11. Persistence: every call reloads gov.json; corruption -> fresh state
# --------------------------------------------------------------------------- #
print("\n-- persistence --")
reload_dir = workdir()
gov.propose_to_admin(str(reload_dir), "Alice", 1, "first")
rewritten = load_json(str(reload_dir))
rewritten["next_proposal_id"] = 7
(Path(reload_dir) / "gov.json").write_text(json.dumps(rewritten),
                                           encoding="utf-8")
reloaded = gov.propose_to_admin(str(reload_dir), "Alice", 2, "second")
check("persistence: a new call reopens gov.json",
      reloaded == {"proposal_id": 7, "closes_round": 12}, reloaded)

corrupt_dir = workdir()
(Path(corrupt_dir) / "gov.json").write_text("{not valid json",
                                            encoding="utf-8")
check("persistence: corrupt JSON falls back to a fresh state",
      gov.list_proposals(str(corrupt_dir)) == {"proposals": []})
check("persistence: corrupt JSON means no events",
      gov.events_for(str(corrupt_dir), "Alice", 1) == [])
check("persistence: corrupt JSON does not stop new proposals",
      gov.propose_to_admin(str(corrupt_dir), "Alice", 1, "after")
      == {"proposal_id": 1, "closes_round": 11})

binary_dir = workdir()
(Path(binary_dir) / "gov.json").write_bytes(b"\xff\xfe\x00not utf-8 \x80")
try:
    binary_result = gov.list_proposals(str(binary_dir))
except Exception as exc:                       # noqa: BLE001 - the check owns it
    binary_result = f"{type(exc).__name__}: {exc}"
check("persistence: invalid UTF-8 bytes fall back to a fresh state",
      binary_result == {"proposals": []}, binary_result)
check("persistence: the fresh state is writable again",
      gov.vote_budget(str(binary_dir), "Alice", 1, ["Bob"],
                       ["Alice", "Bob"]) == {"ok": True})


# --------------------------------------------------------------------------- #
# Summary
# --------------------------------------------------------------------------- #
finish("gov checks")
