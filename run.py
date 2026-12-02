import argparse, json, os, re, subprocess, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent
# Absolute path to the docker binary validated by setup.py. A bash wrapper
# named `docker` without an extension often sits next to docker.exe, and it
# cannot be executed as a PE binary.
DOCKER = os.environ.get("LLM_SANDBOX_DOCKER", "docker")

def resolve(arg):
    if arg:
        for c in (Path(arg), ROOT / arg, ROOT / "checkpoints" / arg):
            if c.is_dir(): return c.resolve()
        sys.exit(f"error: checkpoint not found: {arg}")
    base = ROOT / "checkpoints"
    runs = [(int(m.group(1)), p) for p in base.glob("checkpoint_*")
            if p.is_dir() and (m := re.fullmatch(r"checkpoint_(\d+)", p.name))]
    if not runs: sys.exit("error: no checkpoints — run deploy.py first")
    return max(runs)[1].resolve()

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("checkpoint", nargs="?")
    args = ap.parse_args()
    target = resolve(args.checkpoint)
    runner = target / "scripts" / "runner.py"
    for p in (runner, target / "cfg.json", target / "docker-compose.yml"):
        if not p.is_file(): sys.exit(f"error: missing {p}")
    cfg = json.loads((target / "cfg.json").read_text(encoding="utf-8"))
    (target / "fs").mkdir(exist_ok=True); (target / "state").mkdir(exist_ok=True)
    env = os.environ.copy()
    env["CONTAINER_NAME"] = f"sbx-{target.name}"
    env["CONTAINER_IMAGE"] = cfg.get("container", {}).get("image", "ubuntu:22.04")
    subprocess.run([DOCKER, "compose", "-f", "docker-compose.yml", "up", "-d"],
                   cwd=target, env=env, check=True)
    print(f"[run] {target.name} container={env['CONTAINER_NAME']} docker={DOCKER}",
          flush=True)
    sys.exit(subprocess.run([sys.executable, str(runner)], cwd=target, env=env).returncode)

if __name__ == "__main__": main()