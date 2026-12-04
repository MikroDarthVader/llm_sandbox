"""Host-state helpers shared by every tool subsystem.

Tool subsystems (memory, social, gov, status) keep their state under a single
`state_dir` on the host, never inside the container. This module is the one
place for the mechanics every subsystem repeats: where a state file lives, how
to read and write it safely, how to parse an integer from model arguments and
how to shorten a text for a preview.

Conventions:
  * every public tool result is a plain dict: a result payload or
    ``{"error": "<human readable reason>"}``;
  * JSON is written atomically (``*.tmp`` + replace) so a crash cannot leave a
    truncated state file;
  * reads are tolerant: a missing, broken or BOM-prefixed file yields the
    caller's default instead of raising.
"""
from __future__ import annotations

import json
from pathlib import Path

PREVIEW_CHARS = 80        # ~20 tokens in a system-message preview
DEFAULT_LIMIT = 20        # default page size for read/search tools
MAX_LIMIT = 200           # hard cap on one read/search result


def error(message: str) -> dict:
    """The single error shape every tool returns."""
    return {"error": message}


def state_path(state_dir, *parts) -> Path:
    """Path inside the world's host-side state directory."""
    return Path(state_dir).joinpath(*parts)


def read_json(path, default=None):
    """Tolerant JSON read; `default` on missing, broken or BOM-prefixed files."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def write_json_atomic(path, data, *, indent=1) -> None:
    """Write JSON through a temporary file, then replace the target."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=indent),
                   encoding="utf-8")
    tmp.replace(path)


def as_int(value, name: str = "value"):
    """Strict integer parsing for model-provided arguments.

    Returns ``(number, "")`` or ``(None, "<name> must be an integer")``.
    JSON integers and integer strings pass; booleans and floats do not, because
    silently truncating ``1.9`` to a proposal id would hide a model mistake.
    """
    if isinstance(value, bool) or isinstance(value, float):
        return None, f"{name} must be an integer"
    if isinstance(value, int):
        return value, ""
    if isinstance(value, str):
        try:
            return int(value.strip()), ""
        except ValueError:
            return None, f"{name} must be an integer"
    return None, f"{name} must be an integer"


def as_limit(value, default: int = DEFAULT_LIMIT, maximum: int = MAX_LIMIT):
    """Parse and clamp a page size: ``(limit, "")`` or ``(None, error)``."""
    number, problem = as_int(default if value is None else value, "limit")
    if problem:
        return None, problem
    return max(1, min(number, maximum)), ""


def flatten(text) -> str:
    """Collapse whitespace so previews stay on one line."""
    return " ".join(str(text).split())


def preview(text, limit: int = PREVIEW_CHARS) -> str:
    """One-line preview with an ellipsis when the text is longer than *limit*."""
    flat = flatten(text)
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"
