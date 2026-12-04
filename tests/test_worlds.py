"""Offline checks for the world layout: manifest, deploy.py and run.py.

No Docker, no network, no model: copy rules, naming, atomic deploy, the
cwd-only run contract, the one-writer lock and machine config precedence.

    python tests/test_worlds.py
"""
import importlib.util
import json
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from testkit import chdir, check, finish, quiet, workdir  # noqa: E402

import deploy  # noqa: E402
import run as worlds_run  # noqa: E402
import worlds  # noqa: E402


def fresh_deploy(repo: Path):
    """Reload deploy.py against a fake repository root."""
    spec = importlib.util.spec_from_file_location("deploy_under_test", ROOT / "deploy.py")
    module = importlib.util.module_from_spec(spec)
    module.ROOT = repo
    spec.loader.exec_module(module)
    module.ROOT = repo
    return module


def make_repo(manifest_items):
    repo = workdir("repo")
    (repo / "manifest.json").write_text(
        json.dumps({"include": manifest_items}), encoding="utf-8")
    for relative in manifest_items:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {relative}\n", encoding="utf-8")
    return repo


# --- manifest ------------------------------------------------------------
items = worlds.load_manifest(ROOT)
check("manifest: the real repository manifest lists the runner",
      "scripts/runner.py" in items, items)
check("manifest: the manifest ships every subsystem module",
      {"scripts/social.py", "scripts/gov.py", "scripts/status.py",
       "scripts/stateio.py", "scripts/context.py", "scripts/worlds.py"}
      <= set(items))
check("manifest: prompts and the compose file travel with a world",
      {"prompts/base_system.md", "docker-compose.yml"} <= set(items))

empty = workdir("empty")
try:
    worlds.load_manifest(empty)
    manifest_error = False
except worlds.ManifestError:
    manifest_error = True
check("manifest: a missing manifest is a clear error", manifest_error)
(empty / "manifest.json").write_text('{"include": []}', encoding="utf-8")
try:
    worlds.load_manifest(empty)
    empty_error = False
except worlds.ManifestError:
    empty_error = True
check("manifest: an empty include list is rejected", empty_error)

# --- look and feel of a world directory ---------------------------------
world_dir = workdir("world")
for relative in worlds.WORLD_FILES:
    path = world_dir / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
check("layout: a full world directory is recognized", worlds.looks_like_world(world_dir))
(world_dir / "docker-compose.yml").unlink()
check("layout: a directory without compose is not a world",
      not worlds.looks_like_world(world_dir))
check("layout: a missing directory is not a world",
      not worlds.looks_like_world(workdir("missing") / "nope"))

# --- names ---------------------------------------------------------------
check("names: ordinary names pass",
      all(worlds.valid_name(name) for name in ("my_world", "world_001", "a.b-c")))
check("names: separators and reserved names are refused",
      not worlds.valid_name("../escape") and not worlds.valid_name("my world")
      and not worlds.valid_name("CON") and not worlds.valid_name(""))
check("names: next name skips used numbers",
      worlds.next_world_name(make_repo([]) / "worlds") == "world_001")
base = workdir("names") / "worlds"
(base / "world_002").mkdir(parents=True)
(base / "world_007").mkdir()
check("names: next name continues the highest number",
      worlds.next_world_name(base) == "world_008")
check("paths: inside the repo is relative, outside stays absolute",
      worlds.display(Path("D:/repo"), Path("D:/repo/worlds/w")) == "worlds/w"
      and worlds.display(Path("D:/repo"), Path("D:/elsewhere"))
      == str(Path("D:/elsewhere")))

# --- copy_manifest -------------------------------------------------------
source = make_repo(["cfg.json", "scripts/runner.py", "setup.json"])
target = workdir("copied")
(repo_items := source / "setup.json").unlink()
copied, total, skipped = worlds.copy_manifest(source, target)
check("copy: existing files are copied and missing ones reported",
      copied == 2 and total == 3 and skipped == ["setup.json"],
      (copied, total, skipped))
check("copy: the copied tree keeps the layout",
      (target / "scripts" / "runner.py").is_file() and (target / "cfg.json").is_file())

