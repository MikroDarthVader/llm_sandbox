"""Snapshot the current environment into a new world directory (manifest whitelist).

Only copies files: the container and the runner are started by run.py.
"""
import argparse
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def load_manifest() -> list[str]:
    manifest = ROOT / "manifest.json"
    if not manifest.is_file():
        sys.exit("error: manifest.json not found")
    items = json.loads(manifest.read_text(encoding="utf-8")).get("include")
    if not isinstance(items, list) or not items:
        sys.exit("error: bad manifest")
    return items


def next_checkpoint() -> Path:
    base = ROOT / "checkpoints"
    base.mkdir(exist_ok=True)
    numbers = [int(m.group(1)) for path in base.iterdir()
               if path.is_dir() and (m := re.fullmatch(r"checkpoint_(\d+)", path.name))]
    return base / f"checkpoint_{max(numbers, default=0) + 1:03d}"


def launch_hint(target: Path) -> str:
    try:
        return str(target.relative_to(ROOT))
    except ValueError:
        return str(target)


def main() -> None:
    parser = argparse.ArgumentParser(description="snapshot the environment into a world")
    parser.add_argument("--to", type=Path, default=None)
    args = parser.parse_args()
    items = load_manifest()
    dst = (args.to or next_checkpoint()).resolve()
    if dst == ROOT:
        sys.exit("error: refusing to deploy over the source directory")
    if dst.exists():
        if not dst.is_dir():
            sys.exit(f"error: target is a file: {dst}")
        if any(dst.iterdir()):
            sys.exit(f"error: target not empty: {dst}")
        dst.rmdir()                       # rename() needs the path to be free
    tmp = dst.with_name(dst.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    copied = 0
    try:
        for rel in items:
            src = ROOT / rel
            if not src.is_file():
                print(f"  skip: {rel}")
                continue
            out = tmp / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, out)
            copied += 1
        if copied == 0:
            sys.exit("error: nothing to deploy")
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp.rename(dst)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    print(f"deployed {copied}/{len(items)} -> {dst}")
    print(f"launch: python run.py {launch_hint(dst)}")


if __name__ == "__main__":
    main()
