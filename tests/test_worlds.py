"""Behavioural checks for deploy.py and run.py: named worlds instead of numbers.

Pure filesystem: docker and the world runner are never started.

    python tests/test_worlds.py
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, REPO / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


deploy = load("worlds_deploy_mod", "deploy.py")
run = load("worlds_run_mod", "run.py")

# A work directory inside the repository, not in %TEMP%: mkdtemp creates a
# directory whose DACL only lists the user, and the sandbox token is denied.
WORK = REPO / f".test_tmp_worlds_{os.getpid()}"
WORK.mkdir(exist_ok=True)
_seq = 0


def workdir() -> Path:
    global _seq
    _seq += 1
    path = WORK / f"case{_seq}"
    path.mkdir()
    return path


failures = []
checks = 0


def check(name, condition, detail=""):
    global checks
    checks += 1
    print(f"[{'ok  ' if condition else 'FAIL'}] {name}"
          f"{(' - ' + str(detail)) if detail else ''}")
    if not condition:
        failures.append(name)


def snippet(out, lines=2):
    return " | ".join(out.strip().splitlines()[:lines])


@contextlib.contextmanager
def chdir(path):
    old = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


def invoke(module, root, argv):
    """Run module.main() with ROOT patched; return (exit code, stdout)."""
    out = io.StringIO()
    with mock.patch.object(module, "ROOT", root), \
            mock.patch.object(sys, "argv", [f"{module.__name__}.py", *argv]), \
            contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(io.StringIO()):
        try:
            code = module.main()
        except SystemExit as exc:
            code = exc.code
    return (0 if code is None else code), out.getvalue()


# --- deploy fixtures ------------------------------------------------------
DEPLOY_FILES = {
    "deploy.py": "print('deploy')\n",
    "run.py": "print('run')\n",
    "cfg.json": "{}\n",
    "docker-compose.yml": "services: {}\n",
    "scripts/runner.py": "print('runner')\n",
    "prompts/base_system.md": "system\n",
}


def make_repo(files=DEPLOY_FILES, include=None):
    repo = workdir() / "repo"
    repo.mkdir()
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    include = sorted(files) if include is None else include
    (repo / "manifest.json").write_text(json.dumps({"include": include}),
                                        encoding="utf-8")
    return repo


def make_world(path, runner=True, cfg=True, compose=True, image="test:1"):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if runner:
        (path / "scripts").mkdir(exist_ok=True)
        (path / "scripts" / "runner.py").write_text("print('runner')\n",
                                                    encoding="utf-8")
    if cfg:
        data = {} if image is None else {"container": {"image": image}}
        (path / "cfg.json").write_text(json.dumps(data), encoding="utf-8")
    if compose:
        (path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    return path


# --- deploy: automatic names ---------------------------------------------
repo = make_repo(include=sorted(DEPLOY_FILES) + ["scripts/core.py", "prompts/genesis.md"])
code, out = invoke(deploy, repo, [])
world1 = repo / "worlds" / "world_001"
check("deploy: first auto world is worlds/world_001",
      code == 0 and world1.is_dir(), code)
copied = {p.relative_to(world1).as_posix() for p in world1.rglob("*") if p.is_file()}
expected = set(DEPLOY_FILES)
check("deploy: copies exactly the manifest entries", copied == expected,
      f"missing={sorted(expected - copied)} extra={sorted(copied - expected)}")
check("deploy: summary counts only copied files",
      f"deployed {len(DEPLOY_FILES)}/{len(DEPLOY_FILES) + 2}" in out
      and "  skip: scripts/core.py" in out, snippet(out))
check("deploy: launch hint points at the world",
      "launch: cd worlds/world_001 && python run.py" in out, snippet(out))
check("deploy: no .tmp leftovers after success",
      not list((repo / "worlds").glob("*.tmp")),
      [p.name for p in (repo / "worlds").glob("*.tmp")])
code, out = invoke(deploy, repo, [])
check("deploy: second auto world is worlds/world_002",
      code == 0 and (repo / "worlds" / "world_002").is_dir(), code)

# The counter follows the highest existing number, not just the count.
repo = make_repo()
sparse = repo / "worlds" / "world_007"
sparse.mkdir(parents=True)
(sparse / "old.txt").write_text("old", encoding="utf-8")
code, out = invoke(deploy, repo, [])
check("deploy: auto name continues after the highest world_NNN",
      code == 0 and (repo / "worlds" / "world_008").is_dir(), code)

# --- deploy: explicit names ----------------------------------------------
repo = make_repo()
code, out = invoke(deploy, repo, ["alpha"])
check("deploy: explicit name -> worlds/<name>",
      code == 0 and (repo / "worlds" / "alpha").is_dir(), code)
check("deploy: explicit-name launch hint names it",
      "launch: cd worlds/alpha && python run.py" in out, snippet(out))
code, out = invoke(deploy, repo, [])
check("deploy: auto numbering ignores named worlds",
      code == 0 and (repo / "worlds" / "world_001").is_dir(), code)

repo = make_repo()
code, out = invoke(deploy, repo, ["nested/name"])
check("deploy: nested names are refused",
      isinstance(code, str) and code.startswith("error: invalid world name"), code)
for bad in ("my world", "CON", "nul", "world.", "a:b", ".."):
    code, out = invoke(deploy, repo, [bad])
    check(f"deploy: Docker-unsafe name {bad!r} is refused",
          isinstance(code, str)
          and code.startswith("error: invalid world name"), code)
code, out = invoke(deploy, repo, ["--to", "somewhere"])
check("deploy: the old --to flag is gone", code == 2, code)

# --- deploy: target guards ----------------------------------------------
repo = make_repo()
busy = repo / "worlds" / "busy"
busy.mkdir(parents=True)
(busy / "keep.txt").write_text("keep", encoding="utf-8")
code, out = invoke(deploy, repo, ["busy"])
check("deploy: refuses a non-empty target",
      isinstance(code, str) and code.startswith("error: target not empty"), code)
check("deploy: refused target left untouched",
      (busy / "keep.txt").read_text(encoding="utf-8") == "keep")
empty = repo / "worlds" / "empty"
empty.mkdir(parents=True)
code, out = invoke(deploy, repo, ["empty"])
check("deploy: an existing empty target is filled",
      code == 0 and (empty / "deploy.py").is_file(), code)

# --- deploy: nothing to copy --------------------------------------------
repo = make_repo({"a.txt": "a\n"}, ["gone_a.txt", "gone_b.txt"])
code, out = invoke(deploy, repo, [])
check("deploy: nothing copied -> error: nothing to deploy",
      code == "error: nothing to deploy", code)
check("deploy: skipped entries reported", "  skip: gone_a.txt" in out, snippet(out))
worlds = repo / "worlds"
check("deploy: failed deploy leaves no world and no .tmp",
      not worlds.exists() or not any(worlds.iterdir()),
      [p.name for p in worlds.iterdir()] if worlds.exists() else [])

repo = make_repo({"a.txt": "a\n"}, [])
code, out = invoke(deploy, repo, [])
check("deploy: an empty manifest is a SystemExit",
      isinstance(code, str) and code.startswith("error:"), code)

# --- run: world detection ------------------------------------------------
world = make_world(workdir() / "full_world")
check("run: full layout looks like a world", run.looks_like_world(world) is True)
check("run: partial layout (no docker-compose.yml) is not a world",
      run.looks_like_world(make_world(workdir() / "partial_world",
                                      compose=False)) is False)
check("run: missing directory is not a world",
      run.looks_like_world(workdir() / "no_such_dir") is False)

# --- run: resolution -----------------------------------------------------
repo = workdir() / "repo"
make_world(repo / "worlds" / "alpha")
neutral = workdir()
with chdir(neutral), mock.patch.object(run, "ROOT", repo):
    got = run.resolve("alpha")
check("run: bare name resolves under worlds/",
      got == (repo / "worlds" / "alpha").resolve(), got)

repo = workdir() / "repo"
make_world(repo / "worlds" / "alpha")
explicit = make_world(workdir() / "elsewhere" / "alpha")
with chdir(explicit.parent), mock.patch.object(run, "ROOT", repo):
    got = run.resolve("alpha")
check("run: explicit path wins over worlds/<name>", got == explicit.resolve(), got)

world = make_world(workdir() / "absolute_world")
nowhere = workdir()
with chdir(nowhere), mock.patch.object(run, "ROOT", nowhere / "no_repo"):
    got = run.resolve(str(world))
check("run: absolute world path works from any cwd",
      got == world.resolve(), got)

world = make_world(workdir() / "cwd_world")
with chdir(world), mock.patch.object(run, "ROOT", workdir()):
    got = run.resolve(None)
check("run: no arg uses the cwd", got == world.resolve(), got)

partial = make_world(workdir() / "partial_cwd", runner=False)
with chdir(partial):
    try:
        run.resolve(None)
        code = None
    except SystemExit as exc:
        code = exc.code
check("run: cwd without the three files -> SystemExit",
      code == "error: not a world directory - cd into a world or pass its name",
      code)

repo = workdir() / "repo"
make_world(repo / "worlds" / "alpha")
with chdir(workdir()), mock.patch.object(run, "ROOT", repo):
    try:
        run.resolve("missing")
        code = None
    except SystemExit as exc:
        code = exc.code
check("run: unknown name -> SystemExit", code == "error: not a world: missing", code)

# There is deliberately NO "newest world" fallback: the cwd must be a world,
# even when worlds/world_001 and worlds/world_002 exist.
repo = workdir() / "repo"
make_world(repo / "worlds" / "world_001")
make_world(repo / "worlds" / "world_002")
empty_cwd = workdir()
with chdir(empty_cwd):
    code, out = invoke(run, repo, [])
check("run: no 'latest world' fallback",
      code == "error: not a world directory - cd into a world or pass its name"
      and (repo / "worlds" / "world_001").is_dir()
      and (repo / "worlds" / "world_002").is_dir(), code)

# --- run: main wiring (docker and the runner mocked) ---------------------
calls = []


def fake_run(cmd, **kwargs):
    calls.append((list(cmd), kwargs))
    return mock.Mock(returncode=0)


world = make_world(workdir() / "main_world")
repo = workdir() / "repo"
with chdir(workdir()), \
        mock.patch.object(run.subprocess, "run", side_effect=fake_run), \
        mock.patch.object(run, "DOCKER", "docker-fake"):
    code, out = invoke(run, repo, [str(world)])
target = world.resolve()
check("run: main exits with the runner's code", code == 0, code)
check("run: docker compose up in the world",
      len(calls) == 2
      and calls[0][0] == ["docker-fake", "compose", "-f", "docker-compose.yml",
                          "up", "-d"]
      and calls[0][1].get("cwd") == target,
      calls[0][0] if calls else "no subprocess call")
check("run: container name derives from the world dir",
      calls[0][1]["env"]["CONTAINER_NAME"] == "sbx-main_world",
      calls[0][1]["env"].get("CONTAINER_NAME"))
check("run: container image comes from cfg.json",
      calls[0][1]["env"]["CONTAINER_IMAGE"] == "test:1",
      calls[0][1]["env"].get("CONTAINER_IMAGE"))
check("run: scripts/runner.py runs with sys.executable",
      calls[1][0] == [sys.executable, str(target / "scripts" / "runner.py")]
      and calls[1][1].get("cwd") == target,
      calls[1][0] if len(calls) > 1 else "no runner call")
check("run: fs/ and state/ created before docker",
      (target / "fs").is_dir() and (target / "state").is_dir())
check("run: [run] line names the world",
      "[run] main_world container=sbx-main_world" in out, snippet(out))

calls.clear()
default_world = make_world(workdir() / "default_world", image=None)
with chdir(workdir()), \
        mock.patch.object(run.subprocess, "run", side_effect=fake_run):
    code, out = invoke(run, workdir() / "repo", [str(default_world)])
check("run: cfg.json without container.image -> ubuntu:22.04",
      calls and calls[0][1]["env"]["CONTAINER_IMAGE"] == "ubuntu:22.04",
      calls[0][1]["env"].get("CONTAINER_IMAGE") if calls else "no subprocess call")

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print(f"all {checks} worlds checks passed")
