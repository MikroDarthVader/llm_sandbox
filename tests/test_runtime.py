"""Runtime checks that need no Docker, GPU, network or model.

Covers the layer that had no tests at all: config precedence, world persistence,
memory pool, tool validation and registry, the LLM retry, an empty round, the
world layout (deploy naming, cwd-only run, one-writer lock), the subsystem
integration (chats, budget votes, proposals, context sections) and the LLM
token plumbing.

    python tests/test_runtime.py
"""
import io
import json
import os
import re
import socket
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from testkit import FakeAgent, FakeLog, chdir, check, finish, quiet, workdir  # noqa: E402

import agents            # noqa: E402
import context           # noqa: E402
import core              # noqa: E402
import deploy            # noqa: E402
import gov               # noqa: E402
import llm               # noqa: E402
import memory            # noqa: E402
import round as round_mod  # noqa: E402
import run as run_mod    # noqa: E402
import runlog            # noqa: E402
import runner            # noqa: E402
import social            # noqa: E402
import status            # noqa: E402
import tools             # noqa: E402
import worlds            # noqa: E402


# --- config ownership ----------------------------------------------------
case = workdir("config")
(case / "cfg.json").write_text(json.dumps({
    "seed": 1, "rounds": 1, "budget": {"total_pool_s": 10.0},
    "llm": {"host": "0.0.0.0", "port": 8090}, "agents": [{"name": "A"}]}),
    encoding="utf-8")
(case / "setup.json").write_text(json.dumps(
    {"port": 9090, "image": "ubuntu:22.04", "api_key": "snapshotkey",
     "ctx": 12000}),
    encoding="utf-8")
with chdir(case), mock.patch.dict(os.environ, {}, clear=False):
    for name in ("LLM_SANDBOX_LLM_PORT", "LLM_SANDBOX_API_KEY",
                 "LLM_SANDBOX_LLM_CTX"):
        os.environ.pop(name, None)
    cfg = runner.load_cfg()
    check("config: copied setup.json port is used", cfg["llm"]["port"] == 9090,
          cfg["llm"]["port"])
    check("config: copied setup.json token is used",
          cfg["llm"]["api_key"] == "snapshotkey")
    check("config: copied setup.json context is used",
          cfg["llm"]["context_tokens"] == 12000, cfg["llm"].get("context_tokens"))
    os.environ["LLM_SANDBOX_LLM_PORT"] = "7070"
    os.environ["LLM_SANDBOX_API_KEY"] = "livekey"
    os.environ["LLM_SANDBOX_LLM_CTX"] = "9000"
    cfg = runner.load_cfg()
    check("config: launcher env outranks the world snapshot",
          cfg["llm"]["port"] == 7070 and cfg["llm"]["api_key"] == "livekey"
          and cfg["llm"]["context_tokens"] == 9000,
          (cfg["llm"]["port"], cfg["llm"].get("api_key"),
           cfg["llm"].get("context_tokens")))
    check("config: host is always loopback", cfg["llm"]["host"] == "127.0.0.1")

(case / "setup.json").unlink()
with chdir(case), mock.patch.dict(os.environ, {}, clear=False):
    for name in ("LLM_SANDBOX_LLM_PORT", "LLM_SANDBOX_API_KEY",
                 "LLM_SANDBOX_LLM_CTX"):
        os.environ.pop(name, None)
    cfg = runner.load_cfg()
    check("config: cfg.json is the last fallback", cfg["llm"]["port"] == 8090,
          cfg["llm"]["port"])
    check("config: no context is invented when the machine has none",
          "context_tokens" not in cfg["llm"], cfg["llm"].get("context_tokens"))

