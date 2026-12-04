"""Snapshot the current world into a new world directory (manifest whitelist).

Usage:
    python deploy.py              # next free worlds/world_NNN (smallest gap)
    python deploy.py my_world     # worlds/my_world
    python deploy.py --to my_world        # the same, as a bare name
    python deploy.py --to D:\\worlds\\my_world  # exactly there (last dir = world name)

Deployment takes the source from the current directory, whatever it is: the
repository root or an already deployed world. Only files listed in that
directory's manifest.json are copied, so runtime state (world_state/) never
travels. Run the world from inside it: `cd <world> && python setup.py` first and
`python run.py` after; setup provisions the copy for this machine.

The layout rules (manifest, naming, atomic copy) live in scripts/worlds.py.
"""
import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))

import worlds  # noqa: E402  (the entry script sets up its own import path)


def load_manifest():
    return worlds.load_manifest(ROOT)


def launch_hint(target: Path) -> str:
    """A path that works after `cd` from the repository root (or an absolute one)."""
    return worlds.display(ROOT, target)


def main() -> None:
    parser = argparse.ArgumentParser(description="snapshot the current world into a new one")
    parser.add_argument("name", nargs="?",
                        help="world name under worlds/ (default: smallest free world_NNN)")
    parser.add_argument("--to", default=None,
                        help="target world: a bare name means worlds/<name>; a path is "
                             "used as is, and its last component is the world name")
    args = parser.parse_args()
    if args.name and args.to:
        sys.exit("error: use either a world name or --to, not both")
    if args.name and not worlds.valid_name(args.name):
        sys.exit("error: a world name may contain only letters, digits, '.', "
                 "'_', '-' and must not be a reserved Windows name")
    base = ROOT / worlds.WORLDS_DIR
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        sys.exit(f"error: cannot create {base}: {exc}")
    if args.name:
        target = (base / args.name).resolve()
    elif args.to is not None:
        target = worlds.deploy_target(ROOT, args.to).resolve()
    else:
        target = (base / worlds.next_world_name(base)).resolve()
    if not worlds.valid_name(target.name):
        sys.exit(f"error: {target.name!r} cannot be a world name (letters, digits, "
                 "'.', '_', '-'; not a reserved Windows name)")
    if target == ROOT.resolve():
        sys.exit("error: refusing to deploy over the source directory")
    if target.exists():
        if not target.is_dir():
            sys.exit(f"error: target is a file: {target}")
        if any(target.iterdir()):
            sys.exit(f"error: target not empty: {target}")
        target.rmdir()                       # rename() needs the path to be free
    try:
        items = load_manifest()
    except worlds.ManifestError as exc:
        sys.exit(f"error: {exc}")
    staging = target.with_name(target.name + ".tmp")
    shutil.rmtree(staging, ignore_errors=True)
    try:
        staging.mkdir(parents=True)
    except OSError as exc:
        sys.exit(f"error: cannot create {staging}: {exc}")
    try:
        copied, total, skipped = worlds.copy_manifest(ROOT, staging, items)
        for relative in skipped:
            print(f"  skip: {relative}")
        if copied == 0:
            sys.exit("error: nothing to deploy")
        target.parent.mkdir(parents=True, exist_ok=True)
        staging.rename(target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    print(f"deployed {copied}/{total} -> {target}")
    print(f"launch: cd \"{launch_hint(target)}\" && python run.py")


if __name__ == "__main__":
    main()
