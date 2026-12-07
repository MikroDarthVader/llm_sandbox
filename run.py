"""Run the simulation in the current environment (cwd).

Usage:
    python run.py            # from a deployed world, or from the repository root

run.py does not choose or accept a world: it runs the directory you are standing
in. The repository root is a valid world too - its runtime artifacts
(world_state/) are gitignored, so running in place does not pollute the commit.

Machine facts (docker binary, image, llama-server port and token) come from
setup.json next to run.py; inside a world that is the world's own cache. Before
anything starts, run.py checks that the cache is not stale: the server must
answer an authenticated /v1/models request. When it does not, run.py warns and
runs setup.py in this directory once, so a world deployed to another machine
provisions itself instead of failing mid-round.

A separate keyless probe reports an open server: a 200 without a token is a
guardrail gap (an agent could bypass its turn budget), so it is printed as an
`[env]` warning and the run continues. It is never a reason to refuse (E4).
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))

from llm import api_status  # noqa: E402  (stdlib-only helper, safe before the venv)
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


def resolve_port(machine: dict, cfg: dict) -> int:
    """Server port: launcher env first, then the world's setup.json, then cfg.json."""
    env_port = os.environ.get("LLM_SANDBOX_LLM_PORT", "")
    if env_port.isdigit():
        return int(env_port)
    return int(machine.get("port") or (cfg.get("llm") or {}).get("port") or 0)


def environment_problem(machine: dict, port: int, api_key: str) -> str:
    """Why this world cannot talk to llama-server, or "" when it can."""
    if not machine:
        return "setup.json is missing: this world was never provisioned on this machine"
    if not port:
        return "setup.json has no llama-server port"
    status = api_status("127.0.0.1", port, api_key)
    if status == 0:
        return f"llama-server is not reachable on 127.0.0.1:{port}"
    if status in (401, 403):
        return ("llama-server rejects the api key from this world's setup.json "
                "(the world predates key generation, or the key was rotated)")
    if status != 200:
        return f"llama-server answered HTTP {status} on /v1/models"
    return ""


def environment_warning(machine: dict, port: int) -> str:
    """A non-blocking guardrail note: does llama-server answer without a token?

    The keyed probe above cannot tell an open server from a keyed one: when the
    cache carries a token, an open server still answers 200. The keyless request
    is therefore a separate probe, and its 200 is a warning, not a problem - an
    open server lets an agent bypass the turn budget, but the run continues.
    """
    if not machine or not port:
        return ""
    if api_status("127.0.0.1", port, "") == 200:
        return ("llama-server accepts requests without a token: an agent can "
                "bypass its turn budget (guardrail off; continuing anyway)")
    return ""


def ensure_environment(target: Path, cfg: dict) -> tuple[dict, int, str]:
    """Machine cache, port and api key; run setup.py once if the world is not ready."""
    machine = machine_config(target)
    port = resolve_port(machine, cfg)
    api_key = str(machine.get("api_key") or "")
    problem = environment_problem(machine, port, api_key)
    if problem:
        print(f"[env] {problem}")
        setup = target / "setup.py"
        if not setup.is_file():
            sys.exit("error: this world has no setup.py - deploy a fresh world from a "
                     "directory that has the installer")
        if os.environ.get("LLM_SANDBOX_NO_SETUP"):
            sys.exit(f"error: {problem} (setup.py suppressed by LLM_SANDBOX_NO_SETUP)")
        print("[env] running setup.py to provision this world ...", flush=True)
        result = subprocess.run([sys.executable, str(setup)], cwd=target)
        # setup.py contract: 0 = ready, 2 = ready with warnings, 1 = failed, 130 = interrupted.
        if result.returncode not in (0, 2):
            sys.exit(f"error: setup.py failed (exit {result.returncode})")
        if result.returncode == 2:
            print("[env] setup.py finished with warnings (exit 2); continuing")
        machine = machine_config(target)
        port = resolve_port(machine, cfg)
        api_key = str(machine.get("api_key") or "")
        problem = environment_problem(machine, port, api_key)
        if problem:
            sys.exit(f"error: this world is still not provisioned: {problem}")
    warning = environment_warning(machine, port)
    if warning:
        print(f"[env] {warning}")
    return machine, port, api_key


def main() -> int:
    if len(sys.argv) > 1:
        sys.exit("error: run.py takes no arguments - cd into a world and run it there")
    target = current_world()
    runner = target / "scripts" / "runner.py"
    for path in (runner, target / "cfg.json", target / "docker-compose.yml"):
        if not path.is_file():
            sys.exit(f"error: missing {path}")
    cfg = load_json(target / "cfg.json", "cfg.json")

    machine, port, api_key = ensure_environment(target, cfg)
    docker = os.environ.get("LLM_SANDBOX_DOCKER") or str(machine.get("docker") or "docker")
    image = str(machine.get("image") or DEFAULT_IMAGE)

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
    context_tokens = machine.get("ctx")
    if isinstance(context_tokens, int) and not isinstance(context_tokens, bool) \
            and context_tokens > 0:
        env["LLM_SANDBOX_LLM_CTX"] = str(context_tokens)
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