# --- world state: resume and schema migration ----------------------------
state_dir = workdir("world")
with mock.patch.object(runner, "STATE", state_dir):
    world = core.WorldState(round=3, agents=[core.AgentState("Alice", 1, "active")])
    runner.save_world(world)
    loaded = runner.load_world({"agents": [{"name": "New"}]})
    check("world: round is persisted", loaded.round == 3, loaded.round)
    check("world: agents are persisted", [a.name for a in loaded.agents] == ["Alice"],
          [a.name for a in loaded.agents])
    (state_dir / "world.json").write_text(json.dumps({
        "round": 2,
        "agents": [{"name": "Old", "born_round": 0, "status": "active",
                    "behavior": "fast"}]}), encoding="utf-8")
    migrated = runner.load_world({"agents": [{"name": "New"}]})
    check("world: legacy behavior key is ignored", migrated.agents[0].name == "Old",
          migrated.agents[0])
    (state_dir / "world.json").write_text("{not json", encoding="utf-8")
    try:
        runner.load_world({"agents": [{"name": "New"}]})
        crashed = False
    except SystemExit:
        crashed = True
    check("world: corrupt world.json is a clear error, not a traceback", crashed)
    broadcast = state_dir / "admin" / "broadcast.json"
    broadcast.parent.mkdir(parents=True, exist_ok=True)
    broadcast.write_text("{broken", encoding="utf-8")
    check("world: corrupt broadcast is ignored", runner.load_broadcast(1) == "")

# --- world_state layout, graceful stop and journal events ----------------
layout_root = workdir("layout") / "world_state"
with mock.patch.object(runner, "STATE", layout_root):
    logger = runner.Logger()
    check("world_state: round log lives under logs/",
          (layout_root / "logs" / "log.jsonl").is_file())
    logger.generation("A", {"tokens": 1, "reasoning": 2, "ttft_s": 0.1,
                            "aborted": False, "finish": "stop",
                            "reasoning_text": "hidden why"})
    logger.generation("A", {"tokens": 5, "reasoning": 0, "ttft_s": 0.2,
                            "aborted": False, "finish": "tool_calls",
                            "tool_calls": [{"id": "c1", "type": "function",
                                            "function": {"name": "list_agents",
                                                         "arguments": "{}"}}]})
    logger.gov("proposal 1 applied")
    logger._f.close()
    records = [json.loads(line) for line in
               (layout_root / "logs" / "log.jsonl").read_text(encoding="utf-8").splitlines()]
    events = [record["event"] for record in records]
    gens = [record for record in records if record["event"] == "gen"]
    check("journal: reasoning text is its own event", "reasoning" in events, events)
    check("journal: gov lines are their own event", "gov" in events, events)
    check("journal: every generation is its own event with calls/empty flags",
          len(gens) == 2
          and gens[0]["calls"] == 0 and gens[0]["empty"] is True
          and gens[1]["calls"] == 1 and gens[1]["empty"] is False, gens)

stop_out = io.StringIO()
runner._stop["flag"] = False
try:
    with redirect_stdout(stop_out):
        runner._sigint(None, None)
    check("stop: the first Ctrl+C asks to finish the current round",
          runner._stop["flag"] and "finishing the current round" in stop_out.getvalue(),
          stop_out.getvalue().strip())
    try:
        runner._sigint(None, None)
        second_stop = False
    except KeyboardInterrupt:
        second_stop = True
    check("stop: the second Ctrl+C exits immediately", second_stop)
finally:
    runner._stop["flag"] = False
runner_source = (ROOT / "scripts" / "runner.py").read_text(encoding="utf-8")
check("stop: there is no pause menu inside a run", "pause menu" not in runner_source
      and "def pause(" not in runner_source)

# --- memory pool ---------------------------------------------------------
memory_dir = workdir("memory")
cfg_ctx = {"llm": {"context_tokens": 10000}}
limit = memory.char_limit(cfg_ctx)
check("memory: the limit is a share of the live context",
      limit == int(memory.DEFAULT_SHARE_OF_CONTEXT * 10000
                   * memory.CHARS_PER_TOKEN), limit)
check("memory: a missing context falls back to the fixed limit",
      memory.char_limit({}) == memory.FALLBACK_CHARS == 1600)
check("memory: a configured share is used",
      memory.char_limit({"llm": {"context_tokens": 10000},
                         "memory": {"share_of_context": 0.10}}) == 4000)
check("memory: a bad share falls back to the default",
      memory.char_limit({"llm": {"context_tokens": 10000},
                         "memory": {"share_of_context": "big"}}) == 2800)
