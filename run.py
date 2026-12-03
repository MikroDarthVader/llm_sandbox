"""Launch a world: docker compose up + scripts/runner.py in the world directory.

Machine facts (docker binary, image, llama-server port) are owned by setup.json at
the repository root; the world's cfg.json only supplies project parameters. The
world may carry a copied setup.json (deploy does that by design), but the host's
live config wins, so a world moved to another machine does not silently talk to
a dead server.
"""
import argparse, json, os, re, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))
from llm import server_ok  # noqa: E402  (stdlib-only helper, safe before the venv)

DEFAULT_IMAGE = "ubuntu:22.04"


def resolve(arg):
    if arg:
        for candidate in (Path(arg), ROOT / arg, ROOT / "checkpoints" / arg):
            if candidate.is_dir():
                return candidate.resolve()
        sys.exit(f"error: checkpoint not found: {arg}")
    base = ROOT / "checkpoints"
    runs = [(int(m.group(1)), p) for p in base.glob("checkpoint_*")
            if p.is_dir() and (m := re.fullmatch(r"checkpoint_(\d+)", p.name))]
    if not runs:
        sys.exit("error: no checkpoints - run deploy.py first")
    return max(runs)[1].resolve()


def load_json(path: Path, what: str) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        sys.exit(f"error: {what} unreadable: {path}: {exc}")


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
    parser.add_argument("checkpoint", nargs="?")
    args = parser.parse_args()
    target = resolve(args.checkpoint)
    if target == ROOT:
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
    env = os.environ.copy()
    env["CONTAINER_NAME"] = f"sbx-{target.name}"
    env["CONTAINER_IMAGE"] = image
    env["LLM_SANDBOX_DOCKER"] = docker
    if port:
        env["LLM_SANDBOX_LLM_PORT"] = str(port)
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


if __name__ == "__main__":
    main()
