"""World layout helpers shared by deploy.py, run.py and setup.py.

A world is a directory with a runner, a config and a compose file, created by
copying the files listed in the master `manifest.json`. Runtime artifacts live
in one `world_state/` directory inside the world (and in the repository root
when the root itself runs as a world). Keeping those rules here means the
three entry points cannot drift apart.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

WORLDS_DIR = "worlds"
STATE_DIR = "world_state"

# The files that make a directory a runnable world.
WORLD_FILES = ("scripts/runner.py", "cfg.json", "docker-compose.yml")

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_RESERVED = ({"CON", "PRN", "AUX", "NUL"}
             | {f"COM{i}" for i in range(1, 10)}
             | {f"LPT{i}" for i in range(1, 10)})


class ManifestError(ValueError):
    """manifest.json is missing or malformed."""


def load_manifest(root) -> list[str]:
    """The whitelist of files copied into a world."""
    manifest = Path(root) / "manifest.json"
    if not manifest.is_file():
        raise ManifestError("manifest.json not found")
    try:
        items = json.loads(manifest.read_text(encoding="utf-8-sig")).get("include")
    except (OSError, ValueError) as exc:
        raise ManifestError(f"bad manifest: {exc}") from exc
    if not isinstance(items, list) or not items:
        raise ManifestError("bad manifest")
    return items


def looks_like_world(path) -> bool:
    """True when *path* is a directory holding the three world files."""
    path = Path(path)
    try:
        return path.is_dir() and all((path / relative).is_file()
                                     for relative in WORLD_FILES)
    except OSError:
        return False


def valid_name(name) -> bool:
    """A world name is a flat, Docker-safe path component."""
    return (isinstance(name, str) and bool(_NAME_RE.fullmatch(name))
            and not name.endswith(".")
            and name.upper().split(".")[0] not in _RESERVED)


def next_world_name(base: Path) -> str:
    """world_NNN where N is the highest existing worlds/world_<digits> + 1."""
    try:
        entries = list(Path(base).iterdir())
    except OSError:                     # the worlds/ directory does not exist yet
        entries = []
    numbers = [int(match.group(1)) for path in entries
               if path.is_dir()
               and (match := re.fullmatch(r"world_(\d+)", path.name))]
    return f"world_{max(numbers, default=0) + 1:03d}"


def display(root, path) -> str:
    """Path relative to the repository when inside it, absolute otherwise."""
    try:
        return Path(path).relative_to(root).as_posix()
    except ValueError:
        return str(path)


def copy_manifest(root, target, items: list[str] | None = None):
    """Copy every existing manifest entry into *target*.

    Returns ``(copied, total, skipped)``: missing entries are reported, not
    fatal, because `setup.json` is legitimately absent on a fresh machine.
    """
    root, target = Path(root), Path(target)
    items = list(items) if items is not None else load_manifest(root)
    copied, skipped = 0, []
    for relative in items:
        source = root / relative
        if not source.is_file():
            skipped.append(relative)
            continue
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        copied += 1
    return copied, len(items), skipped