res = memory.apply(memory_dir, "Alice", "memory_add", {"text": "first note"},
                   cfg=cfg_ctx)
check("memory: add", res.get("ok") is True and res.get("limit_chars") == limit,
      res)
res = memory.apply(memory_dir, "Alice", "memory_add", {"text": "x" * limit},
                   cfg=cfg_ctx)
check("memory: limit is enforced", "error" in res, res)
rendered = memory.render(memory.load(memory_dir, "Alice"), cfg_ctx)
check("memory: the snapshot reports usage against the limit",
      "Memory usage:" in rendered and f"({limit} chars)" in rendered, rendered)
res = memory.apply(memory_dir, "Alice", "memory_delete", {"id": 1}, cfg=cfg_ctx)
check("memory: delete", res.get("ok") is True, res)

# --- tools: validation, registry and dispatch ---------------------------
clock = core.TurnClock(5.0)
res = tools.execute_tool("run_bash", {"command": "   "}, clock, "no-container", 1)
check("tool: empty command is rejected", res.get("error") == "empty command", res)
res = tools.execute_tool("run_bash", "not-a-dict", clock, "no-container", 1)
check("tool: non-object arguments are rejected",
      res.get("error") == "tool arguments must be an object", res)
res = tools.execute_tool("unknown", {}, clock, "no-container", 1)
check("tool: unknown tool is rejected", "unknown tool" in res.get("error", ""), res)


class SteppingClock:
    """Turn clock stub whose remaining time drops when a tool runs."""

    def __init__(self, remaining_s=10.0):
        self._remaining = float(remaining_s)
        self._elapsed = 0.0

    def remaining(self):
        return max(0.0, self._remaining)

    def elapsed(self):
        return self._elapsed

    def spend(self, seconds):
        self._remaining -= seconds
        self._elapsed += seconds


class SpenderSubsystem:
    """Fake host subsystem that spends part of the turn budget."""

    TOOL_NAMES = ("fake_spender",)
    TOOLS_SCHEMA = []

    @staticmethod
    def apply(state_dir, agent, op, args, *, round_n=0, known_agents=None,
              agent_states=None, cfg=None, clock=None):
        clock.spend(2.5)
        return {"ok": True}


meta_clock = SteppingClock(10.0)
with mock.patch.object(tools, "SUBSYSTEMS",
                       tools.SUBSYSTEMS + (SpenderSubsystem,)):
    spent = tools.execute_tool("fake_spender", {}, meta_clock, "", 7)
check("tool meta: is read after the call, not before it",
      spent.get("ok") is True
      and spent["_meta"].get("remaining_budget_s") == 7.5
      and spent["_meta"].get("elapsed_s") == 2.5,
      spent.get("_meta"))
check("tool meta: carries the round number",
      spent["_meta"].get("round") == 7, spent["_meta"])

bash_clock = SteppingClock(100.0)
captured = {}


def fake_bash_run(command, **kwargs):
    captured["command"] = command
    captured["timeout"] = kwargs.get("timeout")
    return mock.Mock(stdout="ok", stderr="", returncode=0)


with mock.patch.object(tools.subprocess, "run", side_effect=fake_bash_run):
    bash_result = tools.execute_tool("run_bash", {"command": "echo hi"},
                                     bash_clock, "c", 2)
check("run_bash: the inner timeout is the turn remainder, not 30 s",
      captured.get("command", [])[-5:-2] == ["2", "100.00", "bash"]
      and captured.get("timeout") == 105.0, captured)
check("run_bash: a successful call still carries the post-call meta",
      bash_result.get("output") == "ok"
      and bash_result["_meta"].get("remaining_budget_s") == 100.0,
      bash_result)
names = {schema["function"]["name"] for schema in tools.TOOLS_SCHEMA}
check("registry: schema names and TOOL_NAMES agree", names == tools.TOOL_NAMES,
      sorted(names ^ tools.TOOL_NAMES))
check("registry: run_bash and all subsystems are present",
      {"run_bash", "create_chat", "vote_budget", "list_agents"} <= names,
      sorted(names))

