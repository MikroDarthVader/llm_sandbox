"""Deploy the current environment into a named world.

`python deploy.py <name>` copies every file listed in manifest.json into
`worlds/<name>` atomically. Without a name the next `world_NNN` is created.
The entry point stays a thin wrapper: layout rules live in scripts/worlds.py so
deploy, run and the setup smoke test cannot drift apart.
"""
import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))

import worlds  # noqa: E402  (the entry script sets up its own import path)


def _fail(message: str):
    sys.exit(f"error: {message}")


def load_manifest():
    return worlds.load_manifest(ROOT)


def next_world_name(base):
    return worlds.next_world_name(base)


def valid_name(name: str) -> bool:
    return worlds.valid_name(name)


def display(path) -> str:
    return worlds.display(ROOT, path)


def main():
    parser = argparse.ArgumentParser(
        description="Deploy the current environment into a named world.")
    parser.add_argument("name", nargs="?", default=None,
                        help="world name (default: next worlds/world_NNN)")
    args = parser.parse_args()

    try:
        items = load_manifest()
    except worlds.ManifestError as exc:
        _fail(str(exc))
    base = ROOT / worlds.WORLDS_DIR
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _fail(f"cannot create {base}: {exc}")

    if args.name is None:
        name = next_world_name(base)
    else:
        name = args.name
        if not valid_name(name):
            _fail(f"invalid world name: {name} (use letters, digits, . _ - only)")
    target = (base / name).resolve()
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        _fail(f"target not empty: {target}")

    staging = target.with_name(target.name + ".tmp")
    shutil.rmtree(staging, ignore_errors=True)
    try:
        staging.mkdir(parents=True)
    except OSError as exc:
        _fail(f"cannot create {staging}: {exc}")

    try:
        copied, total, skipped = worlds.copy_manifest(ROOT, staging, items)
        for relative in skipped:
            print(f"  skip: {relative}")
        if copied == 0:
            _fail("nothing to deploy")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target.rmdir()                    # an existing empty target is fine
        staging.rename(target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    print(f"deployed {copied}/{total} -> {target}")
    print(f"launch: cd {display(target)} && python run.py")


if __name__ == "__main__":
    main()
