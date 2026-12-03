"""Snapshot the current environment into a world directory (manifest whitelist).

Usage:
    python deploy.py              # next free name: worlds/world_001, world_002, ...
    python deploy.py my_world     # worlds/my_world
    python deploy.py --to path    # explicit directory (inside or outside the repo)

Only copies files. Run the world from inside it: `cd <world> && python run.py`.
"""
import argparse
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WORLDS = ROOT / "worlds"
NAME_RE = re.compile(r"[A-Za-z0-9._-]+")


def load_manifest() -> list[str]:
    manifest = ROOT / "manifest.json"
    if not manifest.is_file():
        sys.exit("error: manifest.json not found")
    items = json.loads(manifest.read_text(encoding="utf-8")).get("include")
    if not isinstance(items, list) or not items:
        sys.exit("error: bad manifest")
    return items


def next_world() -> Path:
    WORLDS.mkdir(exist_ok=True)
    numbers = [int(m.group(1)) for path in WORLDS.iterdir()
               if path.is_dir() and (m := re.fullmatch(r"world_(\d+)", path.name))]
    return WORLDS / f"world_{max(numbers, default=0) + 1:03d}"


def launch_hint(target: Path) -> str:
    """A path that works after `cd` from the repository root (or an absolute one)."""
    try:
        return str(target.relative_to(ROOT))
    except ValueError:
        return str(target)


def main() -> None:
    parser = argparse.ArgumentParser(description="snapshot the environment into a world")
    parser.add_argument("name", nargs="?",
                        help="world name under worlds/ (default: next free world_NNN)")
    parser.add_argument("--to", type=Path, default=None,
                        help="explicit target directory instead of worlds/<name>")
    args = parser.parse_args()
    if args.name and args.to:
        sys.exit("error: use either a world name or --to, not both")
    if args.name:
        if not NAME_RE.fullmatch(args.name) or args.name in (".", ".."):
            sys.exit("error: a world name may contain only letters, digits, '.', '_', '-'")
        dst = (WORLDS / args.name).resolve()
    else:
        dst = (args.to or next_world()).resolve()
    if dst == ROOT:
        sys.exit("error: refusing to deploy over the source directory")
    if dst.exists():
        if not dst.is_dir():
            sys.exit(f"error: target is a file: {dst}")
        if any(dst.iterdir()):
            sys.exit(f"error: target not empty: {dst}")
        dst.rmdir()                       # rename() needs the path to be free
    items = load_manifest()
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
    print(f"launch: cd \"{launch_hint(dst)}\" && python run.py")


if __name__ == "__main__":
    main()