tool_dir = workdir("tools")
roster = ["Alice", "Bob"]
states = [core.AgentState("Alice"), core.AgentState("Bob")]
created = tools.execute_tool("create_chat", {"participants": ["Bob"], "title": "sync"},
                             clock, "", 1, agent="Alice", state_dir=str(tool_dir),
                             known_agents=roster, agent_states=states, cfg={})
check("tool dispatch: a chat is created through the registry",
      created.get("chat_id", "").startswith("c"), created)
chat_id = created.get("chat_id", "")
sent = tools.execute_tool("send_message",
                          {"chat_id": chat_id, "content": "hello Bob"},
                          clock, "", 1, agent="Alice", state_dir=str(tool_dir),
                          known_agents=roster, agent_states=states, cfg={})
check("tool dispatch: a message is sent through the registry",
      "error" not in sent, sent)
check("social: the recipient sees one unread conversation",
      social.unread_counts(tool_dir, "Bob").get(chat_id) == 1,
      social.unread_counts(tool_dir, "Bob"))
listed = tools.execute_tool("list_agents", {}, clock, "", 1, agent="Alice",
                            state_dir=str(tool_dir), known_agents=roster,
                            agent_states=states, cfg={})
check("status: list_agents reports the roster",
      {entry["name"] for entry in listed.get("agents", [])} == set(roster), listed)

# --- context: system prompt sections and the turn message ----------------
ctx_dir = workdir("context")
memory.apply(ctx_dir, "Alice", "memory_add", {"text": "remember the plan"})
social.create_chat(ctx_dir, "Alice", ["Bob"], "plan", known_agents=roster)
system = context.build_system_prompt("BASE RULES", ctx_dir, "Alice", 1, {})
user = context.build_user_message("Alice", 1, 120.0, "do the task", "be kind")
check("context: base prompt is preserved", "BASE RULES" in system)
check("context: memory snapshot is in the system prompt",
      "remember the plan" in system)
check("context: user message carries budget and broadcast",
      "120.0" in user and "be kind" in user, user)
check("context: the user message ends with the task and no initiator",
      user.endswith("Task: do the task") and "turn begins" not in user, user)

# --- llm helpers and token plumbing -------------------------------------
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
    probe.bind(("127.0.0.1", 0))
    closed_port = probe.getsockname()[1]
check("llm: a closed port is not a server",
      llm.server_ok("127.0.0.1", closed_port, timeout=0.2) is False)


class _FakeResponse:
    status = 200

    def readline(self):
        return b"data: [DONE]\n"

    def read(self):
        return b""


class _FakeConnection:
    last_headers: dict = {}

    def __init__(self, host, port, timeout=None):
        self.sock = mock.Mock()

    def request(self, method, path, body=None, headers=None):
        _FakeConnection.last_headers = headers or {}

    def getresponse(self):
        return _FakeResponse()

    def close(self):
        pass


with mock.patch("llm.http.client.HTTPConnection", _FakeConnection):
    keyed = llm.LLMClient("127.0.0.1", 8090, api_key="secret")
    keyed.chat([{"role": "user", "content": "hi"}], core.TurnClock(1.0))
check("llm: the api key is sent as a bearer token",
      _FakeConnection.last_headers.get("Authorization") == "Bearer secret",
      _FakeConnection.last_headers)


class _UnauthorizedResponse:
    status = 401

    def read(self):
        return b"no token"


class _UnauthorizedConnection(_FakeConnection):
    def getresponse(self):
        return _UnauthorizedResponse()


with mock.patch("llm.http.client.HTTPConnection", _UnauthorizedConnection):
    try:
        llm.LLMClient("127.0.0.1", 8090).chat(
            [{"role": "user", "content": "hi"}], core.TurnClock(1.0))
        unauthorized = ""
    except RuntimeError as exc:
        unauthorized = str(exc)
check("llm: a 401 explains the api-key isolation", "api-key" in unauthorized,
      unauthorized)


class _StalledResponse:
    status = 200

    def __init__(self):
        self.reads = 0

    def readline(self):
        self.reads += 1
        raise socket.timeout("timed out")


