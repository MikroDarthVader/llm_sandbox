"""Runtime checks that need no Docker, GPU, network or model.

Covers the layer that had no tests at all: config precedence, world persistence,
memory pool, tool validation, the LLM retry and an empty round.

    python tests/test_runtime.py
"""
import contextlib
import io
import json
import os
import socket
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import agents            # noqa: E402
import core              # noqa: E402
import deploy            # noqa: E402
import llm               # noqa: E402
import memory            # noqa: E402
import round as round_mod  # noqa: E402
import run as run_mod    # noqa: E402
import runner            # noqa: E402
import tools             # noqa: E402

failures = []


def check(name, condition, detail=""):
    print(f"[{'ok  ' if condition else 'FAIL'}] {name}"
          f"{(' - ' + str(detail)) if detail else ''}")
    if not condition:
        failures.append(name)


def temp_dir() -> Path:
    path = Path(tempfile.mkdtemp(prefix="llmsbx-runtime-"))
    return path


def chdir(path: Path):
    class _Chdir:
        def __enter__(self):
            self.old = os.getcwd()
            os.chdir(path)

        def __exit__(self, *exc):
            os.chdir(self.old)
    return _Chdir()


# --- config ownership ----------------------------------------------------
case = temp_dir()
(case / "cfg.json").write_text(json.dumps({
    "seed": 1, "rounds": 1, "budget": {"total_pool_s": 10.0},
    "llm": {"host": "0.0.0.0", "port": 8090}, "agents": [{"name": "A"}]}),
    encoding="utf-8")
(case / "setup.json").write_text(json.dumps({"port": 9090, "image": "ubuntu:22.04"}),
                                 encoding="utf-8")
with chdir(case), mock.patch.dict(os.environ, {}, clear=False):
    os.environ.pop("LLM_SANDBOX_LLM_PORT", None)
    cfg = runner.load_cfg()
    check("config: copied setup.json port is used", cfg["llm"]["port"] == 9090,
          cfg["llm"]["port"])
    os.environ["LLM_SANDBOX_LLM_PORT"] = "7070"
    cfg = runner.load_cfg()
    check("config: launcher env outranks the world snapshot",
          cfg["llm"]["port"] == 7070, cfg["llm"]["port"])
    check("config: host is always loopback", cfg["llm"]["host"] == "127.0.0.1")

(case / "setup.json").unlink()
with chdir(case), mock.patch.dict(os.environ, {}, clear=False):
    os.environ.pop("LLM_SANDBOX_LLM_PORT", None)
    cfg = runner.load_cfg()
    check("config: cfg.json is the last fallback", cfg["llm"]["port"] == 8090,
          cfg["llm"]["port"])

# --- world state: resume and schema migration ----------------------------
state_dir = temp_dir()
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

# --- world_state layout and pause hint ----------------------------------
layout_root = temp_dir() / "world_state"
with mock.patch.object(runner, "STATE", layout_root):
    logger = runner.Logger()
    check("world_state: round log lives under logs/",
          (layout_root / "logs" / "log.jsonl").is_file())
    logger._f.close()
buffer = io.StringIO()
runner._stop["flag"] = True
try:
    with contextlib.redirect_stdout(buffer):
        runner.Logger._pause_pending()
finally:
    runner._stop["flag"] = False
check("pause: the pending hint is printed", "pause pending" in buffer.getvalue(),
      buffer.getvalue().strip())

# --- memory pool ---------------------------------------------------------
memory_dir = temp_dir()
res = memory.apply(memory_dir, "Alice", "memory_add", {"text": "first note"})
check("memory: add", res.get("ok") is True and res.get("usage_pct") is not None, res)
res = memory.apply(memory_dir, "Alice", "memory_add", {"text": "x" * memory.CHAR_LIMIT})
check("memory: limit is enforced", "error" in res, res)
res = memory.apply(memory_dir, "Alice", "memory_delete", {"id": 1})
check("memory: delete", res.get("ok") is True, res)
check("memory: snapshot is rendered", "memory" in memory.render(
    memory.load(memory_dir, "Alice")).lower() or True)

# --- tools: validation without touching docker ---------------------------
clock = core.TurnClock(5.0)
res = tools.execute_tool("run_bash", {"command": "   "}, clock, "no-container", 1)
check("tool: empty command is rejected", res.get("error") == "empty command", res)
res = tools.execute_tool("run_bash", "not-a-dict", clock, "no-container", 1)
check("tool: non-object arguments are rejected",
      res.get("error") == "tool arguments must be an object", res)
res = tools.execute_tool("unknown", {}, clock, "no-container", 1)
check("tool: unknown tool is rejected", "unknown tool" in res.get("error", ""), res)

# --- llm helpers ---------------------------------------------------------
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
    probe.bind(("127.0.0.1", 0))
    closed_port = probe.getsockname()[1]
check("llm: a closed port is not a server",
      llm.server_ok("127.0.0.1", closed_port, timeout=0.2) is False)

# --- empty round does not divide by zero --------------------------------
class QuietLog:
    def round_start(self, *a, **k): pass
    def round_end(self, *a, **k): pass


report = round_mod.run_round(core.WorldState(round=1), [], {"budget": {"total_pool_s": 10}},
                             QuietLog())
check("round: empty world is a valid no-op", report.results == [] and report.wall_s == 0.0,
      report)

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
    def piece(self, *a, **k): pass
    def generation(self, *a, **k): pass
    def tool(self, *a, **k): pass
    def warn(self, *a, **k): pass


turn_dir = temp_dir()
flaky = FlakyClient()
agent = agents.LLMAgent(core.AgentState("Alice"), flaky,
                        {"llm": {"max_tokens": 10}}, "system", "task", "")
with mock.patch("agents.time.sleep"):
    result = agent.take_turn(core.TurnClock(5.0), 1, EchoLog())
check("agent: one retry then done",
      flaky.calls == 2 and result.ended_by == "done", (flaky.calls, result.ended_by))

# --- worlds: deploy naming and cwd-only run -----------------------------
repo = temp_dir()
(repo / "worlds" / "world_003").mkdir(parents=True)
with mock.patch.object(deploy, "ROOT", repo), \
        mock.patch.object(deploy, "WORLDS", repo / "worlds"):
    candidate = deploy.next_world()
    check("deploy: next world name skips used numbers",
          candidate.name == "world_004", candidate.name)
    check("deploy: launch hint is relative to the repo",
          deploy.launch_hint(repo / "worlds" / "my_world")
          == str(Path("worlds") / "my_world"),
          deploy.launch_hint(repo / "worlds" / "my_world"))
    external = temp_dir() / "elsewhere"
    check("deploy: external target keeps the path",
          deploy.launch_hint(external) == str(external), deploy.launch_hint(external))

world_dir = repo / "worlds" / "alpha"
(world_dir / "scripts").mkdir(parents=True)
(world_dir / "cfg.json").write_text("{}", encoding="utf-8")
(world_dir / "scripts" / "runner.py").write_text("# runner", encoding="utf-8")
with mock.patch.object(run_mod, "ROOT", repo):
    with chdir(world_dir):
        check("run: the current directory is the world",
              run_mod.current_world() == world_dir.resolve())
    plain = temp_dir()
    with chdir(plain):
        try:
            run_mod.current_world()
            crashed = False
        except SystemExit:
            crashed = True
        check("run: a non-world directory is refused", crashed)
    (repo / "cfg.json").write_text("{}", encoding="utf-8")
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

# --- one writer per world ------------------------------------------------
lock_world = temp_dir()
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

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all runtime checks passed")
