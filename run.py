"""Launch a world: docker compose up + scripts/runner.py in the world directory.

Usage:
    python run.py                 # from inside a world directory (cwd)
    python run.py my_world        # worlds/my_world
    python run.py path/to/world   # explicit path

Machine facts (docker binary, image, llama-server port) are owned by setup.json at
the repository root; the world's cfg.json only supplies project parameters. The
world may carry a copied setup.json (deploy does that by design), but the host's
live config wins, so a world moved to another machine does not silently talk to
a dead server.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))
from llm import server_ok  # noqa: E402  (stdlib-only helper, safe before the venv)

DEFAULT_IMAGE = "ubuntu:22.04"
WORLDS = ROOT / "worlds"


def looks_like_world(path: Path) -> bool:
    return (path / "cfg.json").is_file() and (path / "scripts" / "runner.py").is_file()


def resolve(arg: str | None) -> Path:
    if arg:
        for candidate in (Path(arg), ROOT / arg, WORLDS / arg):
            if candidate.is_dir() and looks_like_world(candidate):
                return candidate.resolve()
        sys.exit(f"error: world not found: {arg} (looked in cwd, {ROOT} and {WORLDS})")
    cwd = Path.cwd()
    if looks_like_world(cwd):
        return cwd.resolve()
    if WORLDS.is_dir():
        names = sorted(path.name for path in WORLDS.iterdir() if path.is_dir())
        if names:
            sys.exit("error: specify a world: python run.py <name> "
                     f"(available: {', '.join(names[:10])})")
    sys.exit("error: no worlds - run 'python deploy.py' first")


def load_json(path: Path, what: str) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        sys.exit(f"error: {what} unreadable: {path}: {exc}")


def acquire_lock(world: Path) -> Path:
    """One writer per world: a second run.py must not race world.json/logs."""
    state = world / "state"
    state.mkdir(parents=True, exist_ok=True)
    lock = state / "run.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        sys.exit(f"error: world {world.name!r} is already running (lock: {lock}); "
                 "if no run is active, delete the lock file")
    os.write(fd, str(os.getpid()).encode("ascii"))
    os.close(fd)
    return lock


def machine_config() -> dict:
    """setup.json at the repository root; missing or broken is not fatal here."""
    path = ROOT / "setup.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[warn] setup.json unreadable ({exc}); using defaults")
        return {}


def main():
    parser = argparse.ArgumentParser(description="run one world")
    parser.add_argument("world", nargs="?")
    args = parser.parse_args()
    target = resolve(args.world)
    # Inside a copied world run.py lives in the world directory itself: that is
    # the normal `cd worlds/<name> && python run.py` mode. The bare source tree
    # (it has setup.py) must be deployed first.
    if target == ROOT and (ROOT / "setup.py").is_file():
        sys.exit("error: this is the source tree, not a world - "
                 "run 'python deploy.py' first")
    runner = target / "scripts" / "runner.py"
    for path in (runner, target / "cfg.json", target / "docker-compose.yml"):
        if not path.is_file():
            sys.exit(f"error: missing {path}")
    cfg = load_json(target / "cfg.json", "cfg.json")

    machine = machine_config()
    docker = os.environ.get("LLM_SANDBOX_DOCKER") or str(machine.get("docker") or "docker")
    image = str(machine.get("image") or DEFAULT_IMAGE)
    env_port = os.environ.get("LLM_SANDBOX_LLM_PORT", "")
    port = int(env_port) if env_port.isdigit() else int(
        machine.get("port") or (cfg.get("llm") or {}).get("port") or 0)
    if port and not server_ok("127.0.0.1", port):
        sys.exit(f"error: llama-server is not reachable on 127.0.0.1:{port} - "
                 "run 'python setup.py' first")

    (target / "fs").mkdir(exist_ok=True)
    (target / "state").mkdir(exist_ok=True)
    lock = acquire_lock(target)
    env = os.environ.copy()
    env["CONTAINER_NAME"] = f"sbx-{target.name}"
    env["CONTAINER_IMAGE"] = image
    env["LLM_SANDBOX_DOCKER"] = docker
    if port:
        env["LLM_SANDBOX_LLM_PORT"] = str(port)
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
        sys.exit(subprocess.run([sys.executable, str(runner)], cwd=target,
                                env=env).returncode)
    finally:
        lock.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