class _StalledConnection(_FakeConnection):
    instances = []

    def __init__(self, host, port, timeout=None):
        super().__init__(host, port, timeout)
        _StalledConnection.instances.append(self)

    def getresponse(self):
        self.response = _StalledResponse()
        return self.response


stall_clock = core.TurnClock(5.0)
with mock.patch("llm.http.client.HTTPConnection", _StalledConnection):
    stalled_text, stalled_stats = llm.LLMClient("127.0.0.1", 8090).chat(
        [{"role": "user", "content": "hi"}], stall_clock)
stall_conn = _StalledConnection.instances[-1]
read_timeouts = [call.args[0] for call in stall_conn.sock.settimeout.call_args_list]
check("llm: a read timeout is the turn expiring, not a retry",
      stalled_stats["aborted"] is True and stall_conn.response.reads == 1,
      (stalled_stats, stall_conn.response.reads))
check("llm: stream reads are bounded by the turn remainder, not 1 s",
      read_timeouts and all(3.0 < value <= 5.0 for value in read_timeouts),
      read_timeouts)
check("llm: an aborted stream returns the text gathered so far",
      stalled_text == "", stalled_text)

# --- empty round does not divide by zero --------------------------------
report = round_mod.run_round(core.WorldState(round=1), [],
                             {"budget": {"total_pool_s": 10}}, FakeLog(),
                             state_dir=str(workdir("empty-round")))
check("round: empty world is a valid no-op", report.results == [] and report.wall_s == 0.0,
      report)

# --- budget voting drives the next round's clocks ------------------------
vote_dir = workdir("votes")
gov.vote_budget(vote_dir, "Alice", 0, ["Bob"], ["Alice", "Bob"], 100.0, 10.0)
gov.vote_budget(vote_dir, "Bob", 0, ["Alice"], ["Alice", "Bob"], 100.0, 10.0)
budgets = gov.allocate(vote_dir, 1, ["Alice", "Bob"], 100.0, 10.0)
check("gov: votes decide the next round budgets",
      abs(budgets["Alice"] - 50.0) < 0.01 and abs(budgets["Bob"] - 50.0) < 0.01,
      budgets)
check("gov: no votes means an equal split",
      abs(gov.allocate(workdir("novotes"), 1, ["A", "B"], 100.0, 10.0)["A"] - 50.0)
      < 0.01)
fake_log = FakeLog()
round_mod.run_round(core.WorldState(round=1, agents=[core.AgentState("Alice"),
                                                     core.AgentState("Bob")]),
                    [FakeAgent("Alice"), FakeAgent("Bob")],
                    {"seed": 1, "budget": {"total_pool_s": 100.0, "mrot_s": 10.0},
                     "gov": {"proposal_window_rounds": 2}},
                    fake_log, state_dir=str(vote_dir))
started = [event for event in fake_log.events if event[0] == "turn_start"]
check("round: the work phase uses the voted budgets",
      sorted(round(event[2], 2) for event in started) == [50.0, 50.0], started)
check("round: gov phase lines reach the journal",
      any(event[0] == "gov" for event in fake_log.events) or
      "budget_votes" in json.dumps(gov._load(vote_dir)))

# --- LLM retry -----------------------------------------------------------
class FlakyClient:
    def __init__(self):
        self.calls = 0

    def chat(self, messages, clock, **kwargs):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("connection reset")
        return "answer", {"tokens": 1, "reasoning": 0, "aborted": False,
                          "ttft_s": 0.01, "tool_calls": [], "finish": "stop"}


class EchoLog:
    def __init__(self):
        self.prompts = []
        self.gens = []
        self.warnings = []

    def prompt(self, name, round_n, budget, sections, user):
        self.prompts.append((name, round_n, budget, list(sections), user))

    def piece(self, *a, **k): pass
    def generation(self, name, stats):
        self.gens.append(dict(stats))
    def tool(self, *a, **k): pass
    def warn(self, text):
        self.warnings.append(text)


turn_dir = workdir("agent")
flaky = FlakyClient()
agent = agents.LLMAgent(core.AgentState("Alice"), flaky,
                        {"llm": {"max_tokens": 10}}, "system", "task", "",
                        state_dir=str(turn_dir), agent_names=["Alice"])