# --- deploy.py: naming, atomic copy, guards -----------------------------
repo = make_repo(["cfg.json", "scripts/runner.py", "docker-compose.yml", "setup.json"])
(repo / "setup.json").unlink()          # a fresh machine has no setup.json
module = fresh_deploy(repo)
with mock.patch.object(sys, "argv", ["deploy.py", "alpha"]), quiet():
    module.main()
target = repo / "worlds" / "alpha"
check("deploy: a named world is created", target.is_dir(), target)
check("deploy: only manifest files are copied",
      (target / "cfg.json").is_file()
      and (target / "scripts" / "runner.py").is_file()
      and not (target / "setup.json").exists())
check("deploy: no staging directory is left behind",
      not (repo / "worlds" / "alpha.tmp").exists())

with mock.patch.object(sys, "argv", ["deploy.py"]), quiet():
    module.main()
check("deploy: the default name is world_001",
      (repo / "worlds" / "world_001").is_dir())

with mock.patch.object(sys, "argv", ["deploy.py", "alpha"]):
    try:
        with quiet():
            module.main()
        refused = False
    except SystemExit:
        refused = True
check("deploy: a non-empty target is refused", refused)

with mock.patch.object(sys, "argv", ["deploy.py", "bad name"]):
    try:
        with quiet():
            module.main()
        bad_name = False
    except SystemExit:
        bad_name = True
check("deploy: an unsafe name is refused", bad_name)

external = workdir("external") / "elsewhere"
with mock.patch.object(sys, "argv", ["deploy.py", "--to", str(external)]), quiet():
    module.main()
check("deploy: --to a directory outside the repository works",
      (external / "cfg.json").is_file())

with mock.patch.object(sys, "argv", ["deploy.py", "alpha", "--to", str(external)]):
    try:
        with quiet():
            module.main()
        both = False
    except SystemExit:
        both = True
check("deploy: name and --to together are refused", both)

# --- run.py: cwd-only world, machine config, lock -----------------------
plain = workdir("plain")
with chdir(plain):
    try:
        with quiet():
            worlds_run.current_world()
        refused = False
    except SystemExit:
        refused = True
check("run: a non-world directory is refused", refused)
with mock.patch.object(sys, "argv", ["run.py", "alpha"]):
    try:
        with quiet():
            worlds_run.main()
        took_argument = False
    except SystemExit:
        took_argument = True
check("run: any argument is refused", took_argument)

machine_world = workdir("machine")
(machine_world / "world_state").mkdir()
fake_root = workdir("fake-root")      # no setup.json next to run.py
with mock.patch.object(worlds_run, "ROOT", fake_root):
    check("run: a world's own setup.json is the fallback",
          worlds_run.machine_config(machine_world) == {})
    (machine_world / "setup.json").write_text(
        json.dumps({"port": 8091, "image": "ubuntu:22.04"}), encoding="utf-8")
    check("run: the copied setup.json is read",
          worlds_run.machine_config(machine_world).get("port") == 8091)
    (machine_world / "setup.json").write_text("\ufeff" + json.dumps({"port": 8092}),
                                                encoding="utf-8")
    check("run: setup.json with a BOM is tolerated",
          worlds_run.machine_config(machine_world).get("port") == 8092)

lock_world = workdir("locked")
lock = worlds_run.acquire_lock(lock_world)
check("lock: the lock lives in world_state",
      lock == lock_world / "world_state" / "run.lock" and lock.is_file())
try:
    worlds_run.acquire_lock(lock_world)
    second = False
except SystemExit:
    second = True
check("lock: a second writer is refused", second)
lock.unlink()
check("lock: the lock is released",
      worlds_run.acquire_lock(lock_world).is_file())

# --- the shipped run.py uses the shared layout --------------------------
run_source = (ROOT / "run.py").read_text(encoding="utf-8")
check("run: state comes from the shared worlds module",
      "from worlds import" in run_source and "STATE_DIR" in run_source)
check("run: the launcher passes the api key to the runner",
      "LLM_SANDBOX_API_KEY" in run_source)
compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
check("compose: the agent files mount uses world_state/fs",
      "./world_state/fs:/root" in compose, compose[:200])

print()
finish("world checks")
