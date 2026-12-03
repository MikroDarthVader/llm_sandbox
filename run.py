import argparse, json, os, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# Absolute path to the docker binary validated by setup.py. A bash wrapper
# named `docker` without an extension often sits next to docker.exe, and it
# cannot be executed as a PE binary.
DOCKER = os.environ.get("LLM_SANDBOX_DOCKER", "docker")
# The three files that make a directory a runnable world.
WORLD_FILES = ("scripts/runner.py", "cfg.json", "docker-compose.yml")


def looks_like_world(path):
    """True when *path* is a directory holding the three world files."""
    path = Path(path)
    try:
        return path.is_dir() and all((path / rel).is_file() for rel in WORLD_FILES)
    except OSError:
        return False


def resolve(arg):
    """Return the absolute world directory, or exit with a helpful message.

    With *arg*: try [arg, ROOT/arg, ROOT/worlds/arg] in order; the first
    directory that looks like a world wins. Without *arg*: use the current
    working directory, which must itself look like a world.
    """
    if arg is None:
        cwd = Path.cwd()
        if not looks_like_world(cwd):
            sys.exit("error: not a world directory - cd into a world or pass its name")
        return cwd.resolve()
    for candidate in (Path(arg), ROOT / arg, ROOT / "worlds" / arg):
        if looks_like_world(candidate):
            return candidate.resolve()
    sys.exit(f"error: not a world: {arg}")


def main():
    ap = argparse.ArgumentParser(
        description="Run a world: docker compose up, then scripts/runner.py.")
    ap.add_argument("world", nargs="?",
                    help="world name or path (default: current directory)")
    args = ap.parse_args()
    target = resolve(args.world)
    cfg = json.loads((target / "cfg.json").read_text(encoding="utf-8"))
    (target / "fs").mkdir(exist_ok=True)
    (target / "state").mkdir(exist_ok=True)
    env = os.environ.copy()
    env["CONTAINER_NAME"] = f"sbx-{target.name}"
    env["CONTAINER_IMAGE"] = cfg.get("container", {}).get("image", "ubuntu:22.04")
    subprocess.run([DOCKER, "compose", "-f", "docker-compose.yml", "up", "-d"],
                   cwd=target, env=env, check=True)
    print(f"[run] {target.name} container={env['CONTAINER_NAME']} docker={DOCKER}",
          flush=True)
    sys.exit(subprocess.run([sys.executable, str(target / "scripts" / "runner.py")],
                            cwd=target, env=env).returncode)


if __name__ == "__main__": main()