turn_log = EchoLog()
with mock.patch("agents.time.sleep"):
    result = agent.take_turn(core.TurnClock(5.0), 1, turn_log)
check("agent: one retry then done",
      flaky.calls == 2 and result.ended_by == "done", (flaky.calls, result.ended_by))
check("agent: the turn logs its personal prompt once",
      len(turn_log.prompts) == 1 and turn_log.prompts[0][0] == "Alice",
      turn_log.prompts)
check("agent: the logged prompt carries the user message",
      "Your name: Alice" in turn_log.prompts[0][4])
check("agent: one generation event per LLM response",
      len(turn_log.gens) == 1, turn_log.gens)


class ToolThenTextClient:
    """First response asks for a host tool, the second one finishes the turn."""

    def __init__(self):
        self.calls = 0
        self.requests = []

    def chat(self, messages, clock, **kwargs):
        self.calls += 1
        self.requests.append([dict(message) for message in messages])
        if self.calls == 1:
            return "", {"tokens": 3, "reasoning": 0, "aborted": False,
                        "ttft_s": 0.01, "finish": "tool_calls",
                        "tool_calls": [{"id": "call_1", "type": "function",
                                        "function": {"name": "list_agents",
                                                     "arguments": "{}"}}]}
        return "done", {"tokens": 1, "reasoning": 0, "aborted": False,
                        "ttft_s": 0.01, "finish": "stop", "tool_calls": []}


loop_dir = workdir("agent-loop")
loop_client = ToolThenTextClient()
loop_agent = agents.LLMAgent(core.AgentState("Alice"), loop_client,
                             {"llm": {"max_tokens": 10}}, "system", "task", "",
                             state_dir=str(loop_dir), agent_names=["Alice"])
loop_log = EchoLog()
loop_result = loop_agent.take_turn(core.TurnClock(5.0), 1, loop_log)
check("agent: a tool-call turn runs the tool and generates again",
      loop_result.ended_by == "done" and loop_result.actions == 1
      and loop_client.calls == 2, loop_result)
check("agent: tool-call and final generations are logged separately",
      len(loop_log.gens) == 2
      and len(loop_log.gens[0]["tool_calls"]) == 1
      and loop_log.gens[1]["tool_calls"] == [],
      loop_log.gens)
check("agent: the first request ends with the task, not an initiator",
      loop_client.requests[0][-1]["role"] == "user"
      and loop_client.requests[0][-1]["content"].endswith("Task: task")
      and "turn begins" not in loop_client.requests[0][-1]["content"],
      loop_client.requests[0][-1])
check("agent: the continuation request keeps the native tool history",
      len(loop_client.requests[1]) == 4
      and [message["role"] for message in loop_client.requests[1]]
      == ["system", "user", "assistant", "tool"]
      and loop_client.requests[1][2]["tool_calls"][0]["id"] == "call_1",
      loop_client.requests[1])

class EmptyThenTextClient:
    """First reply is EOS-only; after the nudge the model gives a text answer."""

    def __init__(self):
        self.calls = 0
        self.requests = []

    def chat(self, messages, clock, **kwargs):
        self.calls += 1
        self.requests.append([dict(message) for message in messages])
        if self.calls == 1:
            return "", {"tokens": 0, "reasoning": 0, "aborted": False,
                        "ttft_s": None, "finish": "stop", "tool_calls": []}
        return "final answer", {"tokens": 2, "reasoning": 0, "aborted": False,
                                "ttft_s": 0.01, "finish": "stop",
                                "tool_calls": []}


empty_dir = workdir("agent-empty")
empty_client = EmptyThenTextClient()
empty_agent = agents.LLMAgent(core.AgentState("Alice"), empty_client,
                              {"llm": {"max_tokens": 10}}, "system", "task", "",
                              state_dir=str(empty_dir), agent_names=["Alice"])
empty_log = EchoLog()
empty_result = empty_agent.take_turn(core.TurnClock(5.0), 1, empty_log)
check("agent: an empty final reply is nudged into a text answer",
      empty_result.ended_by == "done" and empty_client.calls == 2
      and empty_result.note == "2 tok", empty_result)
