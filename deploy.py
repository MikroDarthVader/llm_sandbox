import argparse, json, re, shutil, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WORLDS = "worlds"
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | \
            {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}


def load_manifest():
    mf = ROOT / "manifest.json"
    if not mf.is_file(): sys.exit("error: manifest.json not found")
    try:
        items = json.loads(mf.read_text(encoding="utf-8")).get("include")
    except (OSError, json.JSONDecodeError) as exc:
        sys.exit(f"error: bad manifest: {exc}")
    if not isinstance(items, list) or not items: sys.exit("error: bad manifest")
    return items


def next_world_name(base):
    """world_NNN where N is the highest existing worlds/world_<digits> + 1."""
    nums = [int(m.group(1)) for p in base.iterdir()
            if p.is_dir() and (m := re.fullmatch(r"world_(\d+)", p.name))]
    return f"world_{max(nums, default=0) + 1:03d}"


def valid_name(name):
    """A world name is a flat, Docker-safe path component."""
    return (isinstance(name, str) and bool(_NAME_RE.fullmatch(name))
            and not name.endswith(".")
            and name.upper().split(".")[0] not in _RESERVED)


def display(path):
    """Target relative to ROOT when inside it, absolute otherwise."""
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def main():
    ap = argparse.ArgumentParser(
        description="Deploy the current environment into a named world.")
    ap.add_argument("name", nargs="?", default=None,
                    help="world name (default: next worlds/world_NNN)")
    args = ap.parse_args()
    items = load_manifest()
    base = ROOT / WORLDS
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        sys.exit(f"error: cannot create {base}: {exc}")
    if args.name is None:
        name = next_world_name(base)
    else:
        name = args.name
        if not valid_name(name):
            sys.exit(f"error: invalid world name: {name} (use letters, digits, "
                     ". _ - only)")
    dst = (base / name).resolve()
    if dst.exists() and (not dst.is_dir() or any(dst.iterdir())):
        sys.exit(f"error: target not empty: {dst}")
    tmp = dst.with_name(dst.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        tmp.mkdir(parents=True)
    except OSError as exc:
        sys.exit(f"error: cannot create {tmp}: {exc}")
    copied = 0
    try:
        for rel in items:
            src = ROOT / rel
            if not src.is_file(): print(f"  skip: {rel}"); continue
            out = tmp / rel; out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, out); copied += 1
        if copied == 0: sys.exit("error: nothing to deploy")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists(): dst.rmdir()      # existing empty target: fine
        tmp.rename(dst)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True); raise
    print(f"deployed {copied}/{len(items)} -> {dst}")
    print(f"launch: cd {display(dst)} && python run.py")


if __name__ == "__main__": main()
