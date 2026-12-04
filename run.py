"""Run the simulation in the current environment (cwd).

Usage:
    python run.py            # from a deployed world, or from the repository root

run.py does not choose or accept a world: it runs the directory you are standing
in. The repository root is a valid world too - its runtime artifacts
(world_state/) are gitignored, so running in place does not pollute the commit.

Machine facts (docker binary, image, llama-server port and token) come from
setup.json next to run.py; inside a copied world that is the copied snapshot,
and /health is checked before anything starts, so a stale machine snapshot fails
loudly instead of silently.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))

from llm import server_ok  # noqa: E402  (stdlib-only helper, safe before the venv)
from worlds import STATE_DIR, looks_like_world  # noqa: E402

DEFAULT_IMAGE = "ubuntu:22.04"


def current_world() -> Path:
    """The world is the current directory; no searching, no 'latest' guessing."""
    cwd = Path.cwd().resolve()
    if not looks_like_world(cwd):
        sys.exit(f"error: {cwd} is not a world (no cfg.json + scripts/runner.py "
                 "+ docker-compose.yml) - run 'python deploy.py', then "
                 "'cd <world> && python run.py', or run it in the repository root")
    return cwd


def load_json(path: Path, what: str) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        sys.exit(f"error: {what} unreadable: {path}: {exc}")


def acquire_lock(world: Path) -> Path:
    """One writer per world: a second run.py must not race world.json/logs."""
    state = world / STATE_DIR
    state.mkdir(parents=True, exist_ok=True)
    lock = state / "run.lock"
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        sys.exit(f"error: world {world.name!r} is already running (lock: {lock}); "
                 "if no run is active, delete the lock file")
    os.write(descriptor, str(os.getpid()).encode("ascii"))
    os.close(descriptor)
    return lock


def machine_config(world: Path) -> dict:
    """setup.json next to run.py in the source tree, or the copied one in a world."""
    path = ROOT / "setup.json"
    if not path.is_file():
        path = world / "setup.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        print(f"[warn] setup.json unreadable ({exc}); using defaults")
        return {}


def main() -> int:
    if len(sys.argv) > 1:
        sys.exit("error: run.py takes no arguments - cd into a world and run it there")
    target = current_world()
    runner = target / "scripts" / "runner.py"
    for path in (runner, target / "cfg.json", target / "docker-compose.yml"):
        if not path.is_file():
            sys.exit(f"error: missing {path}")
    cfg = load_json(target / "cfg.json", "cfg.json")

    machine = machine_config(target)
    docker = os.environ.get("LLM_SANDBOX_DOCKER") or str(machine.get("docker") or "docker")
    image = str(machine.get("image") or DEFAULT_IMAGE)
    env_port = os.environ.get("LLM_SANDBOX_LLM_PORT", "")
    port = int(env_port) if env_port.isdigit() else int(
        machine.get("port") or (cfg.get("llm") or {}).get("port") or 0)
    if port and not server_ok("127.0.0.1", port):
        sys.exit(f"error: llama-server is not reachable on 127.0.0.1:{port} - "
                 "run 'python setup.py' first")
    api_key = str(machine.get("api_key") or "")

    # One directory for everything the world produces: round log, agent memory,
    # world.json, chats, gov, broadcast and the container bind mount.
    state_root = target / STATE_DIR
    (state_root / "fs").mkdir(parents=True, exist_ok=True)
    lock = acquire_lock(target)
    env = os.environ.copy()
    env["CONTAINER_NAME"] = f"sbx-{target.name}"
    env["CONTAINER_IMAGE"] = image
    env["LLM_SANDBOX_DOCKER"] = docker
    if port:
        env["LLM_SANDBOX_LLM_PORT"] = str(port)
    if api_key:
        env["LLM_SANDBOX_API_KEY"] = api_key
    try:
        try:
            subprocess.run([docker, "compose", "-f", "docker-compose.yml", "up", "-d"],
                           cwd=target, env=env, check=True)
        except FileNotFoundError:
            sys.exit(f"error: docker binary not found: {docker} - run 'python setup.py'")
        except subprocess.CalledProcessError as exc:
            sys.exit(f"error: 'docker compose up' failed (exit {exc.returncode}) - "
                     "is Docker Desktop running?")
        print(f"[run] {target.name} container={env['CONTAINER_NAME']} docker={docker} "
              f"server=127.0.0.1:{port or '?'}", flush=True)
        return subprocess.run([sys.executable, str(runner)], cwd=target,
                              env=env).returncode
    finally:
        lock.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