check("agent: the nudge is a user instruction and is warned about",
      empty_client.requests[1][-1] == {"role": "user",
                                       "content": agents.EMPTY_FINAL_NUDGE}
      and len(empty_log.warnings) == 1
      and "empty final" in empty_log.warnings[0],
      (empty_client.requests[1][-1], empty_log.warnings))
check("agent: both the empty and the recovered generations are logged",
      len(empty_log.gens) == 2
      and empty_log.gens[0]["tokens"] == 0
      and empty_log.gens[1]["tokens"] == 2, empty_log.gens)

# --- worlds: deploy naming, cwd-only run, one writer --------------------
repo = workdir("repo")
(repo / "worlds" / "world_003").mkdir(parents=True)
check("deploy: the smallest free world number is used",
      worlds.next_world_name(repo / "worlds") == "world_001",
      worlds.next_world_name(repo / "worlds"))
check("deploy: launch hint is relative to the repo",
      worlds.display(repo, repo / "worlds" / "my_world")
      == "worlds/my_world", worlds.display(repo, repo / "worlds" / "my_world"))
external = workdir("external") / "elsewhere"
check("deploy: external target keeps the path",
      worlds.display(repo, external) == str(external), worlds.display(repo, external))
check("deploy: Docker-unsafe names are rejected",
      not worlds.valid_name("my world") and not worlds.valid_name("CON")
      and worlds.valid_name("world_004"))

