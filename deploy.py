import argparse, json, re, shutil, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent

def load_manifest():
    mf = ROOT / "manifest.json"
    if not mf.is_file(): sys.exit("error: manifest.json not found")
    items = json.loads(mf.read_text(encoding="utf-8")).get("include")
    if not isinstance(items, list) or not items: sys.exit("error: bad manifest")
    return items

def next_checkpoint():
    base = ROOT / "checkpoints"; base.mkdir(exist_ok=True)
    nums = [int(m.group(1)) for p in base.iterdir()
            if p.is_dir() and (m := re.fullmatch(r"checkpoint_(\d+)", p.name))]
    return base / f"checkpoint_{max(nums, default=0)+1:03d}"

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--to", type=Path, default=None)
    args = ap.parse_args()
    items = load_manifest()
    dst = (args.to or next_checkpoint()).resolve()
    if dst.exists() and any(dst.iterdir()): sys.exit(f"error: target not empty: {dst}")
    tmp = dst.with_name(dst.name + ".tmp"); shutil.rmtree(tmp, ignore_errors=True); tmp.mkdir(parents=True)
    copied = 0
    try:
        for rel in items:
            src = ROOT / rel
            if not src.is_file(): print(f"  skip: {rel}"); continue
            out = tmp / rel; out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, out); copied += 1
        if copied == 0: sys.exit("error: nothing to deploy")
        dst.parent.mkdir(parents=True, exist_ok=True); tmp.rename(dst)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True); raise
    print(f"deployed {copied}/{len(items)} -> {dst}")
    print(f"launch: python run.py {dst.name}")

if __name__ == "__main__": main()