"""Run one world: bring its container up, then start scripts/runner.py.

Usage:
    python run.py            # run the world in the current directory
    python run.py <name>     # run worlds/<name> (or a path to a world)
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))

import worlds  # noqa: E402  (the entry script sets up its own import path)

# Absolute path to the docker binary validated by setup.py. A bash wrapper
# named `docker` without an extension often sits next to docker.exe, and it
# cannot be executed as a PE binary.
DOCKER = os.environ.get("LLM_SANDBOX_DOCKER", "docker")


def looks_like_world(path) -> bool:
    return worlds.looks_like_world(path)


def resolve(arg):
    """The absolute world directory, or an exit with a helpful message."""
    target = worlds.find_world(ROOT, arg)
    if target is not None:
        return target
    if arg is None:
        sys.exit("error: not a world directory - cd into a world or pass its name")
    sys.exit(f"error: not a world: {arg}")


def main():
    parser = argparse.ArgumentParser(
        description="Run a world: docker compose up, then scripts/runner.py.")
    parser.add_argument("world", nargs="?",
                        help="world name or path (default: current directory)")
    args = parser.parse_args()

    target = resolve(args.world)
    cfg = json.loads((target / "cfg.json").read_text(encoding="utf-8-sig"))
    (target / "fs").mkdir(exist_ok=True)
    (target / "state").mkdir(exist_ok=True)
    env = os.environ.copy()
    env["CONTAINER_NAME"] = f"sbx-{target.name}"
    env["CONTAINER_IMAGE"] = cfg.get("container", {}).get("image", "ubuntu:22.04")
    subprocess.run([DOCKER, "compose", "-f", "docker-compose.yml", "up", "-d"],
                   cwd=target, env=env, check=True)
    print(f"[run] {target.name} container={env['CONTAINER_NAME']} docker={DOCKER}",
          flush=True)
    runner = subprocess.run(
        [sys.executable, str(target / "scripts" / "runner.py")],
        cwd=target, env=env)
    sys.exit(runner.returncode)


if __name__ == "__main__":
    main()