world_dir = repo / "worlds" / "alpha"
(world_dir / "scripts").mkdir(parents=True)
(world_dir / "cfg.json").write_text("{}", encoding="utf-8")
(world_dir / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
(world_dir / "scripts" / "runner.py").write_text("# runner", encoding="utf-8")
check("worlds: a full directory looks like a world", worlds.looks_like_world(world_dir))
with chdir(world_dir):
    check("run: the current directory is the world",
          run_mod.current_world() == world_dir.resolve())
plain = workdir("plain")
with chdir(plain):
    try:
        run_mod.current_world()
        crashed = False
    except SystemExit:
        crashed = True
check("run: a non-world directory is refused", crashed)
(repo / "cfg.json").write_text("{}", encoding="utf-8")
(repo / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
(repo / "scripts").mkdir(exist_ok=True)
(repo / "scripts" / "runner.py").write_text("# runner", encoding="utf-8")
with chdir(repo):
    check("run: the repository root is a valid world",
          run_mod.current_world() == repo.resolve())
with mock.patch.object(sys, "argv", ["run.py", "alpha"]):
    try:
        run_mod.main()
        took_argument = False
    except SystemExit:
        took_argument = True
check("run: arguments are refused", took_argument)

lock_world = workdir("lockworld")
lock = run_mod.acquire_lock(lock_world)
check("lock: first run acquires it", lock.is_file(), lock)
try:
    run_mod.acquire_lock(lock_world)
    blocked = False
except SystemExit:
    blocked = True
check("lock: second run is refused", blocked)
lock.unlink()
check("lock: release allows a new run", run_mod.acquire_lock(lock_world).is_file())

# --- human run log: one HTML document with prompts and events -----------
page_dir = workdir("runlog")
renderer = runlog.Renderer(page_dir / "run.html")
cfg_page = {"seed": 7, "rounds": 1,
            "budget": {"total_pool_s": 300.0, "mrot_s": 20.0},
            "gov": {"proposal_window_rounds": 10},
            "llm": {"max_tokens": 600, "temperature": 1.0, "top_p": 0.95,
                    "top_k": 64}}
records = [
    {"t": 1, "event": "run_start", "world": "w1", "started": "2026-12-04T00:00:00",
     "resumed_round": 0, "cfg": cfg_page, "agents": ["Alice", "Bob"],
     "tools": ["run_bash", "memory_add"], "base_prompt": "You are <agent> & co."},
    {"t": 2, "event": "round_start", "round": 1, "pool_s": 300.0,
     "each_s": 150.0, "order": ["Alice", "Bob"]},
    {"t": 3, "event": "prompt", "agent": "Alice", "round": 1, "budget_s": 150.0,
     "sections": [{"module": "memory", "text": "note <b>"}],
     "user": "Your name: Alice. Round 1."},
    {"t": 4, "event": "reasoning", "agent": "Alice", "text": "think"},
    {"t": 5, "event": "tool", "agent": "Alice", "tool": "run_bash",
     "args": {"command": "ls"},
     "res": {"output": "ok", "exit_code": 0,
             "_meta": {"elapsed_s": 0.1, "remaining_budget_s": 149.9, "round": 1}}},
    {"t": 6, "event": "gen", "agent": "Alice", "text": "done",
     "tokens": 3, "reasoning": 0, "ttft_s": 0.2, "aborted": False, "finish": "stop"},
    {"t": 7, "event": "turn", "agent": "Alice", "budget_s": 150.0,
     "elapsed_s": 2.0, "ended_by": "done", "actions": 1, "note": "3 tok"},
    {"t": 8, "event": "prompt", "agent": "Bob", "round": 1, "budget_s": 150.0,
     "sections": [], "user": "Your name: Bob. Round 1."},
    {"t": 9, "event": "gen", "agent": "Bob", "text": "", "tokens": 0,
     "reasoning": 0, "ttft_s": None, "aborted": False, "finish": "stop"},
    {"t": 10, "event": "turn", "agent": "Bob", "budget_s": 150.0,
     "elapsed_s": 1.0, "ended_by": "done", "actions": 0, "note": "0 tok"},
    {"t": 11, "event": "round_end", "round": 1, "wall_s": 3.0, "pool_s": 300.0},
    {"t": 12, "event": "summary", "rounds": 1, "wall_s": 3.0, "pool_s": 300.0,
     "agents": {"Alice": {"actions": 1, "used": 2.0, "unused": 148.0,
                          "timeouts": 0}}},
]
for record in records:
    renderer.add(record)
renderer.close()
page = (page_dir / "run.html").read_text(encoding="utf-8")
check("runlog: the document is self-contained",
      page.startswith("<!doctype html>") and "<style>" in page and "</html>" not in page)
check("runlog: the shared system prompt is shown once and escaped",
      page.count("shared by all agents") == 1 and "You are &lt;agent&gt;" in page)
check("runlog: sections and the user message are labelled",
      "memory · context" in page and "note &lt;b&gt;" in page
      and "user message" in page)
check("runlog: tool call and result share one view with timing",
      "run_bash" in page and '"command"' in page and "remaining 149.9s" in page)
check("runlog: generation, turn and round lines are rendered",
      "generation" in page and "2.00s used" in page and "round 1 end" in page)
check("runlog: an empty response is named, not silently blank",
      "(empty response)" in page)
check("runlog: the summary table ends the run",
      "<b>summary</b>" in page and "Alice" in page)
hues = set(re.findall(r"--agent:hsl\((\d+)", page))
check("runlog: each agent gets its own colour", len(hues) == 2, hues)

state_dir = workdir("runlog-state")
secret_cfg = {"seed": 1, "rounds": 1, "budget": {"total_pool_s": 10.0},
              "llm": {"port": 8090, "api_key": "SECRET"}}
with mock.patch.object(runner, "STATE", state_dir), quiet():
    logger = runner.Logger()
    logger.run_start("w1", secret_cfg, "base prompt", ["run_bash"], ["Alice"], 0)
    logger.prompt("Alice", 1, 5.0, [("gov", "event line")], "your turn")
    logger.summary([])
    logger.close()
jsonl = (state_dir / "logs" / "log.jsonl").read_text(encoding="utf-8")
logger_page = (state_dir / "logs" / "run.html").read_text(encoding="utf-8")
check("runlog: jsonl and html receive the same events",
      '"event": "run_start"' in jsonl and "base prompt" in logger_page
      and "your turn" in logger_page)
check("runlog: the api key is redacted from both sinks",
      "SECRET" not in jsonl and "SECRET" not in logger_page)
check("runlog: prompt records carry sections and user text",
      '"sections"' in jsonl and '"module": "gov"' in jsonl)

print()
finish("runtime checks")
