"""Offline checks for the runtime modules under scripts/.

Covers the turn clock, the round scheduler, persistent memory, tool dispatch,
the streaming LLM client and runner persistence/logging. No Docker, no model
server, no network: subprocess.run and http.client are mocked, everything else
is stdlib.

    python tests/test_runtime.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import agents                    # noqa: E402
import core                      # noqa: E402
import gov                       # noqa: E402
import llm                       # noqa: E402
import memory                    # noqa: E402
import round as round_mod        # noqa: E402
import runner                    # noqa: E402
import social                    # noqa: E402
import tools                     # noqa: E402

# Work inside the repository, not %TEMP%: a mkdtemp directory's DACL only lists
# the user and the sandbox token can be denied there. May be left behind.
WORK = REPO / f".test_tmp_runtime_{os.getpid()}"
WORK.mkdir(exist_ok=True)

checks = []
failures = []


def check(name, condition, detail=""):
    checks.append(name)
    print(f"[{'ok  ' if condition else 'FAIL'}] {name}"
          f"{(' - ' + str(detail)) if detail else ''}")
    if not condition:
        failures.append(name)


_seq = 0


def workdir() -> Path:
    global _seq
    _seq += 1
    path = WORK / f"case{_seq}"
    path.mkdir()
    return path


@contextlib.contextmanager
def quiet():
    with contextlib.redirect_stdout(io.StringIO()):
        yield


@contextlib.contextmanager
def chdir(path):
    old = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


# --- fakes ---------------------------------------------------------------
class RecordingLog:
    """Collects scheduler logger calls instead of printing/writing JSONL."""

    def __init__(self):
        self.events = []

    def round_start(self, n, pool, each, order):
        self.events.append(("round_start", n, pool, each, list(order)))

    def turn_start(self, name, behavior, budget):
        self.events.append(("turn_start", name, behavior, budget))

    def turn_end(self, result):
        self.events.append(("turn_end", result))

    def round_end(self, n, wall, pool, results):
        self.events.append(("round_end", n, wall, pool, list(results)))


class FakeAgent:
    """Minimal scheduler client: records its clock and may sleep/fail."""

    def __init__(self, name, behavior="fast", fail=None, sleep_s=0.0):
        self.name = name
        self.behavior = behavior
        self._fail = fail
        self._sleep = sleep_s
        self.clocks = []
        self.rounds = []

    def take_turn(self, clock, round_n, log):
        self.clocks.append(clock)
        self.rounds.append(round_n)
        if self._sleep:
            time.sleep(self._sleep)
        if self._fail is not None:
            raise self._fail
        return core.TurnResult(self.name, clock.budget_s, clock.elapsed(),
                               "done", 1)


class MinimalAgent:
    """Scheduler-contract fake: only name + take_turn(clock, round_n, log)."""

    def __init__(self, name):
        self.name = name
        self.seen = []

    def take_turn(self, clock, round_n, log):
        self.seen.append((clock, round_n))
        return core.TurnResult(self.name, clock.budget_s, clock.elapsed(),
                               "done", 0)


class FakeSock:
    def __init__(self):
        self.timeouts = []

    def settimeout(self, value):
        self.timeouts.append(value)


class FakeResponse:
    def __init__(self, lines, status=200):
        self.status = status
        self._lines = list(lines)

    def readline(self):
        if self._lines:
            return self._lines.pop(0)
        return b""

    def read(self):
        return b""


class SilentResponse(FakeResponse):
    """Blocks past the turn clock, then reports the socket timeout."""

    def __init__(self):
        super().__init__([])

    def readline(self):
        time.sleep(0.08)
        raise socket.timeout("simulated read timeout")


class FakeHTTPConnection:
    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.timeout = host, port, timeout
        self.sock = FakeSock()
        self.response = None
        self.request_args = None
        self.closed = False

    def request(self, method, path, body=None, headers=None):
        self.request_args = (method, path, body, headers)

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


def sse(payload: bytes) -> bytes:
    return b"data: " + payload + b"\n"


def sse_choice(delta=None, finish=None) -> bytes:
    choice = {"index": 0, "delta": delta or {}}
    if finish:
        choice["finish_reason"] = finish
    return sse(json.dumps({"choices": [choice]}).encode())


# --- 1. TurnClock --------------------------------------------------------
print("\n-- TurnClock --")
fake_now = {"t": 100.0}
with mock.patch.object(core.time, "monotonic", lambda: fake_now["t"]):
    clock = core.TurnClock(10.0)
    check("clock: budget_s recorded", clock.budget_s == 10.0, clock.budget_s)
    check("clock: fresh clock is not expired", not clock.expired())
    check("clock: fresh remaining == budget",
          abs(clock.remaining() - 10.0) < 1e-9, clock.remaining())

    fake_now["t"] += 2.5
    check("clock: remaining decreases with time",
          abs(clock.remaining() - 7.5) < 1e-9, clock.remaining())
    check("clock: elapsed tracks time",
          abs(clock.elapsed() - 2.5) < 1e-9, clock.elapsed())
    check("clock: clamp caps at remaining",
          abs(clock.clamp(100.0) - 7.5) < 1e-9, clock.clamp(100.0))
    check("clock: clamp caps at wanted",
          abs(clock.clamp(1.0) - 1.0) < 1e-9, clock.clamp(1.0))

    fake_now["t"] += 7.5
    check("clock: expired at the deadline", clock.expired())
    check("clock: remaining floors at zero", clock.remaining() == 0.0,
          clock.remaining())
    check("clock: clamp floors at zero", clock.clamp(5.0) == 0.0,
          clock.clamp(5.0))
    check("clock: elapsed may exceed budget",
          abs(clock.elapsed() - 10.0) < 1e-9, clock.elapsed())


# --- 2. run_round --------------------------------------------------------
print("\n-- run_round --")
NAMES = ("Alice", "Bob", "Carol")
cfg = {"seed": 42, "budget": {"total_pool_s": 45.0}}
world = core.WorldState(round=1, agents=[core.AgentState(n) for n in NAMES])
run_agents = [FakeAgent("Alice"), FakeAgent("Bob", sleep_s=0.02),
              FakeAgent("Carol")]
log1 = RecordingLog()
report = round_mod.run_round(world, run_agents, cfg, log1)
order = [r.agent for r in report.results]
round_start = next(e for e in log1.events if e[0] == "round_start")

check("round: pool_s equals cfg budget",
      report.pool_s == 45.0, report.pool_s)
check("round: wall_s is positive", report.wall_s > 0.0, report.wall_s)
check("round: one TurnResult per agent", len(report.results) == 3,
      len(report.results))
check("round: results are TurnResult objects",
      all(isinstance(r, core.TurnResult) for r in report.results))
check("round: results cover every agent", sorted(order) == sorted(NAMES), order)
check("round: results order matches the logged shuffled order",
      round_start[4] == order, (round_start[4], order))
check("round: per-agent clock budget == pool/n",
      all(abs(a.clocks[0].budget_s - 15.0) < 1e-9 for a in run_agents),
      [a.clocks[0].budget_s for a in run_agents])
check("round: round_n forwarded to every agent",
      all(a.rounds == [1] for a in run_agents))
check("round: one turn_start logged per agent",
      sum(e[0] == "turn_start" for e in log1.events) == 3)
check("round: one turn_end logged per result",
      sum(e[0] == "turn_end" for e in log1.events) == 3)
check("round: round_end logged once",
      sum(e[0] == "round_end" for e in log1.events) == 1)
check("round: saved_s == pool - wall",
      abs(report.saved_s - max(0.0, 45.0 - report.wall_s)) < 1e-9,
      report.saved_s)

# Same seed + same world.round -> same order, on independent runs.
det_cfg = {"seed": 42, "budget": {"total_pool_s": 30.0}}


def run_order(round_n):
    order_log = RecordingLog()
    det_world = core.WorldState(round=round_n)
    det_report = round_mod.run_round(
        det_world, [FakeAgent(n) for n in NAMES], det_cfg, order_log)
    return [r.agent for r in det_report.results]


order_a = run_order(1)
order_b = run_order(1)
check("round: same seed+round -> same order (deterministic)",
      order_a == order_b, (order_a, order_b))
order_c = run_order(7)
order_d = run_order(7)
check("round: another round is deterministic too", order_c == order_d,
      (order_c, order_d))

# A raising agent becomes an error result; the round still completes.
fail_world = core.WorldState(round=2)
fail_agents = [FakeAgent("A"), FakeAgent("B", fail=RuntimeError("boom")),
               FakeAgent("C")]
fail_log = RecordingLog()
fail_report = round_mod.run_round(fail_world, fail_agents, cfg, fail_log)
failed = [r for r in fail_report.results if r.ended_by == "error"]
check("round: raising agent -> one error result",
      len(failed) == 1 and failed[0].agent == "B", failed)
check("round: error result note carries the exception text",
      bool(failed) and "RuntimeError" in failed[0].note
      and "boom" in failed[0].note, failed[0].note if failed else "")
check("round: round still completes after an agent error",
      len(fail_report.results) == 3
      and any(e[0] == "round_end" for e in fail_log.events),
      len(fail_report.results))
check("round: error result keeps the per-agent budget",
      bool(failed) and abs(failed[0].budget_s - 15.0) < 1e-9,
      failed[0].budget_s if failed else "")


# --- 3. scheduler contract ----------------------------------------------
print("\n-- scheduler contract --")
check("scheduler: Agent protocol exposes take_turn",
      callable(getattr(agents.Agent, "take_turn", None)))
contract_cfg = {"seed": 3, "budget": {"total_pool_s": 10.0}}
contract_world = core.WorldState(round=3)
holders = [MinimalAgent(f"agent{i}") for i in range(4)]
contract_report = round_mod.run_round(
    contract_world, holders, contract_cfg, RecordingLog())
check("scheduler: minimal fake agent works with run_round",
      len(contract_report.results) == 4
      and all(r.ended_by == "done" for r in contract_report.results),
      [r.ended_by for r in contract_report.results])
contract_budgets = [seen_clock.budget_s
                    for holder in holders for seen_clock, _ in holder.seen]
check("scheduler: per-turn clock budget == pool/n",
      len(contract_budgets) == 4
      and all(abs(b - 2.5) < 1e-9 for b in contract_budgets),
      contract_budgets)
check("scheduler: round_n reaches take_turn",
      all(seen_round == 3 for holder in holders
          for _, seen_round in holder.seen))
check("scheduler: agent receives a real TurnClock",
      all(isinstance(seen_clock, core.TurnClock) for holder in holders
          for seen_clock, _ in holder.seen))
check("scheduler: clock remaining is usable by the agent",
      all(0.0 < seen_clock.remaining() <= seen_clock.budget_s
          for holder in holders for seen_clock, _ in holder.seen),
      [round(seen_clock.remaining(), 2) for holder in holders
       for seen_clock, _ in holder.seen])


# --- 4. memory -----------------------------------------------------------
print("\n-- memory --")
mem_dir = workdir()
data = memory.load(mem_dir, "Alice")
check("memory: missing file -> empty pool",
      data == {"memory": [], "next_id": 1}, data)
empty_render = memory.render(data)
check("memory: empty render says the pool is empty",
      "empty" in empty_render.lower(), empty_render[:40])

res = memory.apply(mem_dir, "Alice", "memory_add", {"text": "first note"})
check("memory: add first note ok", res.get("ok") is True, res)
res = memory.apply(mem_dir, "Alice", "memory_add", {"text": " second note "})
check("memory: add second note ok", res.get("ok") is True, res)
data = memory.load(mem_dir, "Alice")
check("memory: freshly added ids are 1 then 2",
      [item["id"] for item in data["memory"]] == [1, 2],
      [item["id"] for item in data["memory"]])
check("memory: notes are stored stripped",
      data["memory"][1]["text"] == "second note", data["memory"][1]["text"])
check("memory: next_id advanced to 3", data["next_id"] == 3, data["next_id"])

res = memory.apply(mem_dir, "Alice", "memory_update",
                   {"id": 1, "text": "first edited"})
check("memory: update ok", res.get("ok") is True, res)
data = memory.load(mem_dir, "Alice")
check("memory: update persists the new text",
      data["memory"][0]["text"] == "first edited", data["memory"][0]["text"])
check("memory: update keeps ids stable",
      [item["id"] for item in data["memory"]] == [1, 2])

res = memory.apply(mem_dir, "Alice", "memory_delete", {"id": 2})
check("memory: delete ok", res.get("ok") is True, res)
data = memory.load(mem_dir, "Alice")
check("memory: delete removes the note",
      [item["id"] for item in data["memory"]] == [1],
      [item["id"] for item in data["memory"]])
check("memory: next_id not rewound by delete", data["next_id"] == 3,
      data["next_id"])
res = memory.apply(mem_dir, "Alice", "memory_add", {"text": "third note"})
data = memory.load(mem_dir, "Alice")
check("memory: ids are never reused after delete",
      [item["id"] for item in data["memory"]] == [1, 3],
      [item["id"] for item in data["memory"]])

res = memory.apply(mem_dir, "Alice", "memory_update",
                   {"id": 99, "text": "x"})
check("memory: update of missing id -> error",
      "error" in res and "no note with id 99" in res["error"], res)
res = memory.apply(mem_dir, "Alice", "memory_delete", {"id": 99})
check("memory: delete of missing id -> error",
      "error" in res and "no note with id 99" in res["error"], res)
res = memory.apply(mem_dir, "Alice", "memory_teleport", {"text": "x"})
check("memory: unknown op -> error",
      "error" in res and "unknown memory op" in res["error"], res)
res = memory.apply(mem_dir, "Alice", "memory_update",
                   {"id": "not-an-int", "text": "x"})
check("memory: non-integer id -> error",
      "error" in res and "integer" in res["error"], res)
res = memory.apply(mem_dir, "Alice", "memory_add", {"text": "   "})
check("memory: empty text -> error",
      "error" in res and "empty text" in res["error"], res)

# CHAR_LIMIT enforcement.
limit_dir = workdir()
full_text = "a" * (memory.CHAR_LIMIT - 10)
memory.apply(limit_dir, "Filler", "memory_add", {"text": full_text})
data = memory.load(limit_dir, "Filler")
check("memory: near-limit add accepted",
      memory.used(data) == memory.CHAR_LIMIT - 10, memory.used(data))
res = memory.apply(limit_dir, "Filler", "memory_add", {"text": "b" * 20})
check("memory: add exceeding CHAR_LIMIT -> error",
      "error" in res and "full" in res["error"], res)
check("memory: rejected add was not saved",
      memory.used(memory.load(limit_dir, "Filler")) == memory.CHAR_LIMIT - 10,
      memory.used(memory.load(limit_dir, "Filler")))
res = memory.apply(limit_dir, "Filler", "memory_update",
                   {"id": 1, "text": "c" * (memory.CHAR_LIMIT + 10)})
check("memory: update exceeding CHAR_LIMIT -> error",
      "error" in res and "exceed" in res["error"], res)

# Rendering with notes, and per-agent isolation.
render_dir = workdir()
memory.apply(render_dir, "Bob", "memory_add", {"text": "alpha"})
memory.apply(render_dir, "Bob", "memory_add", {"text": "beta"})
bob_data = memory.load(render_dir, "Bob")
rendered = memory.render(bob_data)
check("memory: render shows '[id] text' lines",
      "[1] alpha" in rendered and "[2] beta" in rendered,
      rendered.replace("\n", " | ")[:100])
expected_pct = round(100 * memory.used(bob_data) / memory.CHAR_LIMIT)
check("memory: render shows usage percent",
      f"Memory usage: {expected_pct}% of limit." in rendered, expected_pct)

isolated_dir = workdir()
memory.apply(isolated_dir, "Alice", "memory_add", {"text": "alice only"})
check("memory: other agents start with an empty pool",
      memory.load(isolated_dir, "Bob")["memory"] == [])
memory.apply(isolated_dir, "Bob", "memory_add", {"text": "bob only"})
alice_data = memory.load(isolated_dir, "Alice")
bob_data = memory.load(isolated_dir, "Bob")
check("memory: agents keep separate pools",
      alice_data["memory"][0]["text"] == "alice only"
      and bob_data["memory"][0]["text"] == "bob only",
      (alice_data["memory"], bob_data["memory"]))
check("memory: per-agent ids are independent",
      bob_data["memory"][0]["id"] == 1 and bob_data["next_id"] == 2,
      (bob_data["memory"][0]["id"], bob_data["next_id"]))
check("memory: separate files per agent",
      (isolated_dir / "agents" / "Alice.json").is_file()
      and (isolated_dir / "agents" / "Bob.json").is_file())


# --- 5. tools ------------------------------------------------------------
print("\n-- tools --")
tool_dir = workdir()
clock = core.TurnClock(10.0)

schema_names = {entry["function"]["name"] for entry in tools.TOOLS_SCHEMA}
check("tools: schema advertises the container, memory, chat and gov tools",
      schema_names == {"run_bash", "memory_add", "memory_update",
                       "memory_delete", "create_chat", "list_chats",
                       "read_chat", "send_message", "search_messages",
                       "leave_chat", "vote_budget", "get_budget_votes",
                       "propose_spawn", "propose_archive", "propose_to_admin",
                       "list_proposals", "read_proposal", "vote_proposal",
                       "list_agents", "read_state", "get_budget"},
      schema_names)

res = tools.execute_tool("memory_add", {"text": "via tool"}, clock,
                         "sandbox", 4, agent="Alice", state_dir=tool_dir)
stored = memory.load(tool_dir, "Alice")
check("tools: memory_add reaches state_dir",
      res.get("ok") is True and stored["memory"][0]["text"] == "via tool",
      res)
check("tools: memory result carries _meta",
      res.get("_meta", {}).get("round") == 4
      and res["_meta"].get("remaining_budget_s") is not None, res.get("_meta"))

res = tools.execute_tool("rm_rf", {}, clock, "sandbox", 1,
                         agent="Alice", state_dir=tool_dir)
check("tools: unknown tool -> error dict",
      "error" in res and res["error"].startswith("unknown tool"), res)

completed = subprocess.CompletedProcess([], 0, stdout="hello\n",
                                        stderr="err\n")
with mock.patch.object(tools.subprocess, "run",
                       return_value=completed) as run_mock:
    res = tools.execute_tool("run_bash", {"command": "echo hi"}, clock,
                             "sandbox-1", 2, agent="Alice",
                             state_dir=tool_dir)
argv = run_mock.call_args[0][0]
run_kwargs = run_mock.call_args[1]
check("tools: run_bash returns combined output",
      res.get("output") == "hello\nerr\n", res.get("output"))
check("tools: run_bash returns exit code", res.get("exit_code") == 0, res)
check("tools: short output is not marked truncated",
      "truncated_chars" not in res)
check("tools: wrapper starts with docker exec",
      argv[:2] == ["docker", "exec"], argv[:2])
check("tools: wrapper names the container", argv[2] == "sandbox-1", argv[2])
check("tools: timeout runs inside the container",
      argv[3] == "timeout" and argv[4] == "-k" and argv[5] == "2",
      argv[3:6])
check("tools: wrapper runs bash -lc",
      argv[7] == "bash" and argv[8] == "-lc", argv[7:9])
check("tools: user command is the last argv",
      argv[-1] == "echo hi", argv[-1])
check("tools: subprocess timeout is the inner timeout + 5s",
      abs(run_kwargs.get("timeout", 0.0) - (float(argv[6]) + 5.0)) <= 0.011,
      (argv[6], run_kwargs.get("timeout")))
check("tools: subprocess captures stdout/stderr",
      run_kwargs.get("capture_output") is True, run_kwargs.get("capture_output"))

long_out = subprocess.CompletedProcess([], 0, stdout="x" * 1200, stderr="")
with mock.patch.object(tools.subprocess, "run", return_value=long_out):
    res = tools.execute_tool("run_bash", {"command": "cat big"}, clock,
                             "sandbox-1", 1)
check("tools: output truncated to default 500 chars",
      len(res.get("output", "")) == 500, len(res.get("output", "")))
check("tools: truncation reports the dropped char count",
      res.get("truncated_chars") == 700, res.get("truncated_chars"))

huge_out = subprocess.CompletedProcess([], 0, stdout="y" * 9000, stderr="")
with mock.patch.object(tools.subprocess, "run", return_value=huge_out):
    res = tools.execute_tool("run_bash", {"command": "cat huge",
                                          "max_output_chars": 10 ** 9},
                             clock, "sandbox-1", 1)
check("tools: max_output_chars clamped to hard cap 8000",
      len(res.get("output", "")) == 8000, len(res.get("output", "")))
check("tools: hard-cap truncation reports dropped chars",
      res.get("truncated_chars") == 1000, res.get("truncated_chars"))

expired_clock = core.TurnClock(0.0)
with mock.patch.object(tools.subprocess, "run",
                       side_effect=AssertionError("must not run")):
    res = tools.execute_tool("run_bash", {"command": "ls"}, expired_clock,
                             "sandbox-1", 1)
check("tools: expired clock -> 'turn budget exhausted'",
      res.get("error") == "turn budget exhausted", res)
check("tools: expired clock does not spawn subprocess", "output" not in res, res)

captured = {}


def fake_run(args, **kwargs):
    captured["argv"] = list(args)
    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


with mock.patch.dict(os.environ, {"LLM_SANDBOX_DOCKER": "podman"}), \
        mock.patch.object(tools.subprocess, "run", side_effect=fake_run):
    tools.execute_tool("run_bash", {"command": "ls"}, clock, "sandbox-1", 1)
check("tools: LLM_SANDBOX_DOCKER override is argv[0]",
      captured.get("argv", [""])[0] == "podman", captured.get("argv", [])[:2])

killed = subprocess.CompletedProcess([], 124, stdout="", stderr="partial")
with mock.patch.object(tools.subprocess, "run", return_value=killed):
    res = tools.execute_tool("run_bash", {"command": "sleep 100"}, clock,
                             "sandbox-1", 1)
check("tools: timeout exit code flagged in the result",
      res.get("note") == "command killed by turn timer", res.get("note"))


# --- 6. LLMClient.chat ---------------------------------------------------
print("\n-- LLMClient.chat --")
conn = FakeHTTPConnection("127.0.0.1", 1234)
conn.response = FakeResponse([
    b"\n",
    sse_choice({"content": "Hello"}),
    sse_choice({"content": " world"}),
    sse_choice({"reasoning_content": "hidden thought"}),
    sse_choice({"tool_calls": [{"index": 0, "id": "call_a",
                                "function": {"name": "run_bash",
                                             "arguments": '{"command": '}}]}),
    sse_choice({"tool_calls": [{"index": 1, "id": "call_b",
                                "function": {"name": "memory_add",
                                             "arguments": '{"text": "x"}'}}]}),
    sse_choice({"tool_calls": [{"index": 0,
                                "function": {"arguments": '"ls"}'}}]}),
    sse_choice(None, finish="tool_calls"),
    sse(b"[DONE]"),
])
pieces = []
with mock.patch.object(llm.http.client, "HTTPConnection",
                       return_value=conn) as conn_cls:
    text, stats = llm.LLMClient("127.0.0.1", 1234).chat(
        [{"role": "user", "content": "hi"}], core.TurnClock(5.0),
        max_tokens=50, on_piece=pieces.append)

check("llm: content deltas concatenate", text == "Hello world", text)
check("llm: streamed pieces delivered to on_piece",
      pieces == ["Hello", " world"], pieces)
check("llm: content token count", stats.get("tokens") == 5, stats.get("tokens"))
check("llm: reasoning delta counted", stats.get("reasoning") == 1,
      stats.get("reasoning"))
check("llm: reasoning text kept for the log event",
      stats.get("reasoning_text") == "hidden thought",
      stats.get("reasoning_text"))
check("llm: not aborted for a completed stream",
      stats.get("aborted") is False, stats.get("aborted"))
check("llm: finish_reason captured", stats.get("finish") == "tool_calls",
      stats.get("finish"))
check("llm: ttft recorded on the first delta",
      isinstance(stats.get("ttft_s"), float), stats.get("ttft_s"))
tool_calls = stats.get("tool_calls") or []
check("llm: two tool calls accumulated by index", len(tool_calls) == 2,
      len(tool_calls))
check("llm: tool call 0 name",
      bool(tool_calls) and tool_calls[0]["function"]["name"] == "run_bash",
      tool_calls[0]["function"]["name"] if tool_calls else "")
check("llm: tool call 0 arguments merged across chunks",
      bool(tool_calls) and tool_calls[0]["function"]["arguments"]
      == '{"command": "ls"}',
      tool_calls[0]["function"]["arguments"] if tool_calls else "")
check("llm: tool call 0 keeps the fragment id",
      bool(tool_calls) and tool_calls[0]["id"] == "call_a",
      tool_calls[0]["id"] if tool_calls else "")
check("llm: tool call 1 stays separate",
      len(tool_calls) == 2
      and tool_calls[1]["function"]["name"] == "memory_add"
      and tool_calls[1]["function"]["arguments"] == '{"text": "x"}',
      tool_calls[1] if len(tool_calls) == 2 else tool_calls)
check("llm: connection explicitly closed", conn.closed)
check("llm: connection built with host, port and timeout",
      conn_cls.call_args is not None
      and conn_cls.call_args[0] == ("127.0.0.1", 1234)
      and conn_cls.call_args[1].get("timeout") == 10,
      conn_cls.call_args)
check("llm: POST /v1/chat/completions requested",
      conn.request_args is not None
      and conn.request_args[0] == "POST"
      and conn.request_args[1] == "/v1/chat/completions",
      conn.request_args[:2] if conn.request_args else None)
body = json.loads(conn.request_args[2])
check("llm: request body is streaming with max_tokens",
      body.get("stream") is True and body.get("max_tokens") == 50,
      (body.get("stream"), body.get("max_tokens")))
check("llm: socket timeout checked against the clock",
      conn.sock.timeouts and all(0.0 < t <= 1.0 for t in conn.sock.timeouts),
      conn.sock.timeouts[:3])

# The server token: sent when configured, absent otherwise.
key_conn = FakeHTTPConnection("127.0.0.1", 1234)
key_conn.response = FakeResponse([sse_choice({"content": "ok"}), sse(b"[DONE]")])
with mock.patch.object(llm.http.client, "HTTPConnection", return_value=key_conn):
    llm.LLMClient("127.0.0.1", 1234, api_key="secret-token").chat(
        [{"role": "user", "content": "hi"}], core.TurnClock(5.0))
key_headers = (key_conn.request_args[3] or {}) if key_conn.request_args else {}
check("llm: api key sent as a bearer token",
      key_headers.get("Authorization") == "Bearer secret-token", key_headers)
keyless_conn = FakeHTTPConnection("127.0.0.1", 1234)
keyless_conn.response = FakeResponse([sse_choice({"content": "ok"}), sse(b"[DONE]")])
with mock.patch.object(llm.http.client, "HTTPConnection",
                       return_value=keyless_conn):
    llm.LLMClient("127.0.0.1", 1234).chat(
        [{"role": "user", "content": "hi"}], core.TurnClock(5.0))
keyless_headers = ((keyless_conn.request_args[3] or {})
                   if keyless_conn.request_args else {})
check("llm: no Authorization header without a key",
      "Authorization" not in keyless_headers, keyless_headers)

abort_conn = FakeHTTPConnection("127.0.0.1", 1234)
abort_conn.response = SilentResponse()
with mock.patch.object(llm.http.client, "HTTPConnection",
                       return_value=abort_conn):
    abort_text, abort_stats = llm.LLMClient("127.0.0.1", 1234).chat(
        [{"role": "user", "content": "hi"}], core.TurnClock(0.03))
check("llm: silent stream until clock expiry -> aborted",
      abort_stats.get("aborted") is True, abort_stats.get("aborted"))
check("llm: aborted stream returns no text", abort_text == "", abort_text)
check("llm: aborted stream sets no finish_reason",
      abort_stats.get("finish") is None, abort_stats.get("finish"))
check("llm: abort still closes the connection", abort_conn.closed)


# --- 7. runner helpers ---------------------------------------------------
print("\n-- runner helpers --")
cfg_dir = workdir()
(cfg_dir / "cfg.json").write_text(json.dumps(
    {"seed": 1, "llm": {"host": "10.0.0.5", "port": 1111}}), encoding="utf-8")

with quiet(), chdir(cfg_dir):
    cfg_without_setup = runner.load_cfg()
check("runner: without setup.json the cfg port is used",
      cfg_without_setup["llm"]["port"] == 1111, cfg_without_setup["llm"])
check("runner: without setup.json the cfg host is kept",
      cfg_without_setup["llm"]["host"] == "10.0.0.5", cfg_without_setup["llm"])

(cfg_dir / "setup.json").write_text(json.dumps({"port": 2222}),
                                    encoding="utf-8")
with quiet(), chdir(cfg_dir):
    cfg_with_setup = runner.load_cfg()
check("runner: setup.json port overrides cfg.json",
      cfg_with_setup["llm"]["port"] == 2222, cfg_with_setup["llm"])
check("runner: setup.json host resolves to 127.0.0.1",
      cfg_with_setup["llm"]["host"] == "127.0.0.1", cfg_with_setup["llm"])
check("runner: no api_key without one in setup.json",
      "api_key" not in cfg_with_setup["llm"], cfg_with_setup["llm"])

(cfg_dir / "setup.json").write_text(
    json.dumps({"port": 2222, "api_key": "cafebabe"}), encoding="utf-8")
with quiet(), chdir(cfg_dir):
    cfg_keyed = runner.load_cfg()
check("runner: setup.json api_key reaches the llm config",
      cfg_keyed["llm"].get("api_key") == "cafebabe", cfg_keyed["llm"])

(cfg_dir / "setup.json").write_text("{not valid json", encoding="utf-8")
try:
    with quiet(), chdir(cfg_dir):
        broken_cfg = runner.load_cfg()
    broken_error = None
except Exception as exc:                      # noqa: BLE001 - report it
    broken_cfg, broken_error = None, exc
check("runner: malformed setup.json does not raise", broken_error is None,
      broken_error)
check("runner: malformed setup.json falls back to cfg port",
      bool(broken_cfg) and broken_cfg["llm"]["port"] == 1111,
      broken_cfg and broken_cfg["llm"])

# save_world / load_world round-trip.
state_dir = workdir()
saved_world = core.WorldState(round=7, agents=[
    core.AgentState("Alice", born_round=0, status="active"),
    core.AgentState("Bob", born_round=3, status="terminating"),
])
with mock.patch.object(runner, "STATE", state_dir), quiet():
    runner.save_world(saved_world)
    loaded_world = runner.load_world(
        {"agents": [{"name": "Ignored"}]})
check("runner: save_world writes state/world.json",
      (state_dir / "world.json").is_file())
check("runner: world round round-trips", loaded_world.round == 7,
      loaded_world.round)
check("runner: world agents round-trip",
      [(a.name, a.born_round, a.status) for a in loaded_world.agents]
      == [("Alice", 0, "active"), ("Bob", 3, "terminating")],
      loaded_world.agents)

empty_state = workdir()
with mock.patch.object(runner, "STATE", empty_state), quiet():
    fresh_world = runner.load_world(
        {"agents": [{"name": "Carol", "born_round": 2, "status": "active",
                     "behavior": "idle"}]})
check("runner: load_world falls back to cfg agents on first run",
      fresh_world.round == 0
      and [a.name for a in fresh_world.agents] == ["Carol"],
      (fresh_world.round, [a.name for a in fresh_world.agents]))

# A world written before AgentState.behavior was removed must still load.
legacy_state = workdir()
(legacy_state / "world.json").write_text(json.dumps({
    "round": 4,
    "agents": [{"name": "Alice", "born_round": 0, "status": "active",
                "behavior": "fast"}]}), encoding="utf-8")
with mock.patch.object(runner, "STATE", legacy_state), quiet():
    legacy_world = runner.load_world({"agents": [{"name": "Ignored"}]})
check("runner: legacy world.json with behavior still loads",
      legacy_world.round == 4
      and [a.name for a in legacy_world.agents] == ["Alice"],
      legacy_world.agents)

# Logger: JSONL events, streamed text buffer and append mode.
log_dir = workdir()
with mock.patch.object(runner, "STATE", log_dir), quiet():
    logger = runner.Logger()
    logger.round_start(1, 10.0, 5.0, ["Alice", "Bob"])
    logger.turn_start("Alice", "fast", 5.0)
    logger.turn_end(core.TurnResult("Alice", 5.0, 1.0, "done", 2))
    logger.piece("Alice", "hello")
    logger.generation("Alice", {"tokens": 2, "reasoning": 0, "ttft_s": 0.1,
                                "aborted": False, "finish": "stop"})
    logger.generation("Bob", {"tokens": 1, "reasoning": 2,
                              "reasoning_text": "hidden thought",
                              "ttft_s": 0.2, "aborted": False, "finish": "stop"})
    logger.tool("Alice", "memory_add", {"text": "hi"},
                {"ok": True, "usage_pct": 1})
    logger.round_end(1, 3.0, 10.0, [])
    logger._f.close()

check("runner: Logger writes state/log.jsonl",
      (log_dir / "log.jsonl").is_file())
records = [json.loads(line) for line in
           (log_dir / "log.jsonl").read_text(encoding="utf-8").splitlines()]
event_names = [r["event"] for r in records]
for wanted_event in ("round_start", "turn", "tool", "gen"):
    check(f"runner: Logger writes a {wanted_event} event",
          wanted_event in event_names, event_names)
check("runner: every log line is JSON with t and event",
      all("t" in record and "event" in record for record in records))
gen_event = next(r for r in records if r["event"] == "gen")
check("runner: gen event keeps text streamed via piece()",
      gen_event.get("text") == "hello", gen_event.get("text"))
reasoning_event = next((r for r in records if r["event"] == "reasoning"), None)
check("runner: reasoning logged as a separate event",
      reasoning_event is not None
      and reasoning_event.get("text") == "hidden thought"
      and reasoning_event.get("agent") == "Bob", reasoning_event)
check("runner: gen event has no reasoning text mixed into the visible text",
      reasoning_event is not None
      and all(r.get("reasoning_text") is None for r in records), records)
tool_event = next(r for r in records if r["event"] == "tool")
check("runner: tool event keeps tool name and args",
      tool_event.get("tool") == "memory_add"
      and tool_event.get("args") == {"text": "hi"},
      (tool_event.get("tool"), tool_event.get("args")))

first_count = len(records)
with mock.patch.object(runner, "STATE", log_dir), quiet():
    logger2 = runner.Logger()
    logger2.round_start(2, 10.0, 5.0, ["Bob"])
    logger2._f.close()
appended = (log_dir / "log.jsonl").read_text(encoding="utf-8").splitlines()
check("runner: Logger appends to log.jsonl",
      len(appended) == first_count + 1, (first_count, len(appended)))

# --- 8. LLMAgent: tool loop logs reasoning from tool-call iterations -----
print("\n-- LLMAgent --")


class _FakeClient:
    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def chat(self, messages, clock, **kwargs):
        self.calls += 1
        return self.script.pop(0)


class _RecordingLog:
    def __init__(self):
        self.events = []

    def piece(self, name, piece):
        pass

    def generation(self, name, st):
        self.events.append(("gen", st.get("reasoning_text", "")))

    def reasoning(self, name, text):
        self.events.append(("reasoning", text))

    def tool(self, name, tool, args, res):
        self.events.append(("tool", tool))


def _stats(**over):
    base = {"tokens": 0, "reasoning": 0, "reasoning_text": "", "aborted": False,
            "ttft_s": 0.1, "tool_calls": [], "finish": "stop"}
    base.update(over)
    return base


tool_stats = _stats(tokens=3, reasoning=1, reasoning_text="need a file first",
                    finish="tool_calls", tool_calls=[{
                        "id": "c1", "type": "function",
                        "function": {"name": "run_bash",
                                     "arguments": '{"command": "ls"}'}}])
final_stats = _stats(tokens=2)
fake_client = _FakeClient([("", tool_stats), ("done", final_stats)])
rec_log = _RecordingLog()
agent = agents.LLMAgent(
    core.AgentState("Zed"), fake_client, {"llm": {"max_tokens": 10}},
    "system", "task", "container", state_dir=str(workdir()))
with mock.patch("tools.execute_tool",
                return_value={"output": "ok", "exit_code": 0}):
    agent_result = agent.take_turn(core.TurnClock(5.0), 1, rec_log)
check("agent: tool loop runs the tool and finishes",
      agent_result.ended_by == "done" and agent_result.actions == 1,
      (agent_result.ended_by, agent_result.actions))
check("agent: reasoning from a tool-call iteration is logged",
      ("reasoning", "need a file first") in rec_log.events, rec_log.events)
check("agent: tool call logged", ("tool", "run_bash") in rec_log.events,
      rec_log.events)
check("agent: final generation logged after the tool loop",
      rec_log.events[-1][0] == "gen", rec_log.events)


# --- 9. Chat tools: schema, dispatch and the notification snapshot -------
print("\n-- chat tools --")
chat_names = {entry["function"]["name"] for entry in tools.TOOLS_SCHEMA}
for wanted in social.TOOL_NAMES:
    check(f"tools: schema advertises {wanted}", wanted in chat_names, sorted(chat_names))

chat_state = workdir()
chat_clock = core.TurnClock(20.0)
roster = ["Alice", "Bob", "Carol"]
created = tools.execute_tool("create_chat", {"participants": ["Bob"], "title": "chat"},
                             chat_clock, "container", 1, agent="Alice",
                             state_dir=str(chat_state), known_agents=roster)
check("tools: create_chat routed to social", "chat_id" in created, created)
sent = tools.execute_tool("send_message",
                          {"chat_id": created["chat_id"], "content": "hello"},
                          chat_clock, "container", 1, agent="Alice",
                          state_dir=str(chat_state), known_agents=roster)
check("tools: send_message routed to social", "msg_id" in sent, sent)
listing = tools.execute_tool("list_chats", {}, chat_clock, "container", 1,
                             agent="Bob", state_dir=str(chat_state),
                             known_agents=roster)
check("tools: list_chats sees the unread message",
      listing["chats"][0]["unread"] == 1, listing)

class _CapturingClient:
    def __init__(self):
        self.messages = None

    def chat(self, messages, clock, **kwargs):
        self.messages = messages
        return "", _stats(tokens=1)


capture = _CapturingClient()
notified = agents.LLMAgent(core.AgentState("Bob"), capture, {"llm": {}},
                           "SYSTEM", "TASK", "container",
                           state_dir=str(chat_state),
                           agent_names=["Alice", "Bob"])
notified.take_turn(core.TurnClock(10.0), 1, _RecordingLog())
system_text = capture.messages[0]["content"]
check("agent: unread chats are in the system message",
      "Unread chats:" in system_text and "DM from Alice" in system_text,
      system_text[-160:])
check("agent: the roster is kept for chat validation",
      notified._agent_names == ["Alice", "Bob"], notified._agent_names)


# --- 10. GOV: budget votes, proposals and the round wiring ----------------
print("\n-- gov --")
gov_state = workdir()
gov_cfg = {"seed": 3, "budget": {"total_pool_s": 300.0, "mrot_s": 20.0},
           "gov": {"proposal_window_rounds": 10}}
gov_states = [core.AgentState("Alice"), core.AgentState("Bob"),
              core.AgentState("Carol")]
gov_clock = core.TurnClock(50.0)
roster = [s.name for s in gov_states]

voted = tools.execute_tool("vote_budget", {"names": ["Bob"]}, gov_clock,
                           "container", 1, agent="Alice",
                           state_dir=str(gov_state), cfg=gov_cfg,
                           agent_states=gov_states)
check("gov: vote_budget tool records the vote", voted.get("ok") is True, voted)
votes = tools.execute_tool("get_budget_votes", {}, gov_clock, "container", 1,
                           agent="Bob", state_dir=str(gov_state), cfg=gov_cfg,
                           agent_states=gov_states)
check("gov: get_budget_votes shows percentages summing to 100",
      abs(sum(votes["percentages"].values()) - 100.0) < 0.2,
      votes["percentages"])
check("gov: vote is anonymous from the other side",
      votes.get("your_vote") is None, votes.get("your_vote"))

props = tools.execute_tool("propose_archive",
                           {"target_name": "Carol", "reason": "quiet"},
                           gov_clock, "container", 2, agent="Alice",
                           state_dir=str(gov_state), cfg=gov_cfg,
                           agent_states=gov_states)
check("gov: propose_archive returns an id and closing round",
      "proposal_id" in props and "closes_round" in props, props)
voted2 = tools.execute_tool("vote_proposal",
                            {"proposal_id": props["proposal_id"],
                             "decision": "yes"}, gov_clock, "container", 2,
                            agent="Bob", state_dir=str(gov_state),
                            cfg=gov_cfg, agent_states=gov_states)
check("gov: vote_proposal records a yes", voted2.get("ok") is True, voted2)
listing = tools.execute_tool("list_proposals", {}, gov_clock, "container", 2,
                             agent="Bob", state_dir=str(gov_state),
                             cfg=gov_cfg, agent_states=gov_states)
check("gov: open proposal listed with counts",
      listing["proposals"] and listing["proposals"][0]["yes"] == 2,
      listing["proposals"])

# Round budgets come from the previous round's votes (round 2 <- round 1).
run_world = core.WorldState(round=2, agents=gov_states)
run_log = RecordingLog()
run_agents = [FakeAgent("Alice"), FakeAgent("Bob"), FakeAgent("Carol")]
run_report = round_mod.run_round(run_world, run_agents, gov_cfg, run_log,
                                 state_dir=str(gov_state))
clocks = {a.name: a.clocks[0].budget_s for a in run_agents}
check("gov: voted agent gets a larger budget",
      clocks["Bob"] > clocks["Alice"] and clocks["Bob"] > clocks["Carol"],
      clocks)
check("gov: budgets still sum to the pool",
      abs(sum(clocks.values()) - 300.0) < 0.05, clocks)
check("gov: round report uses the allocated pool",
      abs(run_report.pool_s - 300.0) < 0.05, run_report.pool_s)


# --- 11. GOV: events and open proposals in the system message ------------
gov_state2 = workdir()
window_cfg = {"seed": 3, "budget": {"total_pool_s": 300.0, "mrot_s": 20.0},
              "gov": {"proposal_window_rounds": 0}, "llm": {}}
states2 = [core.AgentState("Alice"), core.AgentState("Bob"),
           core.AgentState("Carol")]
accepted = gov.propose_archive(str(gov_state2), "Alice", 2, "Carol", "quiet",
                               {s.name: s.status for s in states2}, window=0)
gov.vote_proposal(str(gov_state2), "Bob", accepted["proposal_id"], "yes")
gov.close_round(str(gov_state2), [s.name for s in states2], 2)
world2 = core.WorldState(round=3, agents=states2)
applied = gov.begin_round(str(gov_state2), world2, 3, window_cfg)
check("gov: passed archive is applied at round start",
      any("terminating" in a.status for a in world2.agents) and applied, applied)
gov.propose_spawn(str(gov_state2), "Bob", 3, "helper", [s.name for s in states2],
                  300, 20, window=10)

capture2 = _CapturingClient()
gov_agent = agents.LLMAgent(core.AgentState("Alice"), capture2, window_cfg,
                            "SYSTEM", "TASK", "container",
                            state_dir=str(gov_state2), agent_names=roster,
                            agent_states=states2)
gov_agent.take_turn(core.TurnClock(42.0), 3, _RecordingLog())
system_text = capture2.messages[0]["content"]
user_text = capture2.messages[1]["content"]
check("gov: events of the round reach the system message",
      "Events since your last turn:" in system_text
      and "applied:" in system_text, system_text[-200:])
check("gov: open proposals reach the system message",
      "Open proposals:" in system_text, system_text[-200:])
check("gov: the agent sees its budget in the turn message",
      "Your budget: 42.0s" in user_text, user_text[:120])


# --- 12. State tools: roster, round summary, turn clock -------------------
state_dir3 = workdir()
states3 = [core.AgentState("Alice", born_round=0),
           core.AgentState("Bob", born_round=2, status="terminating")]
state_cfg = {"budget": {"total_pool_s": 300.0, "mrot_s": 20.0}, "llm": {},
             "gov": {"proposal_window_rounds": 10}}
clock3 = core.TurnClock(7.0)
roster = tools.execute_tool("list_agents", {}, clock3, "c", 2, agent="Alice",
                            state_dir=str(state_dir3), cfg=state_cfg,
                            agent_states=states3)
check("state: list_agents returns real names, birth round and status",
      [(a["name"], a["born_round"], a["status"]) for a in roster["agents"]]
      == [("Alice", 0, "active"), ("Bob", 2, "terminating")], roster)
turn = tools.execute_tool("get_budget", {}, clock3, "c", 2, agent="Alice",
                          state_dir=str(state_dir3), cfg=state_cfg,
                          agent_states=states3)
check("state: get_budget reports remaining/elapsed of the turn",
      turn["remaining_s"] <= 7.0 and turn["elapsed_s"] >= 0.0, turn)
summary = tools.execute_tool("read_state", {}, clock3, "c", 2, agent="Alice",
                             state_dir=str(state_dir3), cfg=state_cfg,
                             agent_states=states3)
check("state: read_state summarizes the round",
      summary["round"] == 2 and summary["pool_total"] == 300.0
      and summary["active"] == 1 and summary["terminating"] == 1
      and isinstance(summary["unread_chats"], dict)
      and "open_proposals" in summary and summary["your_budget_s"] == 7.0,
      summary)


# --- summary -------------------------------------------------------------
print()
if failures:
    print(f"FAILED: {len(failures)}/{len(checks)} -> {failures}")
    sys.exit(1)
print(f"all runtime checks passed ({len(checks)} checks)")
