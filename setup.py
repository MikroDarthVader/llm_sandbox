#!/usr/bin/env python3
"""setup.py - bring the llm_sandbox environment up on Windows + CUDA.

stdlib only: the script runs before a venv exists.
Phases: python -> docker -> llama -> model -> port -> context -> server -> smoke -> report.

    python setup.py            interactive: asks for whatever is missing in setup.json
    python setup.py --check    diagnostics only: no setup.json writes, no traffic
                               (the log file is still appended)
    python setup.py --reset    ignore setup.json
    python setup.py --deep     full smoke with the real LLM + model sha256

The script never makes important decisions: model, port, context and every
download are confirmed by a human. There is deliberately no --yes.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import http.client
import io
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
SETUP_JSON = REPO_ROOT / "setup.json"
VENV_DIR = REPO_ROOT / "venv"
MODELS_DIR = REPO_ROOT / "models"
LOGS_DIR = REPO_ROOT / "logs"
TOOLS_DIR = REPO_ROOT / "llama.cpp"
SETUP_LOG = LOGS_DIR / "setup.log"
LLAMA_LOG = LOGS_DIR / "llama-server.log"

# World layout rules (manifest, copy, world detection) live in scripts/worlds.py
# so setup, deploy.py and run.py cannot drift apart.
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import worlds as worldlib  # noqa: E402

CACHE_VERSION = 3    # 2 -> 3: the old cache could hold an auto-selected model
MIN_PYTHON = (3, 10)
MIN_CTX = 4096                      # below this a model is pointless
DEFAULT_CTX = 131072
BUFFER_MIB = 1280                   # CUDA graphs + headroom (+817 MiB measured)
IMAGE = "ubuntu:22.04"
LLAMA_HOST = "127.0.0.1"
PORT_CANDIDATES = (8090, 8080, 8091, 8181, 18090)

GH_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases/latest"
# Mirrors proxy both api.github.com and releases/download. v4 answered 200 for
# both in the measurements.
GH_MIRRORS = (
    "https://v4.gh-proxy.org/",
    "https://gh-proxy.com/",
    "https://ghfast.top/",
    "https://ghproxy.net/",
    "https://gh.llkk.cc/",
    "https://gh.ddlc.top/",
)
PINNED_LLAMA_TAG = "b7075"          # used when api.github.com is unavailable
LLAMA_CUDA_PREF = ("12.4", "12.6", "12.8", "12", "13.0")

UA = "llm_sandbox-setup/1.0"
MIB = 1024 * 1024

_PHASE_STATUS: dict[str, str] = {}
_WARNINGS: list[str] = []
_SSL_FALLBACK_USED = False
_ASK_TRIES = 3
_MODEL_REQUEST = ""                 # --model NAME (not a path) to search on HF
_API_KEY = ""                       # llama-server token; empty = not configured


# --------------------------------------------------------------------------- #
# Infrastructure
# --------------------------------------------------------------------------- #

def _init_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                          # noqa: BLE001
            pass


def log(msg: str, level: str = "INFO") -> None:
    print(f"{time.strftime('%H:%M:%S')} [{level:5s}] {msg}", flush=True)
    LOGS_DIR.mkdir(exist_ok=True)
    try:
        with SETUP_LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{level:5s}] {msg}\n")
    except OSError:
        pass


def warn(msg: str) -> None:
    _WARNINGS.append(msg)
    log(msg, "WARN")


def ask(prompt: str, default: str | None = None) -> str:
    """Empty input takes the default; without one the answer is required."""
    shown = f" [{default}]" if default is not None else ""
    for _ in range(_ASK_TRIES):
        try:
            answer = input(f"{prompt}{shown}: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(130)
        if answer:
            return answer
        if default is not None:
            return default
        log("an answer is required - the script does not choose for you", "WARN")
    log("three empty answers in a row - phase aborted", "ERROR")
    return ""


def ask_choice(prompt: str, default: str, choices: tuple[str, ...]) -> str:
    for _ in range(_ASK_TRIES):
        answer = ask(prompt, default).strip().lower()
        if answer in choices:
            return answer
        log(f"expected one of {choices}", "WARN")
    return default


def _ask_int(prompt: str, default: int) -> int:
    """ask() plus parsing: an empty or non-numeric answer keeps *default*."""
    try:
        return int(ask(prompt, str(default)))
    except ValueError:
        return default


def _check_stop(args, message: str, level: str = "WARN") -> bool:
    """True when a --check run must fail instead of mutating the machine."""
    if not args.check:
        return False
    log(message, level)
    return True


def run(cmd: list[str], timeout: float = 30, *, input_text: str | None = None,
        cwd: Path | None = None, env: dict | None = None) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False, input=input_text,
            cwd=str(cwd) if cwd else None, env=env,
        )
        return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        log(f"timeout {timeout:.0f}s: {' '.join(cmd[:3])}", "WARN")
        return 124, "timeout"
    except FileNotFoundError as exc:
        return 127, f"not found: {exc}"
    except OSError as exc:                        # WinError 193 and friends
        return 127, f"{type(exc).__name__}: {exc}"


def which_exe(name: str) -> str | None:
    """shutil.which with .exe priority: Docker ships a bash wrapper next to the exe."""
    if sys.platform == "win32":
        exe = shutil.which(f"{name}.exe")
        if exe:
            return exe
    exe = shutil.which(name)
    if exe and (sys.platform != "win32" or Path(exe).suffix.lower() == ".exe"):
        return exe
    return None


def normalize_path(raw: str) -> Path | None:
    """MSYS /c/Users/... -> C:/Users/..., ~, quotes, path relative to the repo."""
    if not raw:
        return None
    text = raw.strip().strip('"').strip("'")
    if text.startswith("~"):
        text = str(Path.home()) + text[1:]
    if len(text) >= 3 and text[0] == "/" and text[1].isalpha() and text[2] == "/":
        text = text[1].upper() + ":" + text[2:]
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = REPO_ROOT / path
    return path


def stamp(path: str) -> str:
    try:
        st = os.stat(path)
        return f"{int(st.st_mtime)}:{st.st_size}"
    except OSError:
        return ""


def ram_total_mib() -> int:
    """GlobalMemoryStatusEx: wmic is gone on recent Win11, WMI is blocked in a sandbox."""
    if sys.platform != "win32":
        try:
            return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // MIB
        except (ValueError, OSError):
            return 0

    class _MemStatus(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = _MemStatus()
    status.dwLength = ctypes.sizeof(_MemStatus)
    try:
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.ullTotalPhys // MIB)
    except (AttributeError, OSError):
        pass
    return 0


class Cache:
    """setup.json - the machine cache. Written atomically after every phase."""

    def __init__(self, path: Path, reset: bool = False):
        self.path = path
        self.data: dict = {}
        if reset:
            log("cache reset (--reset), the file will be rewritten")
            return
        if path.exists():
            try:
                # utf-8-sig: a BOM (PowerShell's `Set-Content -Encoding utf8`)
                # must not throw the whole machine cache away.
                self.data = json.loads(path.read_text(encoding="utf-8-sig"))
                if self.data.get("_version") != CACHE_VERSION:
                    log("cache version mismatch - starting empty", "WARN")
                    self.data = {}
            except (OSError, json.JSONDecodeError) as exc:
                log(f"cache unreadable ({exc}), starting empty", "WARN")

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value) -> None:
        self.data[key] = value

    def drop(self, *keys) -> None:
        for key in keys:
            self.data.pop(key, None)

    def save(self) -> None:
        self.data["_version"] = CACHE_VERSION
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------- #
# HTTP + mirrors
# --------------------------------------------------------------------------- #

def _verified_ctx() -> ssl.SSLContext:
    return ssl.create_default_context()


def _unverified_ctx() -> ssl.SSLContext:
    global _SSL_FALLBACK_USED
    if not _SSL_FALLBACK_USED:
        _SSL_FALLBACK_USED = True
        warn("TLS chain is not verified (the server omitted an intermediate "
             "certificate or the provider intercepts it); downloading without "
             "verification, integrity is checked structurally (zip/GGUF) and by sha256")
    return ssl._create_unverified_context()        # noqa: SLF001


def url_candidates(url: str) -> list[str]:
    """The direct URL, then mirrors (for github.com only)."""
    if "://github.com/" not in url and "://api.github.com/" not in url:
        return [url]
    return [url, *(mirror + url for mirror in GH_MIRRORS)]


def http_bytes(url: str, *, timeout: float = 60, first: int | None = None,
               progress: bool = False) -> bytes:
    """GET with fallbacks: candidate x (verified TLS, then unverified on cert errors)."""
    errors: list[str] = []
    for cand in url_candidates(url):
        for ctx_factory in (_verified_ctx, _unverified_ctx):
            try:
                req = urllib.request.Request(cand, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=timeout,
                                            context=ctx_factory()) as resp:
                    if first is not None:
                        return resp.read(first)
                    return _read_with_progress(resp, progress)
            except ssl.SSLCertVerificationError as exc:
                errors.append(f"{cand}: cert ({str(exc)[:60]})")
                continue
            except Exception as exc:                # noqa: BLE001
                errors.append(f"{cand}: {type(exc).__name__} ({str(exc)[:60]})")
                break
    raise RuntimeError("; ".join(errors[-4:]) or "no candidates")


def _progress_tail(got: int, total: int, speed: float) -> str:
    """One progress line for both the in-memory and the on-disk download."""
    if total:
        return (f"{got // MIB}/{total // MIB} MiB "
                f"({100 * got / total:5.1f}%) {speed:5.1f} MiB/s")
    return f"{got // MIB} MiB {speed:5.1f} MiB/s"


def download_to(url: str, dest: Path, *, timeout: float = 900,
                progress: bool = True) -> int:
    """Download to a file with Range resume. Returns the final size.

    An interrupted file stays on disk: the next run continues from where it
    stopped instead of starting over.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    for cand in url_candidates(url):
        for ctx_factory in (_verified_ctx, _unverified_ctx):
            have = dest.stat().st_size if dest.exists() else 0
            headers = {"User-Agent": UA}
            if have:
                headers["Range"] = f"bytes={have}-"
                log(f"resuming at {have // MIB} MiB: {dest.name}")
            try:
                req = urllib.request.Request(cand, headers=headers)
                with urllib.request.urlopen(req, timeout=timeout,
                                            context=ctx_factory()) as resp:
                    mode = "ab" if (have and resp.status == 206) else "wb"
                    if mode == "wb":
                        have = 0
                    total = have + int(resp.headers.get("Content-Length") or 0)
                    started = time.monotonic()
                    got = have
                    with dest.open(mode) as fh:
                        while True:
                            chunk = resp.read(1 << 20)
                            if not chunk:
                                break
                            fh.write(chunk)
                            got += len(chunk)
                            if progress and sys.stdout.isatty():
                                speed = (got - have) / MIB / max(
                                    0.001, time.monotonic() - started)
                                sys.stdout.write(
                                    f"\r    {_progress_tail(got, total, speed)}")
                                sys.stdout.flush()
                    if progress and sys.stdout.isatty():
                        sys.stdout.write("\n")
                        sys.stdout.flush()
                    return dest.stat().st_size
            except ssl.SSLCertVerificationError as exc:
                errors.append(f"{cand}: cert ({str(exc)[:60]})")
                continue
            except Exception as exc:                # noqa: BLE001
                errors.append(f"{cand}: {type(exc).__name__} ({str(exc)[:70]})")
                break
    raise RuntimeError("; ".join(errors[-4:]) or "no candidates")


def _read_with_progress(resp, progress: bool) -> bytes:
    chunks: list[bytes] = []
    got = 0
    started = time.monotonic()
    total = int(resp.headers.get("Content-Length") or 0)
    while True:
        chunk = resp.read(1 << 20)
        if not chunk:
            break
        chunks.append(chunk)
        got += len(chunk)
        if progress:
            speed = got / MIB / max(0.001, time.monotonic() - started)
            sys.stdout.write(f"\r    {_progress_tail(got, total, speed)}")
            sys.stdout.flush()
    if progress:
        sys.stdout.write("\n")
        sys.stdout.flush()
    return b"".join(chunks)


def http_json(url: str, *, timeout: float = 20) -> dict | None:
    try:
        raw = http_bytes(url, timeout=timeout)
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:                        # noqa: BLE001
        log(f"json fetch failed {url}: {str(exc)[:160]}", "WARN")
        return None


def sha256_file(path: Path, progress: bool = False) -> str:
    digest = hashlib.sha256()
    size = path.stat().st_size
    done = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(4 * MIB)
            if not chunk:
                break
            digest.update(chunk)
            done += len(chunk)
            if progress:
                pct = 100 * done / size
                sys.stdout.write(f"\r    sha256 {pct:5.1f}%")
                sys.stdout.flush()
    if progress:
        sys.stdout.write("\n")
        sys.stdout.flush()
    return digest.hexdigest()


# --------------------------------------------------------------------------- #
# GGUF metadata (stdlib struct)
# --------------------------------------------------------------------------- #

(U8, I8, U16, I16, U32, I32, F32, BOOL, STR, ARR, U64, I64, F64) = range(13)
_FIXED = {U8: ("<B", 1), I8: ("<b", 1), U16: ("<H", 2), I16: ("<h", 2),
          U32: ("<I", 4), I32: ("<i", 4), F32: ("<f", 4),
          U64: ("<Q", 8), I64: ("<q", 8), F64: ("<d", 8)}

GGUF_WANTED = {
    "general.architecture", "general.name", "general.size_label",
    "tokenizer.chat_template",
}


def _gguf_str(fh) -> str:
    length = struct.unpack("<Q", fh.read(8))[0]
    return fh.read(length).decode("utf-8", "replace")


def _gguf_skip(fh, vtype: int) -> None:
    if vtype in _FIXED:
        fh.seek(_FIXED[vtype][1], os.SEEK_CUR)
    elif vtype == BOOL:
        fh.seek(1, os.SEEK_CUR)
    elif vtype == STR:
        fh.seek(struct.unpack("<Q", fh.read(8))[0], os.SEEK_CUR)
    elif vtype == ARR:
        etype = struct.unpack("<I", fh.read(4))[0]
        count = struct.unpack("<Q", fh.read(8))[0]
        if etype in _FIXED:
            fh.seek(_FIXED[etype][1] * count, os.SEEK_CUR)
        else:
            for _ in range(count):
                _gguf_skip(fh, etype)
    else:
        raise ValueError(f"unknown gguf type {vtype}")


def _gguf_value(fh, vtype: int):
    if vtype in _FIXED:
        fmt, size = _FIXED[vtype]
        return struct.unpack(fmt, fh.read(size))[0]
    if vtype == BOOL:
        return struct.unpack("<B", fh.read(1))[0] != 0
    if vtype == STR:
        return _gguf_str(fh)
    raise ValueError(f"non-scalar gguf type {vtype}")


def _gguf_done(kv: dict) -> bool:
    """Enough metadata to compute KV: architecture, layers and attention dims."""
    arch = kv.get("general.architecture")
    if not arch:
        return False
    if f"{arch}.context_length" not in kv or f"{arch}.block_count" not in kv:
        return False
    has_heads = bool({f"{arch}.attention.head_count_kv",
                      f"{arch}.attention.head_count"} & kv.keys())
    has_dims = ((f"{arch}.attention.key_length" in kv
                 and f"{arch}.attention.value_length" in kv)
                or f"{arch}.embedding_length" in kv)
    return has_heads and has_dims


def _gguf_parse(fh, max_pairs: int = 4096,
                stop_early: bool = False) -> tuple[dict, int] | None:
    """Read KV pairs. stop_early=True is for Range reads: stop at attention."""
    if fh.read(4) != b"GGUF":
        return None
    version = struct.unpack("<I", fh.read(4))[0]
    struct.unpack("<Q", fh.read(8))[0]              # tensor count
    n_kv = struct.unpack("<Q", fh.read(8))[0]
    kv: dict = {}
    try:
        for _ in range(min(n_kv, max_pairs)):
            key = _gguf_str(fh)
            vtype = struct.unpack("<I", fh.read(4))[0]
            arch = kv.get("general.architecture", "")
            interesting = (
                key in GGUF_WANTED
                or (arch and key.startswith(f"{arch}."))
                or (not arch and ".context_length" in key)
            )
            if key == "tokenizer.chat_template":
                kv[key] = True
                _gguf_skip(fh, vtype)
            elif interesting and vtype != ARR:
                kv[key] = _gguf_value(fh, vtype)
            else:
                _gguf_skip(fh, vtype)
            if stop_early and _gguf_done(kv):
                break
    except (ValueError, struct.error, OSError):
        pass                                        # truncated data: return what we have
    return kv, version


def gguf_meta(path: Path, max_pairs: int = 4096) -> dict | None:
    try:
        with path.open("rb") as fh:
            parsed = _gguf_parse(fh, max_pairs, stop_early=False)
    except (OSError, struct.error) as exc:
        log(f"gguf parse failed {path.name}: {type(exc).__name__}: {exc}", "WARN")
        return None
    return None if parsed is None else _gguf_summary(*parsed)


def gguf_meta_bytes(data: bytes) -> dict | None:
    parsed = _gguf_parse(io.BytesIO(data), stop_early=True)
    return None if parsed is None else _gguf_summary(*parsed)


def _gguf_summary(kv: dict, version: int) -> dict:
    arch = str(kv.get("general.architecture") or "")
    layer = arch or ""

    def num(name):
        value = kv.get(f"{layer}.{name}") if layer else None
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    head_count = num("attention.head_count")
    return {
        "gguf_version": version,
        "arch": arch,
        "name": kv.get("general.name") or "",
        "ctx_train": num("context_length"),
        "block_count": num("block_count"),
        "head_count": head_count,
        "head_count_kv": num("attention.head_count_kv") or head_count,
        "key_length": num("attention.key_length"),
        "value_length": num("attention.value_length"),
        "embedding_length": num("embedding_length"),
        "sliding_window": num("attention.sliding_window"),
        "full_attention_interval": num("full_attention_interval"),
        "has_chat_template": bool(kv.get("tokenizer.chat_template")),
    }


def gguf_file_ok(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 1024:
            return False
        with path.open("rb") as fh:
            return fh.read(4) == b"GGUF"
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# Ollama blobs
# --------------------------------------------------------------------------- #

def ollama_models() -> list[dict]:
    """Models from ~/.ollama: the manifest points at the exact model blob."""
    root = Path.home() / ".ollama" / "models"
    found: list[dict] = []
    manifest_dir = root / "manifests"
    if manifest_dir.is_dir():
        for manifest in sorted(manifest_dir.rglob("*")):
            if not manifest.is_file():
                continue
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            for layer in data.get("layers", []):
                if layer.get("mediaType") != "application/vnd.ollama.image.model":
                    continue
                digest = str(layer.get("digest", "")).replace(":", "-")
                blob = root / "blobs" / digest
                if not gguf_file_ok(blob):
                    continue
                meta = gguf_meta(blob) or {}
                rel = str(manifest.relative_to(manifest_dir)).replace("\\", "/")
                parts = rel.split("/")
                name = f"{parts[-2]}:{parts[-1]}" if len(parts) >= 2 else rel
                found.append({
                    "source": "ollama", "label": name, "path": blob,
                    "size_mib": blob.stat().st_size // MIB, "meta": meta,
                })
    blobs = root / "blobs"
    if blobs.is_dir() and not found:
        for blob in sorted(blobs.iterdir()):
            if not blob.is_file() or blob.stat().st_size < 100 * MIB:
                continue
            if not gguf_file_ok(blob):
                continue
            found.append({
                "source": "ollama", "label": blob.name[:24], "path": blob,
                "size_mib": blob.stat().st_size // MIB, "meta": gguf_meta(blob) or {},
            })
    return found


def local_models() -> list[dict]:
    """Local index: ./models and ollama. Nothing local is downloaded again."""
    found: list[dict] = []
    if MODELS_DIR.is_dir():
        for path in sorted(MODELS_DIR.rglob("*.gguf")):
            if path.name.startswith("mmproj-") or path.suffix == ".part":
                continue
            if not gguf_file_ok(path):
                continue
            found.append({
                "source": "models", "label": path.name, "path": path,
                "size_mib": path.stat().st_size // MIB, "meta": gguf_meta(path) or {},
            })
    return found + ollama_models()


# --------------------------------------------------------------------------- #
# VRAM / context math
# --------------------------------------------------------------------------- #

_GPU_FREE: int | None = None
_GPU_TOTAL: int | None = None


def gpu_free_mib() -> int:
    """Free VRAM. nvidia-smi is called once per run (~1s)."""
    global _GPU_FREE
    if _GPU_FREE is None:
        _GPU_FREE = gpu_usage_mib()[0]
    return _GPU_FREE


def gpu_total_mib() -> int:
    """Total VRAM of the card (not what is free right now)."""
    global _GPU_TOTAL
    if _GPU_TOTAL is None:
        _GPU_TOTAL = gpu_usage_mib()[1]
    return _GPU_TOTAL


def gpu_usage_mib() -> tuple[int, int]:
    """(free, total) in one nvidia-smi call."""
    if not which_exe("nvidia-smi"):
        return 0, 0
    rc, out = run(["nvidia-smi", "--query-gpu=memory.total,memory.free",
                   "--format=csv,noheader,nounits"], timeout=15)
    if rc != 0 or not out.strip():
        return 0, 0
    parts = [p.strip() for p in out.strip().splitlines()[0].split(",")]
    try:
        total, free = int(parts[0]), int(parts[1])
    except (ValueError, IndexError):
        return 0, 0
    return free, total


def gpu_name() -> str:
    if not which_exe("nvidia-smi"):
        return ""
    rc, out = run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                  timeout=15)
    return out.strip().splitlines()[0].strip() if rc == 0 and out.strip() else ""


def kv_bytes_per_token(meta: dict) -> tuple[float, float, bool]:
    """(bytes per token, constant MiB overhead, whether the math is exact).

    Exact only for gemma4: measured in diff01.md. Hybrid attention (sliding
    window, linear attention) is not estimated at all.
    """
    arch = (meta.get("arch") or "").lower()
    if arch.startswith("gemma4"):
        # 4 global layers at 16 KiB/token; SWA layers add a fixed 40 MiB.
        return 16 * 1024.0, 40.0, True
    if meta.get("full_attention_interval") or meta.get("sliding_window"):
        return 0.0, 0.0, False          # hybrid attention: the formula does not hold
    blocks = meta.get("block_count")
    heads = meta.get("head_count_kv") or meta.get("head_count")
    klen = meta.get("key_length")
    vlen = meta.get("value_length")
    if not blocks or not heads:
        return 0.0, 0.0, False
    if not klen or not vlen:
        embed = meta.get("embedding_length")
        head_count = meta.get("head_count") or heads
        if not embed or not head_count:
            return 0.0, 0.0, False
        klen = vlen = embed / head_count
    # K and V, fp16, on every layer with KV heads.
    return 2.0 * blocks * heads * (klen + vlen) * 2.0, 0.0, False


def plan_context(meta: dict, weights_mib: int, free_mib: int,
                 buffer_mib: int = BUFFER_MIB) -> dict:
    per_token, overhead_mib, exact = kv_bytes_per_token(meta)
    plan = {"per_token_kib": per_token / 1024.0, "overhead_mib": overhead_mib,
            "exact": exact, "estimable": per_token > 0, "weights_mib": weights_mib,
            "free_mib": free_mib, "buffer_mib": buffer_mib, "ctx_max": 0,
            "ctx_train": meta.get("ctx_train"), "reason": ""}
    if per_token <= 0:
        plan["reason"] = "KV not estimable: hybrid attention or missing GGUF fields"
        return plan
    room_mib = free_mib - weights_mib - buffer_mib - overhead_mib
    if room_mib <= 0:
        plan["reason"] = (f"weights {weights_mib} MiB + buffers {buffer_mib} MiB + "
                          f"overhead {overhead_mib:.0f} MiB do not fit in {free_mib} MiB")
        return plan
    max_tokens = int(room_mib * MIB // per_token)
    ctx = min(int(meta.get("ctx_train") or DEFAULT_CTX), max_tokens)
    ctx = (ctx // 1024) * 1024
    plan["ctx_max"] = ctx
    return plan


def fits_weights(meta: dict, weights_mib: int, free_mib: int) -> bool:
    """Hard gate: do weights and buffers fit, ignoring KV."""
    _, overhead_mib, _ = kv_bytes_per_token(meta)
    return weights_mib + BUFFER_MIB + overhead_mib <= free_mib


# --------------------------------------------------------------------------- #
# Ports (winnat/Hyper-V) and processes
# --------------------------------------------------------------------------- #

_EXCLUDED_CACHE: list[tuple[int, int]] | None = None


def excluded_port_ranges() -> list[tuple[int, int]]:
    """Hyper-V/winnat ranges. netsh is called once per run."""
    global _EXCLUDED_CACHE
    if _EXCLUDED_CACHE is not None:
        return _EXCLUDED_CACHE
    if sys.platform != "win32":
        _EXCLUDED_CACHE = []
        return _EXCLUDED_CACHE
    rc, out = run(["netsh", "interface", "ipv4", "show", "excludedportrange",
                   "protocol=tcp"], timeout=15)
    ranges: list[tuple[int, int]] = []
    if rc == 0:
        for line in out.splitlines():
            match = re.match(r"\s*(\d{2,5})\s+(\d{2,5})\b", line)
            if match:
                ranges.append((int(match.group(1)), int(match.group(2))))
    _EXCLUDED_CACHE = ranges
    return ranges


def port_state(port: int) -> tuple[bool, str]:
    if not (1024 <= port <= 65535):
        return False, "port outside 1024..65535"
    for start, end in excluded_port_ranges():
        if start <= port <= end:
            return False, (f"port {port} is reserved by Hyper-V/winnat "
                           f"({start}-{end}); stopping winnat breaks Docker NAT")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError as exc:
        return False, f"port {port} is busy: {exc}"
    finally:
        sock.close()
    return True, "free"


def proc_image(pid: int) -> str:
    rc, out = run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                  timeout=10)
    if rc != 0 or not out:
        return ""
    first = out.splitlines()[0]
    if "No tasks" in first or first.startswith("INFO"):
        return ""
    parts = [p.strip('"') for p in first.split('","')]
    return parts[0] if parts else ""


def proc_cmdline(pid: int) -> str:
    if proc_image(pid) == "":
        return ""
    rc, out = run(["powershell", "-NoProfile", "-Command",
                   f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}')"
                   ".CommandLine"], timeout=20)
    return out.strip() if rc == 0 else ""


def is_our_llama(pid: int, port: int) -> bool:
    image = proc_image(pid).lower()
    if "llama" not in image:
        return False
    cmdline = proc_cmdline(pid)
    # Exact port token: "8090" must not match "--port 18090" in another process.
    return not cmdline or re.search(rf"(?<!\d){int(port)}(?!\d)", cmdline) is not None


def kill_pid(pid: int) -> bool:
    rc, _ = run(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=20)
    return rc == 0


def pid_on_port(port: int) -> int | None:
    """PID listening on *port* (TCP), from netstat -ano. None = unknown."""
    if sys.platform != "win32":
        return None
    rc, out = run(["netstat", "-ano", "-p", "tcp"], timeout=15)
    if rc != 0:
        return None
    suffix = f":{port}"
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if not parts[1].endswith(suffix) or parts[3].upper() != "LISTENING":
            continue
        try:
            return int(parts[4])
        except ValueError:
            continue
    return None


def recover_api_key(cache: Cache, port: int) -> str:
    """Read a running llama-server's token from its command line.

    Losing setup.json (--reset or a manual delete) must not start a second
    server: the first one already holds VRAM and cannot be reused without its
    token. We started that process ourselves, so its token is in its cmdline.
    """
    pid = pid_on_port(port)
    if not pid:
        return ""
    cmdline = proc_cmdline(pid)
    match = re.search(r"--api-key\s+(\S+)", cmdline) if cmdline else None
    if not match:
        return ""
    key = match.group(1)
    cache.set("api_key", key)
    cache.set("server_pid", pid)
    cache.set("server_cmd", mask_server_cmd(cmdline, key))
    return key


# --------------------------------------------------------------------------- #
# Phase: python + venv
# --------------------------------------------------------------------------- #

def _python_ok(exe: str) -> tuple[bool, str]:
    if (sys.platform == "win32" and Path(exe).exists()
            and Path(exe).suffix.lower() != ".exe"):
        return False, f"not a PE binary: {exe}"
    rc, out = run([exe, "-c",
                   "import sys; print('.'.join(map(str, sys.version_info[:3])));"
                   "print(sys.executable)"], timeout=15)
    if rc != 0:
        return False, f"exit {rc}: {out[:160]}"
    lines = out.strip().splitlines()
    if len(lines) < 2:
        return False, f"unexpected output: {out[:160]}"
    try:
        major, minor = (int(x) for x in lines[0].split(".")[:2])
    except ValueError:
        return False, f"cannot parse version: {lines[0]}"
    if (major, minor) < MIN_PYTHON:
        return False, f"version {lines[0]} < {MIN_PYTHON[0]}.{MIN_PYTHON[1]}"
    return True, lines[1].strip()


def find_python() -> str | None:
    for cand in ("py", "python", "python3"):
        exe = which_exe(cand)
        if not exe:
            continue
        ok, info = _python_ok(exe)
        if ok:
            return info
    for typical in (
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Python",
        Path("C:/Python312"), Path("C:/Python311"),
    ):
        if not typical.is_dir():
            continue
        for exe in sorted(typical.glob("Python3*/python.exe")):
            ok, info = _python_ok(str(exe))
            if ok:
                return info
    return None


def winget_install(package: str, *, timeout: float = 900,
                   scope: str | None = None) -> bool:
    """Install a winget package. Windows may ask for UAC - cannot be bypassed."""
    if not which_exe("winget"):
        warn("winget not found")
        return False
    cmd = ["winget", "install", package, "--silent",
           "--accept-package-agreements", "--accept-source-agreements"]
    if scope:
        cmd += ["--scope", scope]
    log(f"installing {package} via winget (Windows may ask for admin rights)")
    rc, out = run(cmd, timeout=timeout)
    if rc != 0:
        log(f"winget returned {rc}: {out[:300]}", "ERROR")
        return False
    return True


def install_python() -> str | None:
    if not winget_install("Python.Python.3.12", scope="user"):
        return None
    return find_python()


def requirements_text() -> str:
    """requirements.txt contents (empty string = no dependencies)."""
    req = REPO_ROOT / "requirements.txt"
    try:
        return req.read_text(encoding="utf-8").strip() if req.is_file() else ""
    except OSError:
        return ""


def ensure_requirements(venv_python: Path) -> None:
    if not requirements_text():
        return
    pip = (venv_python.with_name("pip.exe") if sys.platform == "win32"
           else venv_python.with_name("pip"))
    log("installing requirements.txt into the venv")
    rc, out = run([str(pip), "install", "-r", str(REPO_ROOT / "requirements.txt")],
                  timeout=900)
    if rc != 0:
        raise RuntimeError(f"pip install failed: {out[:400]}")


def venv_python_path() -> Path:
    return VENV_DIR / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def system_python(cache: Cache) -> str:
    """The validated system interpreter: the cache value or the one running setup."""
    python = cache.get("python")
    return python if python and Path(python).exists() else sys.executable


def world_python(cache: Cache) -> str:
    """The interpreter that runs a world: the venv if usable, else system python.

    A venv inside a Low-labelled directory runs as Low and can neither write
    worlds nor reach Docker; such a venv is marked venv_unusable.
    """
    venv = cache.get("venv")
    if cache.get("venv_unusable") or not venv:
        return system_python(cache)
    return str(venv)


def _probe_writable(worlds: Path, python: str, tag: str) -> str:
    """Try to create and remove a directory with the given interpreter."""
    probe = worlds / f".{tag}_probe_{os.getpid()}"
    rc, out = run([python, "-c",
                   "import os,sys; os.mkdir(sys.argv[1]); os.rmdir(sys.argv[1])",
                   str(probe)], timeout=30)
    return "" if rc == 0 else (out[:120] or f"rc={rc}")


def _worlds_dir_problem() -> str:
    """Can setup itself write where the worlds live? Empty string = yes."""
    worlds = REPO_ROOT / worldlib.WORLDS_DIR
    try:
        worlds.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return f"setup cannot write to {worlds}: {exc}"
    problem = _probe_writable(worlds, sys.executable, "setup")
    return f"setup cannot write to {worlds}: {problem}" if problem else ""


def _venv_docker_problem(venv_python: Path, cache: Cache) -> str:
    """Can this interpreter's children reach the Docker daemon? Empty = yes.

    A Low-integrity venv cannot open the Docker named pipe even when the daemon
    runs, because Windows gives the child process min(token, file) integrity.
    Permission denied is conclusive; a stopped daemon is not the venv's fault.
    """
    docker = cache.get("docker") or find_docker()
    if not docker or not Path(str(docker)).exists():
        return ""
    code = ("import subprocess,sys\n"
            "p = subprocess.run(sys.argv[1:], capture_output=True, text=True)\n"
            "sys.stdout.write((p.stdout or '') + (p.stderr or ''))\n"
            "sys.exit(p.returncode)\n")
    rc, out = run([str(venv_python), "-c", code, docker, "version",
                   "--format", "{{.Server.Version}}"], timeout=40)
    if rc == 0:
        return ""
    if _access_denied(out):
        return "venv cannot reach the Docker named pipe (permission denied)"
    return ""                       # daemon down or another cause: not the venv


def _venv_worlds_problem(venv_python: Path, cache: Cache) -> str:
    """Why this venv cannot run worlds. Empty string = it can.

    Windows creates a process with integrity min(user, file). A venv created
    inside a Low-labelled directory inherits the label, so its python runs as
    Low: it cannot write to Medium directories (WinError 5) and cannot reach
    Docker. The worlds directory itself inherits Low, so the write probe alone
    is not enough - the Docker probe is the decisive one.
    """
    worlds = REPO_ROOT / worldlib.WORLDS_DIR
    problem = _probe_writable(worlds, str(venv_python), "venv")
    if problem:
        return f"venv cannot write to {worlds} ({problem})"
    return _venv_docker_problem(venv_python, cache)


def phase_python(cache: Cache, args) -> str:
    status = "ok"
    python = cache.get("python")
    if python and Path(python).exists():
        ok, info = _python_ok(python)
        if not ok:
            log(f"cached python is unusable: {info}", "WARN")
            cache.drop("python")
            python = None
        else:
            python = info
    if not python:
        ok, info = _python_ok(sys.executable)
        found = info if ok else find_python()
        if not found:
            if _check_stop(args, "python 3.10+ not found", "ERROR"):
                return "fail"
            found = install_python()
            if not found:
                log("python is not installed. Install it from python.org "
                    "(tick Add to PATH) and run setup again", "ERROR")
                return "fail"
            status = "fixed"
        python = found
        log(f"python: {python}")
        cache.set("python", python)

    venv_python = venv_python_path()
    if venv_python.exists():
        ok, info = _python_ok(str(venv_python))
        if ok:
            dir_problem = "" if args.check else _worlds_dir_problem()
            if dir_problem:
                log(dir_problem, "ERROR")
                return "fail"
            problem = "" if args.check else _venv_worlds_problem(venv_python, cache)
            if problem and not cache.get("venv_unusable"):
                warn(f"{problem}; recreating the venv")
                shutil.rmtree(VENV_DIR, ignore_errors=True)
            else:
                if problem:
                    log("venv has reduced integrity - worlds run on system python")
                    cache.set("venv_unusable", problem[:200])
                else:
                    cache.drop("venv_unusable")
                cache.set("venv", info)
                if not args.check:
                    ensure_requirements(venv_python)
                log(f"venv: {info}")
                return status
        else:
            log("venv is broken - recreating", "WARN")
            shutil.rmtree(VENV_DIR, ignore_errors=True)
    if _check_stop(args, "venv is missing (it will be created in a normal run)"):
        return "fail"

    log(f"creating venv: {VENV_DIR}")
    rc, out = run([python, "-m", "venv", str(VENV_DIR)], timeout=300)
    if not venv_python.exists():
        log(f"venv not created: {out[:300]}", "ERROR")
        return "fail"
    if rc != 0:
        # ensurepip can fail (broken TEMP permissions, trimmed python build).
        # The project is stdlib-only: pip is only needed for requirements.txt.
        if requirements_text():
            log(f"venv without pip, but requirements.txt is not empty: {out[:200]}",
                "ERROR")
            return "fail"
        warn(f"venv created without pip (ensurepip: {out[:120]}); requirements.txt "
             "is empty - this does not block the project")
    ok, info = _python_ok(str(venv_python))
    if not ok:
        log(f"venv python is unusable: {info}", "ERROR")
        return "fail"
    dir_problem = _worlds_dir_problem()
    if dir_problem:
        log(dir_problem, "ERROR")
        return "fail"
    problem = _venv_worlds_problem(venv_python, cache)
    if problem:
        warn(f"{problem}; worlds will run on system python ({sys.executable}). "
             "Most likely the repository directory is Low-labelled (the sandbox "
             "does this): everything inside inherits the label and runs with "
             "reduced integrity. The venv stays for pip")
        cache.set("venv_unusable", problem[:200])
    else:
        cache.drop("venv_unusable")
    cache.set("venv", info)
    ensure_requirements(venv_python)
    return "fixed"


# --------------------------------------------------------------------------- #
# Phase: docker
# --------------------------------------------------------------------------- #

def find_docker() -> str | None:
    exe = which_exe("docker")
    if exe:
        return exe
    typical = Path("C:/Program Files/Docker/Docker/resources/bin/docker.exe")
    return str(typical) if typical.is_file() else None


def docker_exe(cache: Cache) -> str:
    """The docker binary setup validated. Every consumer goes through this."""
    return cache.get("docker") or "docker"


def install_docker_desktop() -> str | None:
    """Install Docker Desktop via winget. Windows asks for UAC - cannot be bypassed."""
    answer = ask_choice("Docker Desktop not found. Install it via winget? (y/n)", "y",
                        ("y", "n"))
    if answer != "y":
        return None
    if not winget_install("Docker.DockerDesktop", timeout=1800):
        return None
    exe = Path("C:/Program Files/Docker/Docker/resources/bin/docker.exe")
    return str(exe) if exe.is_file() else find_docker()


def _access_denied(text: str) -> bool:
    """Windows reports a blocked Docker named pipe as one of these errors."""
    lowered = text.lower()
    return "permission denied" in lowered or "access is denied" in lowered


def docker_state(docker: str) -> tuple[str, str]:
    """up | denied | down - and why exactly.

    `docker info --format` returns 0 even on a broken connection, while
    `docker version --format {{.Server.Version}}` returns 1. "permission
    denied" on the named pipe means "the pipe is not reachable", not "the
    daemon is not running": different diagnoses, different fixes.
    """
    if sys.platform == "win32" and Path(docker).suffix.lower() != ".exe":
        return "down", f"refusing to run a non-exe: {docker}"
    rc, out = run([docker, "version", "--format", "{{.Server.Version}}"], timeout=25)
    lowered = out.lower()
    if rc == 0 and out.strip() and "error during connect" not in lowered:
        return "up", out.strip()
    if _access_denied(out):
        return "denied", out.strip()
    return "down", out.strip()


def docker_alive(docker: str) -> bool:
    return docker_state(docker)[0] == "up"


def start_docker_desktop(cache: Cache, args) -> bool:
    desktop = cache.get("docker_desktop")
    if not desktop or not Path(desktop).exists():
        typical = Path("C:/Program Files/Docker/Docker/Docker Desktop.exe")
        desktop = str(typical) if typical.is_file() else ""
        if not desktop:
            desktop = ask("Path to Docker Desktop.exe", "") or ""
            path = normalize_path(desktop)
            desktop = str(path) if path else ""
        if not desktop:
            return False
        cache.set("docker_desktop", desktop)
    log(f"starting Docker Desktop: {desktop}")
    flags = 0x00000008 | 0x00000200 if sys.platform == "win32" else 0
    try:
        subprocess.Popen([desktop], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                         creationflags=flags)
    except OSError as exc:
        log(f"start failed: {exc}", "ERROR")
        return False
    docker = cache.get("docker")
    for i in range(24):
        time.sleep(5)
        if docker_alive(docker):
            log(f"daemon is up after {(i + 1) * 5}s")
            return True
        sys.stdout.write(f"\r    waiting for the daemon... {(i + 1) * 5}s")
        sys.stdout.flush()
    sys.stdout.write("\n")
    log("daemon did not come up within 120s", "ERROR")
    log("start Docker Desktop manually from the Start menu: accept the admin "
        "prompt or the WSL update if it appears, then rerun setup", "ERROR")
    return False


def phase_docker(cache: Cache, args) -> str:
    status = "ok"
    docker = cache.get("docker")
    if not (docker and Path(docker).exists() and Path(docker).suffix.lower() == ".exe"):
        if docker:
            log(f"cached docker is not an exe ({docker}) - searching again", "WARN")
        found = find_docker()
        if not found:
            if _check_stop(args, "docker.exe not found (a normal run would "
                                 "offer to install it)"):
                return "fail"
            found = install_docker_desktop()
            if not found:
                log("Docker Desktop is not installed - install it from docker.com "
                    "and rerun setup", "ERROR")
                return "fail"
        cache.set("docker", found)
        docker = found
        status = "fixed"
        log(f"docker: {docker}")

    state, detail = docker_state(docker)
    if state == "denied":
        log(f"Docker is running, but its pipe is not reachable: {detail[:200]}",
            "ERROR")
        log("this is an environment restriction (permissions/sandbox), not a "
            "Docker setting; the docker phase and smoke only work where the pipe "
            "is reachable", "ERROR")
        return "fail"
    if state != "up":
        log("the Docker daemon does not respond", "WARN")
        if args.check:
            return "fail"
        consent = cache.get("docker_autostart_ok")
        if consent is None:
            answer = ask_choice("Docker Desktop is not running. Start it? (y/n)", "y",
                                ("y", "n"))
            if answer != "y":
                log("start Docker Desktop and rerun setup", "ERROR")
                return "fail"
            cache.set("docker_autostart_ok", True)
        if not start_docker_desktop(cache, args):
            return "fail"
        status = "fixed"

    rc, out = run([docker, "compose", "version", "--short"], timeout=20)
    if rc != 0:
        log(f"docker compose v2 is unavailable: {out[:200]}", "ERROR")
        log("update Docker Desktop", "ERROR")
        return "fail"
    compose_version = out.strip().splitlines()[0] if out.strip() else "?"
    cache.set("compose_version", compose_version)

    rc, _ = run([docker, "image", "inspect", IMAGE], timeout=20)
    if rc != 0:
        if _check_stop(args, f"the {IMAGE} image is missing (a normal run would pull it)"):
            return "fail"
        answer = ask_choice(f"Pull the {IMAGE} image (~30 MB)? (y/n)", "y", ("y", "n"))
        if answer != "y":
            return "fail"
        log(f"pulling {IMAGE}")
        rc, out = run([docker, "pull", IMAGE], timeout=900)
        if rc != 0:
            log(f"pull failed: {out[:300]}", "ERROR")
            return "fail"
        status = "fixed"
    cache.set("image", IMAGE)
    log(f"docker: compose {compose_version}, image {IMAGE} is present")
    return status


# --------------------------------------------------------------------------- #
# Phase: llama.cpp
# --------------------------------------------------------------------------- #

def find_llama(cache: Cache) -> tuple[list[str] | None, str]:
    cached = cache.get("llama_exe")
    if cached and Path(cached).exists():
        sub = cache.get("llama_subcmd")
        return [cached] + ([sub] if sub else []), "cache"

    for name in ("llama-server", "llama"):
        exe = which_exe(name)
        if exe:
            if "llama-server" in Path(exe).name.lower():
                return [exe], f"PATH: {exe}"
            return [exe, "serve"], f"PATH: {exe} serve"

    if TOOLS_DIR.is_dir():
        for path in TOOLS_DIR.rglob("llama-server.exe"):
            return [str(path)], f"local: {path}"

    for base in (Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "llama.cpp",
                 Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Links",
                 Path("C:/llama.cpp"), Path.home() / "llama.cpp"):
        if not base.is_dir():
            continue
        for path in base.rglob("llama-server.exe"):
            return [str(path)], f"typical location: {path}"
        for path in base.rglob("llama.exe"):
            return [str(path), "serve"], f"typical location: {path}"
    return None, "not found"


def llama_release() -> dict | None:
    """Latest release from api.github.com (directly or through a mirror)."""
    data = http_json(GH_API)
    return data if isinstance(data, dict) and data.get("assets") is not None else None


def pick_llama_assets(release: dict | None, tag: str) -> tuple[str, str | None, str]:
    """(main, cudart, cuda). Prefer 12.x: driver 560 supports it.

    Without a release (api.github.com is unreachable) the asset names are
    built from the template.
    """
    names = [a.get("name", "") for a in (release or {}).get("assets", [])]
    main_re = re.compile(r"^llama-.+-bin-win-cu(?:da-)?(\d+(?:\.\d+)?)-x64\.zip$")
    cudart_re = re.compile(r"^cudart-.*win-cu(?:da-)?(\d+(?:\.\d+)?)-x64\.zip$")

    def best(regex) -> tuple[str, str] | None:
        options = []
        for name in names:
            match = regex.match(name)
            if match:
                options.append((match.group(1), name))
        if not options:
            return None
        for pref in LLAMA_CUDA_PREF:
            for cuda, name in options:
                if cuda == pref:
                    return cuda, name
        options.sort(key=lambda item: [int(x) for x in item[0].split(".")])
        return options[0]

    main = best(main_re)
    if main is None:
        cuda = LLAMA_CUDA_PREF[0]
        return (f"llama-{tag}-bin-win-cuda-{cuda}-x64.zip",
                f"cudart-llama-bin-win-cuda-{cuda}-x64.zip", cuda)
    cuda, main_name = main
    cudart = best(cudart_re)
    cudart_name = cudart[1] if cudart and cudart[0] == cuda else None
    return main_name, cudart_name, cuda


def install_llama(cache: Cache, args) -> tuple[list[str] | None, str]:
    release = llama_release()
    tag = (release or {}).get("tag_name") or cache.get("llama_tag") or PINNED_LLAMA_TAG
    main_name, cudart_name, cuda = pick_llama_assets(release, tag)
    if release is None:
        log(f"api.github.com is unreachable - using pinned build {tag}", "WARN")
    base = f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/"
    log(f"installing llama.cpp {tag} (cu{cuda}) into {TOOLS_DIR}")

    def fetch_zip(name: str) -> bool:
        archive_path = LOGS_DIR / name
        try:
            download_to(base + name, archive_path, timeout=1800, progress=True)
        except RuntimeError as exc:
            log(f"{name}: {str(exc)[:300]}", "ERROR")
            return False
        if not zipfile.is_zipfile(archive_path):
            head = archive_path.read_bytes()[:16]
            log(f"{name}: not a zip ({head!r}) - probably a mirror stub page",
                "ERROR")
            archive_path.unlink(missing_ok=True)
            return False
        extracted_mib = archive_path.stat().st_size // MIB
        try:
            with zipfile.ZipFile(archive_path) as archive:
                archive.extractall(TOOLS_DIR)
        except (zipfile.BadZipFile, OSError) as exc:
            log(f"{name}: extraction failed: {exc}", "ERROR")
            return False
        finally:
            archive_path.unlink(missing_ok=True)
        log(f"{name}: extracted ({extracted_mib} MiB)")
        return True

    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    if not fetch_zip(main_name):
        return None, "download failed"
    if cudart_name and not fetch_zip(cudart_name):
        warn(f"cudart ({cudart_name}) did not download - llama-server may miss "
             "the CUDA runtime")

    for path in TOOLS_DIR.rglob("llama-server.exe"):
        cache.set("llama_tag", tag)
        cache.set("llama_cuda", cuda)
        return [str(path)], f"installed: {path}"
    return None, "llama-server.exe not found after extraction"


def parse_help_flags(help_text: str) -> set[str]:
    flags = set(re.findall(r"--[a-z][a-z0-9-]+", help_text))
    flags.update(re.findall(r"(?:^|[\s,])(-[a-zA-Z]{1,3})(?=[\s,:]|$)", help_text, re.M))
    return flags


def llama_flags_ok(cmd: list[str], flags: set[str], cache: Cache) -> bool:
    if "--jinja" not in flags:
        log("this build has no --jinja: without it there are no tool calls",
            "ERROR")
        log("install a current llama.cpp build", "ERROR")
        return False
    if not ({"-c", "--ctx-size"} & flags):
        log("this build has no -c/--ctx-size", "ERROR")
        return False
    if not ({"--host", "--port"} <= flags):
        log("this build has no --host/--port", "ERROR")
        return False
    for name, variants in (("reasoning", ("--reasoning-budget", "--reasoning")),
                           ("no-mmproj", ("--no-mmproj",)),
                           ("cache-ram", ("--cache-ram",)),
                           ("flash-attn", ("-fa", "--flash-attn"))):
        if not (set(variants) & flags):
            warn(f"this build has no {name} flags - that setting is skipped")
    cache.set("llama_flags", sorted(flags))
    return True


def phase_llama(cache: Cache, args) -> str:
    status = "ok"
    cmd, source = find_llama(cache)
    cached_stamp = cache.get("llama_exe_stamp")
    if cmd:
        exe = cmd[0]
        if cached_stamp and cached_stamp == stamp(exe) and cache.get("llama_flags"):
            log(f"llama: {exe} (fingerprint matches)")
            return "ok"
        log(f"llama: {source}")
    else:
        if _check_stop(args, "llama.cpp not found (a normal run would "
                             "install it from GitHub)"):
            return "fail"
        answer = ask_choice("llama.cpp not found. Install the CUDA build from "
                            "GitHub? (y/n)", "y", ("y", "n"))
        if answer != "y":
            log("llama.cpp is not installed. Download a CUDA build from "
                "github.com/ggml-org/llama.cpp/releases and rerun setup", "ERROR")
            return "fail"
        cmd, source = install_llama(cache, args)
        if cmd is None:
            log(f"llama.cpp installation failed: {source}", "ERROR")
            cache.drop("llama_exe", "llama_subcmd", "llama_exe_stamp", "llama_flags")
            return "fail"
        status = "fixed"

    exe = cmd[0]
    subcmd = cmd[1] if len(cmd) > 1 else None

    rc, out = run((cmd + ["--version"]) if subcmd is None else [exe, "--version"],
                  timeout=30)
    version = out.strip().splitlines()[0][:160] if rc == 0 and out.strip() else "?"
    cache.set("llama_version", version)

    rc, help_text = run(cmd + ["--help"], timeout=45)
    if rc != 0:
        log(f"--help returned {rc}: {help_text[:300]}", "ERROR")
        return "fail"
    flags = parse_help_flags(help_text)
    cache.set("llama_help_hash", hashlib.sha256(
        help_text.encode("utf-8", "replace")).hexdigest()[:16])
    if not llama_flags_ok(cmd, flags, cache):
        return "fail"

    free_mib = gpu_free_mib()
    name = gpu_name()
    if not name:
        log("no CUDA GPU found: only NVIDIA is supported", "ERROR")
        return "fail"
    cache.set("gpu_name", name)
    total_mib = gpu_total_mib()
    if not free_mib:
        warn("free VRAM is unknown - the context has to be set manually")
    else:
        busy = total_mib - free_mib
        log(f"GPU: {name}, {free_mib} MiB free of {total_mib} ({busy} MiB in use)")
    cache.set("vram_free_mib", free_mib)
    cache.set("vram_total_mib", total_mib)
    cache.set("ram_total_mib", ram_total_mib())
    cache.set("llama_exe", exe)
    cache.set("llama_subcmd", subcmd)
    cache.set("llama_exe_stamp", stamp(exe))
    cache.set("llama_version_full", version)
    log(f"llama: {version}, {len(flags)} flags found")
    return status


# --------------------------------------------------------------------------- #
# Phase: model
# --------------------------------------------------------------------------- #

def model_record(path: Path) -> dict:
    meta = gguf_meta(path) or {}
    return {"path": path, "size_mib": path.stat().st_size // MIB, "meta": meta}


def model_fingerprint(record: dict) -> str:
    meta = record["meta"]
    return "|".join(str(x) for x in (
        record["path"], record["size_mib"], meta.get("arch"), meta.get("ctx_train")))


def hf_search(name: str) -> str | None:
    url = ("https://huggingface.co/api/models?search=" + urllib.parse.quote(name)
           + "&filter=gguf&sort=downloads&direction=-1&limit=15")
    data = http_json(url)
    if not data:
        return None
    boost = ("ggml-org", "bartowski", "unsloth", "mradermacher", "google")
    ranked = sorted(
        (m for m in data if m.get("id")),
        key=lambda m: (m.get("id", "").split("/")[0].lower() not in boost,
                       -int(m.get("downloads") or 0)),
    )
    for repo in ranked[:8]:
        print(f"    {repo.get('id')}  down {repo.get('downloads')}  "
              f"likes {repo.get('likes')}")
    return ranked[0].get("id") if ranked else None


def hf_quants(repo: str) -> list[dict]:
    data = http_json(f"https://huggingface.co/api/models/{repo}/tree/main?recursive=true")
    if not isinstance(data, list):
        return []
    quants = []
    for entry in data:
        path = entry.get("path") or ""
        name = os.path.basename(path).lower()
        if not name.endswith(".gguf") or "mmproj" in name or name.endswith(".part"):
            continue
        if re.search(r"-\d{5}-of-\d{5}\.gguf$", name):
            continue                       # sharded models are not supported
        lfs = entry.get("lfs") or {}
        quants.append({
            "file": path,
            "size_mib": int((lfs.get("size") or entry.get("size") or 0) // MIB),
            "sha256": lfs.get("oid") or "",
        })
    return sorted(quants, key=lambda q: q["size_mib"])


def hf_peek_meta(repo: str, filename: str) -> dict | None:
    """GGUF header from the first 128 KiB - before downloading gigabytes."""
    url = f"https://huggingface.co/{repo}/resolve/main/{filename}"
    try:
        head = http_bytes(url, timeout=40, first=128 * 1024)
    except RuntimeError:
        return None
    meta = gguf_meta_bytes(head)
    if meta and not meta.get("arch"):
        return None
    return meta


def download_hf(repo: str, quant: dict, cache: Cache) -> Path | None:
    target = MODELS_DIR / repo / quant["file"]
    expected = quant["size_mib"] * MIB
    if target.is_file() and abs(target.stat().st_size - expected) <= MIB:
        log(f"already downloaded: {target}")
        return target
    part = target.with_suffix(target.suffix + ".part")
    url = f"https://huggingface.co/{repo}/resolve/main/{quant['file']}"
    have = part.stat().st_size // MIB if part.exists() else 0
    log(f"downloading {quant['file']}: {quant['size_mib']} MiB"
        + (f" ({have} MiB present, resuming)" if have else ""))
    try:
        download_to(url, part, timeout=1800, progress=True)
    except RuntimeError as exc:
        log(f"download failed: {str(exc)[:300]}", "ERROR")
        log(f"partial file kept: {part} - rerun setup to resume", "WARN")
        return None
    got_mib = part.stat().st_size // MIB
    if abs(got_mib - quant["size_mib"]) > 1:
        log(f"size mismatch: {got_mib} MiB instead of {quant['size_mib']} MiB",
            "ERROR")
        part.unlink(missing_ok=True)
        return None
    if quant.get("sha256"):
        digest = sha256_file(part, progress=True)
        if digest != quant["sha256"]:
            part.unlink(missing_ok=True)
            log(f"sha256 mismatch: {digest[:16]} != {quant['sha256'][:16]}", "ERROR")
            return None
    part.replace(target)
    log(f"done: {target}")
    return target


def phase_model(cache: Cache, args) -> str:
    cached = cache.get("model_path")
    if cached and Path(cached).exists() and gguf_file_ok(Path(cached)):
        record = model_record(Path(cached))
        log(f"model from setup.json: {Path(cached).name} ({record['size_mib']} MiB, "
            f"{record['meta'].get('arch')})")
        _store_model(cache, record)
        return "ok"
    if cached:
        log(f"setup.json names a model, but the file is missing or not GGUF: {cached}",
            "WARN")

    candidates = local_models()
    if candidates:
        print("\n    Found locally (the choice is still yours):")
        for i, cand in enumerate(candidates, 1):
            meta = cand["meta"]
            print(f"    [{i}] {cand['label']}  |  {cand['source']}  |  "
                  f"{cand['size_mib']} MiB  |  {meta.get('arch') or '?'}  |  "
                  f"{_fit_verdict(cand['size_mib'], meta)}")
            print(f"         {cand['path']}")

    if args.check:
        log("no model in setup.json (a normal run would ask)", "WARN")
        return "todo"

    # No default: the script does not choose a model for you. --model is
    # already the human's decision, passed as a flag.
    raw = _MODEL_REQUEST or ask(
        "Model: a number from the list, a path to .gguf, or a name to search on HF "
        "(Enter picks nothing)")

    if not raw.strip():
        log("no model selected - provide a number, a path or a name, otherwise "
            "there is nothing to run", "ERROR")
        return "fail"

    path: Path | None = None
    if raw.isdigit() and candidates and 1 <= int(raw) <= len(candidates):
        path = Path(candidates[int(raw) - 1]["path"])
    else:
        path = normalize_path(raw)
        if path and path.is_dir():
            found = sorted(path.rglob("*.gguf"))
            path = found[0] if found else None
        if path and not (path.is_file() and gguf_file_ok(path)):
            path = None

    if path is not None:
        record = model_record(path)
        log(f"model: {path.name} ({record['size_mib']} MiB)")
        _store_model(cache, record)
        return "fixed"

    return _model_from_hf(cache, args, raw)


def _model_from_hf(cache: Cache, args, request: str) -> str:
    if not request.strip():
        log("nothing to search on HF: no model name given", "ERROR")
        return "fail"
    repo = request if "/" in request else hf_search(request)
    if not repo:
        log("model not found locally or on HF", "ERROR")
        return "fail"
    quants = hf_quants(repo)
    if not quants:
        log(f"{repo} has no single-file .gguf (sharded models are not supported)",
            "ERROR")
        return "fail"
    print(f"\n    {repo}:")
    shown = quants[:12]
    peeked = 0
    for i, quant in enumerate(shown, 1):
        meta: dict = {}
        # Read the header of the three lightest candidates only: 128 KiB each.
        if peeked < 3:
            meta = hf_peek_meta(repo, quant["file"]) or {}
            quant["meta"] = meta
            peeked += 1
        verdict = _fit_verdict(quant["size_mib"], meta) if meta else "?"
        arch = (f"{meta.get('arch')}, ctx {meta.get('ctx_train')}"
                if meta.get("arch") else "header not read")
        print(f"    [{i}] {quant['file']}  |  {quant['size_mib']} MiB  |  "
              f"{arch}  |  {verdict}")
    pick = ask("Quant: a number from the list (Enter picks nothing)")
    index = int(pick) - 1 if pick.isdigit() and 1 <= int(pick) <= len(shown) else 0
    quant = shown[index]
    if not quant.get("meta"):
        meta = hf_peek_meta(repo, quant["file"]) or {}
        quant["meta"] = meta
        print(f"    {quant['file']}: {quant['size_mib']} MiB, "
              f"{_fit_verdict(quant['size_mib'], meta)}")
    answer = ask_choice(f"Download {quant['file']} ({quant['size_mib']} MiB)? (y/n)",
                        "n", ("y", "n"))
    if answer != "y":
        return "fail"
    target = download_hf(repo, quant, cache)
    if target is None:
        return "fail"
    record = model_record(target)
    record["sha256"] = quant.get("sha256", "")
    _store_model(cache, record)
    cache.set("model_repo", repo)
    return "fixed"


def _fit_verdict(size_mib: int, meta: dict) -> str:
    """A hint for the human, not a decision: what would happen with this choice."""
    free = gpu_free_mib()
    if not free:
        return "VRAM unknown"
    total = gpu_total_mib()
    if not fits_weights(meta, size_mib, free):
        plan = plan_context(meta, size_mib, total or free)
        if plan["estimable"] and plan["ctx_max"] >= MIN_CTX:
            return (f"does not fit now, {plan['ctx_max'] // 1024}k on a free card")
        return "does not fit"
    plan = plan_context(meta, size_mib, free)
    if not plan["estimable"]:
        return "fits, KV not estimated"
    busy = total - free if total else 0
    if plan["ctx_max"] < MIN_CTX and busy > 512:
        return f"fits, but VRAM is busy ({busy} MiB) - close something"
    if plan["ctx_max"] < MIN_CTX:
        return "does not fit"
    if plan["ctx_max"] < DEFAULT_CTX:
        return f"ctx~{plan['ctx_max'] // 1024}k ({busy} MiB busy)"
    return "fits in 128k"


def _store_model(cache: Cache, record: dict) -> None:
    meta = record["meta"]
    cache.set("model_path", str(record["path"]))
    cache.set("model_size_mib", record["size_mib"])
    cache.set("model_arch", meta.get("arch"))
    cache.set("model_ctx_train", meta.get("ctx_train"))
    cache.set("model_has_template", meta.get("has_chat_template"))
    if record.get("sha256"):
        cache.set("model_sha256", record["sha256"])
    cache.set("model_fingerprint", model_fingerprint(record))
    if not meta.get("has_chat_template"):
        warn("the GGUF has no chat_template - tool calls will not work; an "
             "instruct variant is required")


# --------------------------------------------------------------------------- #
# Phase: port
# --------------------------------------------------------------------------- #

def _recover_keyed_server(cache: Cache, port: int) -> str:
    """If a token-protected llama-server listens on *port*, recover its token.

    Without setup.json a keyed server answers 401, which would otherwise look
    like "port busy by something foreign" and lead to a second server fighting
    for VRAM. We started that process, so its token is in its command line.
    """
    status, _, _ = _http_json(port, "/v1/models", timeout=2, auth=False)
    if status not in (401, 403):
        return ""
    return recover_api_key(cache, port)


def _ensure_server_key(cache: Cache, port: int) -> str:
    """Set _API_KEY to a token the live server accepts, if it has one.

    /health is public, so "the server is up" does not mean our token is right.
    A stored token that the server rejects (or no token at all while the server
    is keyed) is recovered from the server's own command line first.
    """
    global _API_KEY
    key = str(cache.get("api_key") or "")
    if key:
        auth, _ = server_auth_state(port)
        if auth in ("keyed", "open"):
            _API_KEY = key
            return key
    recovered = _recover_keyed_server(cache, port)
    if recovered:
        _API_KEY = recovered
        return recovered
    return key


def phase_port(cache: Cache, args) -> str:
    global _API_KEY
    status = "ok"
    cached = cache.get("port")

    if args.port:
        ok, why = port_state(int(args.port))
        if not ok:
            log(f"--port {args.port}: {why}", "ERROR")
            return "fail"
        cache.set("port", int(args.port))
        log(f"port: {args.port} (from --port)")
        return "ok"

    if cached:
        ok, why = port_state(int(cached))
        health = server_health(int(cached), timeout=2)
        if ok or health[0] in ("ok", "loading"):
            cache.set("port", int(cached))
            if health[0] == "ok":
                key = _ensure_server_key(cache, int(cached))
                if key and not cache.get("api_key"):
                    cache.set("api_key", key)
            log(f"port: {cached} ({why})")
            return "ok"
        key = _recover_keyed_server(cache, int(cached))
        if key:
            _API_KEY = key
            cache.set("port", int(cached))
            log(f"port: {cached} (a keyed llama-server is running - token "
                "recovered from its command line)")
            return "fixed"
        log(f"cached port {cached} is no longer usable: {why}", "WARN")
        status = "fixed"

    # First run (or setup.json deleted): a server from the previous session may
    # still be alive. Reuse its port, otherwise a second server fights for VRAM.
    model_path = cache.get("model_path") or ""
    if not cached and model_path:
        for candidate in PORT_CANDIDATES:
            if server_health(candidate, timeout=1)[0] != "ok":
                continue
            key = _ensure_server_key(cache, candidate)
            if server_model_matches(candidate, model_path):
                cache.set("port", candidate)
                if key and not cache.get("api_key"):
                    cache.set("api_key", key)
                log(f"port: {candidate} (a server with this model is already "
                    "running - reusing it)")
                return "fixed"
    # Same when setup.json was lost: the live server is keyed, so a tokenless
    # health probe sees "foreign". Recover the token instead of starting a
    # duplicate that cannot fit into VRAM.
    foreign_ports: list[int] = []
    for candidate in PORT_CANDIDATES:
        if server_health(candidate, timeout=1)[0] != "foreign":
            continue
        key = _recover_keyed_server(cache, candidate)
        if not key:
            foreign_ports.append(candidate)
            continue
        if model_path and not server_model_matches(candidate, model_path):
            log(f"port {candidate} runs a DIFFERENT model with the recovered "
                "token - stop it before starting another server", "ERROR")
            return "fail"
        _API_KEY = key
        cache.set("port", candidate)
        log(f"port: {candidate} (a keyed llama-server is running - token "
            "recovered from its command line)")
        return "fixed"
    if foreign_ports:
        log(f"a server that requires an api key is already listening on "
            f"{foreign_ports} but its token cannot be recovered; stop it "
            "(taskkill /PID ... /F) or restore setup.json - a second server "
            "must not be started", "ERROR")
        return "fail"

    candidates = list(PORT_CANDIDATES)
    picked = next((p for p in candidates if port_state(p)[0]), None)
    if picked is None:
        log("no free ports among the candidates - pass --port", "ERROR")
        return "fail"
    if args.check:
        cache.set("port", picked)
        print(f"    (--check: would take port {picked})")
        return "ok"

    chosen = _ask_int(f"Port ({port_state(picked)[1]})", picked)
    ok, why = port_state(chosen)
    if not ok:
        log(f"{why}; using {picked}", "WARN")
        chosen = picked
    cache.set("port", chosen)
    log(f"port: {chosen}")
    return status


# --------------------------------------------------------------------------- #
# Phase: context
# --------------------------------------------------------------------------- #

def phase_context(cache: Cache, args) -> str:
    model_path = cache.get("model_path")
    if not model_path or not Path(model_path).exists():
        log("no model set - context phase skipped", "ERROR")
        return "fail"

    # A server from a previous run already occupies VRAM, so planning against
    # "free now" is wrong and reports a false "does not fit". The context is
    # already fixed in /props; reuse it.
    port = int(cache.get("port") or 0)
    if (port and server_health(port)[0] == "ok"
            and server_model_matches(port, model_path)):
        props = http_get_json(port, "/props") or {}
        actual = _settings_n_ctx(props)
        if actual:
            cache.set("ctx", int(actual))
            if args.ctx and int(args.ctx) != int(actual):
                warn(f"the server already runs with context {actual}; {args.ctx} "
                     "applies only after a server restart")
            log(f"context: {actual} (server already running - reusing)")
            return "ok"

    meta = gguf_meta(Path(model_path)) or {}
    weights_mib = Path(model_path).stat().st_size // MIB
    free_mib = gpu_free_mib() or int(cache.get("vram_free_mib") or 0)
    if not free_mib:
        log("free VRAM is unknown - cannot compute the context", "ERROR")
        return "fail"
    cache.set("vram_free_mib", free_mib)

    plan = plan_context(meta, weights_mib, free_mib, BUFFER_MIB)
    if plan["estimable"]:
        kv_note = (f"KV {plan['per_token_kib']:.1f} KiB/token"
                   + ("" if plan["exact"] else " (estimate)"))
    else:
        kv_note = "KV not estimable (hybrid attention)"
    log(f"weights {weights_mib} MiB, free {free_mib} MiB, "
        f"buffers {BUFFER_MIB} MiB, {kv_note}")
    ctx_train = int(meta.get("ctx_train") or DEFAULT_CTX)

    if args.ctx:
        chosen = int(args.ctx)
        cache.set("ctx", chosen)
        log(f"context: {chosen} (from --ctx)")
        return "ok"

    if not fits_weights(meta, weights_mib, free_mib):
        short = int(weights_mib + BUFFER_MIB + plan["overhead_mib"] - free_mib)
        log(f"the model does not fit: {plan['reason'] or 'weights and buffers '
            'exceed free VRAM'}", "ERROR")
        log(f"~{short} MiB of VRAM short: close browser/launchers/games or pick "
            "a smaller quant", "ERROR")
        candidate = _smaller_model_hint(weights_mib)
        if candidate:
            log(f"alternative: {candidate}", "ERROR")
        return "fail"

    ctx_max = plan["ctx_max"]
    if not plan["estimable"]:
        default = min(ctx_train, 32768)
        warn(f"KV for {meta.get('arch') or '?'} is not estimable (hybrid "
             f"attention): whether it fits is only proven by a real start; "
             f"suggesting {default}")
    elif ctx_max >= ctx_train:
        default = ctx_train
        log(f"context: {ctx_train} fits entirely")
    else:
        default = max(ctx_max, MIN_CTX)
        if plan["exact"]:
            need_mib = (weights_mib + BUFFER_MIB
                        + plan["per_token_kib"] * ctx_train / 1024
                        + plan["overhead_mib"])
            warn(f"{ctx_train // 1024}k does not fit: ~{need_mib:.0f} MiB needed, "
                 f"{free_mib} MiB free. Maximum {ctx_max // 1024}k")
        else:
            warn(f"the KV estimate for {(meta.get('arch') or '?')} is rough "
                 f"({plan['per_token_kib']:.0f} KiB/token); the real maximum may "
                 f"be above {ctx_max}. Start with {ctx_max} and raise it if the "
                 "server starts")

    if args.check:
        cache.set("ctx", default)
        print(f"    (--check: would take context {default})")
        return "ok"

    chosen = _ask_int("Context", default)
    if plan["estimable"] and chosen > ctx_max:
        if plan["exact"]:
            warn(f"{chosen} does not fit in VRAM - reducing to {ctx_max}")
            chosen = ctx_max
        else:
            warn(f"{chosen} is above the estimated maximum {ctx_max} - keeping it, "
                 "but lower the context on OOM")
    if chosen < MIN_CTX:
        log(f"context {chosen} is below the minimum {MIN_CTX}", "ERROR")
        return "fail"
    cache.set("ctx", chosen)
    log(f"context: {chosen}")
    return "ok"


def _smaller_model_hint(weights_mib: int) -> str:
    free = gpu_free_mib()
    for cand in local_models():
        if cand["size_mib"] >= weights_mib:
            continue
        if not fits_weights(cand["meta"], cand["size_mib"], free):
            continue
        if plan_context(cand["meta"], cand["size_mib"], free)["ctx_max"] >= MIN_CTX:
            return f"{cand['label']} ({cand['size_mib']} MiB) - {cand['path']}"
    return ""


# --------------------------------------------------------------------------- #
# Phase: server
# --------------------------------------------------------------------------- #

def _http_json(port: int, path: str, *, method: str = "GET",
               payload: dict | None = None,
               timeout: float = 2.0,
               auth: bool = True) -> tuple[int, dict | None, str]:
    """(status, parsed JSON, error); status 0 means the request itself failed.

    The single place that talks to llama-server: health, props and both probes
    go through it. Every call carries the server token unless auth=False; that
    is used only to prove an unauthenticated caller gets rejected (isolation).
    """
    body = json.dumps(payload) if payload is not None else None
    headers: dict[str, str] = {}
    if body:
        headers["Content-Type"] = "application/json"
    if auth and _API_KEY:
        headers["Authorization"] = f"Bearer {_API_KEY}"
    try:
        conn = http.client.HTTPConnection(LLAMA_HOST, port, timeout=timeout)
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
        conn.close()
    except (OSError, http.client.HTTPException) as exc:
        return 0, None, f"{type(exc).__name__}: {str(exc)[:120]}"
    if not raw:
        return status, {}, ""
    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return status, None, ""
    return status, parsed if isinstance(parsed, dict) else None, ""


def http_get_json(port: int, path: str, timeout: float = 2.0) -> dict | None:
    status, payload, _ = _http_json(port, path, timeout=timeout)
    if status == 0:
        return None
    if status != 200:
        return {"_status": status}
    return payload


def _settings_n_ctx(props: dict) -> int | None:
    """n_ctx from /props default_generation_settings (None = not reported)."""
    settings = props.get("default_generation_settings", {}) or {}
    return settings.get("n_ctx")


def server_health(port: int, timeout: float = 2.0) -> tuple[str, dict | None]:
    """ok | loading | refused | foreign."""
    status, payload, _ = _http_json(port, "/health", timeout=timeout)
    if status == 0:
        return "refused", None
    if status == 200:
        return "ok", payload or {}
    if status == 503:
        return "loading", None
    return "foreign", None


def _norm_path(text: str) -> str:
    return str(Path(text)).replace("\\", "/").lower() if text else ""


def server_model_matches(port: int, model_path: str) -> bool:
    props = http_get_json(port, "/props") or {}
    current = props.get("model_path") or props.get("model") or ""
    if current:
        return _norm_path(current) == _norm_path(model_path)
    models = http_get_json(port, "/v1/models") or {}
    stem = Path(model_path).stem.lower()
    for entry in models.get("data", []):
        if stem in str(entry.get("id", "")).lower():
            return True
    return False


def server_auth_state(port: int) -> tuple[str, str]:
    """Does this server enforce the api key? keyed | open | wrong-key | unknown.

    A request without the token must fail: on Docker Desktop the container
    reaches the host loopback through host.docker.internal, so a keyless server
    lets an agent call the LLM directly and bypass its turn budget.
    """
    status, _, error = _http_json(port, "/v1/models", timeout=3, auth=False)
    if status == 0:
        return "unknown", error
    if status == 200:
        return "open", "HTTP 200 without a token"
    if status not in (401, 403):
        return "unknown", f"HTTP {status}"
    status, _, error = _http_json(port, "/v1/models", timeout=3, auth=True)
    if status == 200:
        return "keyed", ""
    return "wrong-key", f"HTTP {status} with the stored key"


def build_server_cmd(cache: Cache, ctx: int, port: int) -> list[str]:
    exe = cache.get("llama_exe")
    sub = cache.get("llama_subcmd")
    flags = set(cache.get("llama_flags") or [])
    cmd = [exe] + ([sub] if sub else [])
    cmd += ["-m", cache.get("model_path"), "--host", LLAMA_HOST, "--port", str(port),
            "--jinja"]
    if {"-c", "--ctx-size"} & flags:
        cmd += ["-c", str(ctx)]
    if {"-fa", "--flash-attn"} & flags:
        cmd += ["-fa", "on"]
    if {"-np", "--parallel"} & flags:
        cmd += ["-np", "1"]
    if "-ngl" in flags:
        cmd += ["-ngl", "999"]
    if "--no-mmproj" in flags:
        cmd += ["--no-mmproj"]
    if "--cache-ram" in flags and (cache.get("ram_total_mib") or 32768) <= 16384:
        cmd += ["--cache-ram", "2048"]
    if cache.get("api_key") and "--api-key" in flags:
        cmd += ["--api-key", str(cache.get("api_key"))]
    if "--reasoning-budget" in flags:
        cmd += ["--reasoning-budget", "0"]
    elif "--reasoning" in flags:
        cmd += ["--reasoning", "off"]
    if cache.get("device") is not None:
        cmd += ["--device", str(cache.get("device"))]
    return cmd


def mask_server_cmd(text: str, key: str) -> str:
    """Strip the api key from a stored/printed command line."""
    return text.replace(key, "***") if key and text and key in text else text


def mask_cmd(cmd: list[str]) -> str:
    """Command line with the api key hidden: logs and setup.json must not leak it."""
    masked: list[str] = []
    hide = False
    for part in cmd:
        if hide:
            masked.append("***")
            hide = False
        else:
            masked.append(part)
            hide = part == "--api-key"
    return " ".join(masked)


def launch_server(cache: Cache, cmd: list[str], port: int) -> bool:
    LOGS_DIR.mkdir(exist_ok=True)
    flags_detached = 0
    if sys.platform == "win32":
        flags_detached = 0x00000008 | 0x00000200    # DETACHED | NEW_PROCESS_GROUP
    shown = mask_cmd(cmd)
    log(f"starting: {shown}")
    exe_dir = Path(cmd[0]).resolve().parent
    try:
        with LLAMA_LOG.open("a", encoding="utf-8") as out:
            out.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {shown}\n")
            out.flush()
            proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL,
                                    cwd=str(exe_dir) if exe_dir.is_dir() else None,
                                    creationflags=flags_detached)
    except OSError as exc:
        log(f"start failed: {exc}", "ERROR")
        return False
    cache.set("server_pid", proc.pid)
    cache.set("server_started_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
    cache.set("server_cmd", shown)

    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        state = server_health(port)[0]
        if state == "ok":
            log(f"server is ready (pid {proc.pid})")
            return True
        if proc.poll() is not None:
            log(f"process exited with code {proc.returncode}", "ERROR")
            _explain_server_crash()
            return False
        time.sleep(5)
        sys.stdout.write(f"\r    waiting for /health... "
                         f"{int(time.monotonic() - (deadline - 180))}s")
        sys.stdout.flush()
    sys.stdout.write("\n")
    log("the server did not answer within 180s", "ERROR")
    _explain_server_crash()
    return False


def _explain_server_crash() -> None:
    tail = ""
    try:
        with LLAMA_LOG.open("r", encoding="utf-8", errors="replace") as fh:
            tail = "".join(fh.readlines()[-25:])
    except OSError:
        pass
    if tail:
        print("\n".join(tail.splitlines()[-18:]))
    lowered = tail.lower()
    if "out of memory" in lowered or "cudamalloc" in lowered:
        log("looks like VRAM shortage: lower the context (--ctx) or pick a "
            "smaller quant", "ERROR")
    elif "cannot find" in lowered or "dll" in lowered or "0xc0000135" in lowered:
        log("looks like missing DLLs: CUDA runtime or the VC++ redistributable",
            "ERROR")
    elif "unknown argument" in lowered or "invalid argument" in lowered:
        log("this build does not understand a flag - check llama-server --help",
            "ERROR")


def _chat_message(body: dict | None) -> dict:
    """The first choice's message from a chat-completions response."""
    choice = ((body or {}).get("choices") or [{}])[0]
    return choice.get("message") or {}


def _probe_chat_once(port: int) -> tuple[bool, str, dict]:
    payload = {
        "messages": [{"role": "user", "content": "Reply with the single word: ok"}],
        "max_tokens": 16, "stream": False, "cache_prompt": True,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    status, body, error = _http_json(port, "/v1/chat/completions", method="POST",
                                     payload=payload, timeout=90)
    stats = {"reasoning": 0, "text": ""}
    if status == 0:
        return False, error, stats
    if status != 200:
        return False, f"HTTP {status}", stats
    message = _chat_message(body)
    stats["text"] = (message.get("content") or "").strip()
    stats["reasoning"] = len(message.get("reasoning_content") or "")
    return bool(stats["text"]), stats["text"][:80] or "(empty)", stats


def probe_chat(port: int, attempts: int = 3) -> tuple[bool, str, dict]:
    """The model is stochastic: retry a silent answer before failing the phase."""
    detail, stats = "", {"reasoning": 0, "text": ""}
    for _ in range(max(1, attempts)):
        ok, detail, stats = _probe_chat_once(port)
        if ok:
            return True, detail, stats
    return False, detail, stats


def _probe_tools_once(port: int) -> tuple[bool, str]:
    payload = {
        "messages": [{"role": "user", "content": "Call the ping tool with value=pong."}],
        "tools": [{"type": "function", "function": {
            "name": "ping",
            "description": "Test tool. Call it with {'value': 'pong'}.",
            "parameters": {"type": "object",
                           "properties": {"value": {"type": "string"}},
                           "required": ["value"]}}}],
        "tool_choice": "auto", "max_tokens": 64, "stream": False,
    }
    status, body, error = _http_json(port, "/v1/chat/completions", method="POST",
                                     payload=payload, timeout=90)
    if status == 0:
        return False, error
    if status != 200:
        return False, f"HTTP {status}"
    message = _chat_message(body)
    calls = message.get("tool_calls") or []
    if calls:
        return True, str(calls[0].get("function", {}).get("name"))
    return False, (message.get("content") or "")[:80]


def probe_tools(port: int, attempts: int = 3) -> tuple[bool, str]:
    """Tool calling is stochastic: one silent answer is not a broken build."""
    detail = ""
    for _ in range(max(1, attempts)):
        ok, detail = _probe_tools_once(port)
        if ok:
            return True, detail
    return False, detail


def _stop_our_server(cache: Cache, port: int) -> bool:
    """Kill the llama-server we started earlier and wait for the port to free."""
    pid = cache.get("server_pid")
    if not (pid and is_our_llama(int(pid), port)):
        log("the process on this port is foreign - not killing it. Stop it "
            "manually or change the port", "ERROR")
        return False
    listening = pid_on_port(port)
    if listening is not None and listening != int(pid):
        log(f"port {port} is actually held by pid {listening}, not by the cached "
            f"pid {pid} - not killing anything", "ERROR")
        return False
    kill_pid(int(pid))
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if port_state(port)[0]:
            return True
        time.sleep(0.5)
    log("the port is still busy after the server was stopped", "ERROR")
    return False


def phase_server(cache: Cache, args) -> str:
    global _API_KEY
    port = int(cache.get("port") or 8090)
    model_path = cache.get("model_path") or ""
    ctx = int(cache.get("ctx") or DEFAULT_CTX)

    # /health is public, so a live server may be keyed even when setup.json is
    # not. Never generate a second token next to a running server: recover it.
    key = str(cache.get("api_key") or "")
    if not key:
        key = _recover_keyed_server(cache, port)
        if key:
            cache.set("api_key", key)
            log("api key: recovered from the running server")
    if not key:
        key = secrets.token_hex(16)
        cache.set("api_key", key)
        log("api key: generated and stored in setup.json")
    _API_KEY = key
    if "--api-key" not in set(cache.get("llama_flags") or []):
        log("this llama.cpp build has no --api-key - isolation cannot be "
            "enforced", "WARN")

    state, _ = server_health(port)
    if state == "ok":
        if not (model_path and server_model_matches(port, model_path)):
            log(f"port {port} serves a DIFFERENT model", "WARN")
            if args.no_start or args.check:
                return "fail"
            if ask_choice("Restart it? (y=restart / n=another port)", "y",
                          ("y", "n")) != "y":
                return "fail"
            if not _stop_our_server(cache, port):
                return "fail"
        else:
            auth, why = server_auth_state(port)
            if auth == "keyed":
                log(f"a server with the right model and api key is already "
                    f"running on port {port} - reusing it")
                cache.set("server_cmd",
                          mask_server_cmd(cache.get("server_cmd") or "", key))
                cache.set("api_auth", auth)
                return "ok"
            if auth == "wrong-key":
                log(f"port {port} runs a llama-server with a DIFFERENT api key "
                    f"({why}) - restarting it with the stored key", "WARN")
            else:
                log(f"port {port} serves the right model but is not protected "
                    f"({auth}: {why}) - restarting it with authentication", "WARN")
            if args.no_start or args.check:
                return "fail"
            if not _stop_our_server(cache, port):
                return "fail"
        state = "refused"
    elif state == "loading":
        log("the server is starting, waiting up to 120s")
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and server_health(port)[0] == "loading":
            time.sleep(5)
        state = server_health(port)[0]

    if args.no_start:
        log(f"server state: {state} (--no-start)", "WARN")
        return "fail" if state != "ok" else "ok"

    if state in ("foreign", "refused") and args.check:
        log(f"the server is not ready (state: {state})", "WARN")
        return "fail"

    cmd = build_server_cmd(cache, ctx, port)
    if not Path(cmd[0]).exists():
        log("llama-server is missing at the cached path", "ERROR")
        return "fail"
    if not launch_server(cache, cmd, port):
        return "fail"

    ok, detail, chat_stats = probe_chat(port)
    if not ok:
        log(f"P1 chat failed: {detail}", "ERROR")
        return "fail"
    log(f"P1 chat: ok ({detail!r})")

    tools_ok, tool_detail = probe_tools(port)
    if not tools_ok:
        warn(f"P2 tools: the model did not call a tool ({tool_detail}) - agents "
             "will be text-only")
        answer = ask_choice("Continue with a text-only model? (y/n)", "y", ("y", "n"))
        if answer != "y":
            return "fail"
    else:
        log(f"P2 tools: ok ({tool_detail})")

    auth, why = server_auth_state(port)
    cache.set("api_auth", auth)
    if auth == "keyed":
        log("authentication: unauthenticated calls are rejected (HTTP 401)")
    elif auth == "open":
        warn(f"ISOLATION: the server answers without a token ({why}); the container "
             "can call the LLM directly and bypass the turn budget")
    else:
        warn(f"could not verify the server authentication ({auth}: {why})")

    if chat_stats["reasoning"]:
        warn("P3: the model emits reasoning_content. It is logged as a separate "
             "event and kept in the turn context, otherwise prefill starts from "
             "scratch")
    props = http_get_json(port, "/props") or {}
    actual_ctx = _settings_n_ctx(props) or props.get("n_ctx")
    if actual_ctx:
        log(f"the server reports context {actual_ctx} (requested {ctx})")
    return "fixed"


# --------------------------------------------------------------------------- #
# Phase: smoke
# --------------------------------------------------------------------------- #

def compose_env(target: Path) -> dict:
    env = os.environ.copy()
    env["CONTAINER_NAME"] = f"sbx-{target.name}"
    env["CONTAINER_IMAGE"] = IMAGE
    return env


def world_env(target: Path, cache: Cache) -> dict:
    """Environment for a world: container name/image plus the verified docker path."""
    env = compose_env(target)
    env["LLM_SANDBOX_DOCKER"] = docker_exe(cache)
    return env


CONTAINER_LLM_PROBE = (
    "exec 3<>/dev/tcp/host.docker.internal/{port} || exit 3\n"
    "printf 'GET /v1/models HTTP/1.0\\r\\nHost: host.docker.internal\\r\\n\\r\\n' >&3\n"
    "IFS= read -r -t 5 line <&3 || exit 4\n"
    'echo "$line"\n'
)


def probe_container_llm(docker: str, container: str, port: int) -> tuple[str, str]:
    """Can the sandbox container use the LLM API? reachable | blocked | unknown.

    A bare TCP connect is not enough: Docker Desktop maps host.docker.internal
    onto the host loopback. A 2xx answer without the token means an agent can
    bypass its budget; 401/403 (or a closed port) means isolation holds.

    Fail closed: only an observed 2xx, an observed 401/403, or a refused TCP
    connection may decide the verdict. Every other outcome - docker exec failed,
    bash missing, the container is gone, or the request connected but produced
    no HTTP status line - is "unknown" and is reported as a warning. Trusting
    rc != 0 as "blocked" would repeat the exact bug this probe exists to catch.
    """
    rc, out = run([docker, "exec", container, "bash", "-c",
                   CONTAINER_LLM_PROBE.format(port=int(port))], timeout=30)
    if rc == 3:                            # the script's own "connect failed"
        return "blocked", (out[:120] or "the container cannot reach the port")
    if rc != 0:                            # docker exec itself failed / no bash
        return "unknown", (out[:160] or f"rc={rc}")
    line = out.strip().splitlines()[-1] if out.strip() else ""
    padded = f" {line} "
    if " 200 " in padded or " 201 " in padded:
        return "reachable", line
    if " 401 " in padded or " 403 " in padded:
        return "blocked", line
    return "unknown", (line or out[:120])


def phase_smoke(cache: Cache, args) -> str:
    docker = docker_exe(cache)
    if not cache.get("docker"):
        log("docker is not configured - smoke skipped", "ERROR")
        return "fail"
    rc, out = run([docker, "compose", "-f", str(REPO_ROOT / "docker-compose.yml"),
                   "config", "-q"], timeout=30,
                  env={**os.environ, "CONTAINER_NAME": "sbx-smoke",
                       "CONTAINER_IMAGE": IMAGE})
    if rc != 0:
        log(f"docker compose config: {out[:200]}", "ERROR")
        return "fail"
    log("L0: compose is valid")

    if args.no_smoke:
        log("smoke skipped (--no-smoke)", "WARN")
        return "ok"
    if not args.deep:
        log("L2 not started: it needs --deep (a full cycle with the real LLM)")
        return "ok"
    if _check_stop(args, "--check: L2 not started"):
        return "fail"

    target = REPO_ROOT / worldlib.WORLDS_DIR / "setup_smoke"
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    try:
        worldlib.copy_manifest(REPO_ROOT, target)
    except (worldlib.ManifestError, OSError) as exc:
        log(f"L2: cannot prepare the smoke world: {exc}", "ERROR")
        return "fail"
    cfg = json.loads((target / "cfg.json").read_text(encoding="utf-8"))
    cfg.update({"rounds": 1})
    cfg["agents"] = [{"name": "Smoke"}]
    cfg["budget"]["total_pool_s"] = 20.0
    (target / "cfg.json").write_text(json.dumps(cfg, indent=2, ensure_ascii=False),
                                     encoding="utf-8")
    runner_python = world_python(cache)
    if cache.get("venv_unusable"):
        log("L2: the venv cannot run worlds - running on system python")
    elif Path(runner_python).resolve() == venv_python_path().resolve():
        # Docker may have been down when phase_python ran (it runs first), so
        # the decisive probe happens here, with the daemon already up.
        problem = _venv_docker_problem(Path(runner_python), cache)
        if problem:
            warn(f"{problem}; the L2 smoke runs on system python")
            cache.set("venv_unusable", problem[:200])
            runner_python = sys.executable
    log(f"L2: docker={docker} (PATH gives {shutil.which('docker') or '-'})")
    env = world_env(target, cache)
    log(f"L2: one round in {target}")
    # run.py creates fs/state itself, but already in a child process. If the
    # directory was just copied and is still being scanned (or carries odd
    # permissions), mkdir there fails with WinError 5. Prepare them here: setup
    # owns the smoke world and run.py accepts ready directories.
    for sub in ("fs", "state"):
        try:
            (target / sub).mkdir(exist_ok=True)
        except OSError as exc:
            log(f"L2: cannot create {target / sub}: {exc}", "ERROR")
            return "fail"
    rc, out = run([runner_python, str(REPO_ROOT / "run.py"), str(target)],
                  timeout=300, cwd=REPO_ROOT, env=env)
    log_lines = []
    log_file = target / "state" / "log.jsonl"
    if log_file.is_file():
        log_lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    events = {json.loads(line).get("event") for line in log_lines if line.strip()}
    container = f"sbx-{target.name}"
    reach, reach_detail = probe_container_llm(docker, container,
                                              int(cache.get("port") or 0))
    run([docker, "compose", "-f", str(target / "docker-compose.yml"), "down",
         "--remove-orphans"], timeout=120, env=world_env(target, cache))
    if rc != 0:
        log(f"L2: run.py returned {rc}\n{out[-1200:]}", "ERROR")
        return "fail"
    if not {"gen", "tool"} <= events:
        log(f"L2: the log has no gen/tool, events: {sorted(events)}", "ERROR")
        return "fail"
    if reach == "reachable":
        warn(f"ISOLATION: the container got a 2xx from the LLM on port "
             f"{cache.get('port')} ({reach_detail}) - an agent can bypass the budget")
    elif reach == "blocked":
        log(f"L2: isolation holds ({reach_detail or 'the container cannot use the LLM'})")
    else:
        warn(f"isolation not verified: {reach_detail}")
    log("L2: gen and tool present")
    cache.set("smoke_level", "L2")
    cache.set("smoke_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
    cache.set("smoke_fingerprint", "|".join(str(cache.get(k)) for k in (
        "model_path", "model_size_mib", "port", "llama_exe_stamp")))
    return "fixed"


# --------------------------------------------------------------------------- #
# Phase: report
# --------------------------------------------------------------------------- #

def phase_report(cache: Cache, args) -> str:
    rows = [(name, _PHASE_STATUS.get(name, "?")) for name in PHASE_ORDER
            if name != "report"]
    width = max(len(name) for name, _ in rows) + 2
    print("\n  component".ljust(width + 12) + "status".ljust(10) + "value")
    values = {
        "python": (world_python(cache)
                   + (" (venv unusable)" if cache.get("venv_unusable") else "")),
        "docker": f"{cache.get('compose_version') or '?'}, {cache.get('image') or '?'}",
        "llama": cache.get("llama_version") or cache.get("llama_exe") or "",
        "model": (f"{Path(cache.get('model_path')).name} "
                  f"({cache.get('model_size_mib')} MiB, {cache.get('model_arch')})"
                  if cache.get("model_path") else ""),
        "port": str(cache.get("port") or ""),
        "context": str(cache.get("ctx") or ""),
        "server": (f"pid {cache.get('server_pid')}" if cache.get("server_pid") else ""),
        "smoke": cache.get("smoke_level") or "L0",
    }
    for name, status in rows:
        print(f"  {name.ljust(width)}{status.ljust(10)}{values.get(name, '')}")
    print("\n  ok - works   fixed - repaired   todo - will ask on a normal run"
          "\n  fail - broken   skip - not checked: a dependency is not ready")

    free, total = gpu_usage_mib()       # one nvidia-smi call, measured now
    port = int(cache.get("port") or 0)
    server_up = (bool(cache.get("server_pid")) and bool(port)
                 and server_health(port)[0] == "ok")
    if total:
        busy = total - free
        print(f"\n  VRAM: {free} MiB free of {total} ({busy} MiB in use)")
        if server_up:
            print(f"  part of it is held by our llama-server (pid "
                  f"{cache.get('server_pid')}); it frees on stop")
        elif busy > 512:
            print(f"  VRAM is busy ({busy} MiB - browser, launchers, games): "
                  "free it and the context grows")
    if server_up:
        print(f"\n  server: http://127.0.0.1:{port} (pid {cache.get('server_pid')})")
        print(f"  stop: taskkill /PID {cache.get('server_pid')} /T /F")
    print("\n  next:")
    print("    python deploy.py <name>     # snapshot the environment into "
          "worlds/<name>")
    print("    cd worlds/<name> && python run.py   # one run in that world")
    if _WARNINGS:
        print(f"\n  warnings: {len(_WARNINGS)} (details in logs/setup.log)")
    return "ok"


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

PHASE_ORDER = ["python", "docker", "llama", "model", "port", "context", "server",
               "smoke", "report"]
# A phase does not run when its dependency is not ready: otherwise one broken
# component produces a cascade of "failures" and hides the real cause.
BLOCKED_BY = {
    "context": ("model",),
    "server": ("llama", "model", "port", "context"),
    "smoke": ("docker",),
}
PHASES = {
    "python": phase_python,
    "docker": phase_docker,
    "llama": phase_llama,
    "model": phase_model,
    "port": phase_port,
    "context": phase_context,
    "server": phase_server,
    "smoke": phase_smoke,
    "report": phase_report,
}


def parse_args():
    parser = argparse.ArgumentParser(description="bring the llm_sandbox environment up")
    parser.add_argument("--check", action="store_true", help="diagnostics only")
    parser.add_argument("--reset", action="store_true", help="ignore setup.json")
    parser.add_argument("--model", help="path to .gguf or a model name")
    parser.add_argument("--port", type=int, help="llama-server port")
    parser.add_argument("--ctx", type=int, help="context size")
    parser.add_argument("--device", type=int, help="CUDA device index")
    parser.add_argument("--llama", help="path to llama-server.exe or a folder")
    parser.add_argument("--llama-tag", help="llama.cpp build tag (for example b7075)")
    parser.add_argument("--no-start", action="store_true", help="do not start the server")
    parser.add_argument("--no-smoke", action="store_true", help="skip smoke")
    parser.add_argument("--deep", action="store_true",
                        help="L2 smoke with the real LLM + model sha256")
    return parser.parse_args()


def apply_overrides(cache: Cache, args) -> None:
    """Flags override the cache; only successfully validated values are stored."""
    global _MODEL_REQUEST
    if args.llama:
        path = normalize_path(args.llama)
        if path and path.is_dir():
            found = sorted(path.rglob("llama-server.exe"))
            path = found[0] if found else None
        if path and path.is_file():
            cache.set("llama_exe", str(path))
            cache.set("llama_subcmd", None)
            cache.drop("llama_exe_stamp", "llama_flags")
        else:
            log(f"--llama: no binary at {args.llama}", "WARN")
    if args.llama_tag:
        cache.set("llama_tag", args.llama_tag)
    if args.model:
        path = normalize_path(args.model)
        if path and path.is_file() and gguf_file_ok(path):
            _store_model(cache, model_record(path))
        else:
            _MODEL_REQUEST = args.model
    if args.device is not None:
        cache.set("device", args.device)


def main() -> int:
    global _API_KEY
    _init_console()
    args = parse_args()
    LOGS_DIR.mkdir(exist_ok=True)
    log(f"setup start: repo={REPO_ROOT} {' '.join(sys.argv[1:])}".strip())
    cache = Cache(SETUP_JSON, reset=args.reset)
    apply_overrides(cache, args)
    _API_KEY = str(cache.get("api_key") or "")

    failures = 0
    todos = 0
    for name in PHASE_ORDER:
        blockers = [dep for dep in BLOCKED_BY.get(name, ())
                    if _PHASE_STATUS.get(dep) in ("fail", "skip", "todo")]
        if blockers:
            log(f"=== phase: {name} ===")
            warn(f"{name} skipped: {', '.join(blockers)} must run first")
            _PHASE_STATUS[name] = "skip"
            log("[skip ] " + name)
            continue
        log(f"=== phase: {name} ===")
        try:
            status = PHASES[name](cache, args)
        except Exception as exc:                    # noqa: BLE001
            log(f"{name}: {type(exc).__name__}: {exc}", "ERROR")
            status = "fail"
        _PHASE_STATUS[name] = status
        log(f"[{status:5s}] {name}")
        if status == "fail":
            failures += 1
        elif status == "todo":
            todos += 1
        if args.check:
            continue                                # --check writes nothing to disk
        try:
            cache.save()
        except OSError as exc:
            log(f"cache not saved: {exc}", "ERROR")

    if args.check:
        log(f"--check: broken {failures}, not configured {todos}, "
            f"skipped {sum(1 for v in _PHASE_STATUS.values() if v == 'skip')}")
        return 1 if (failures or todos) else 0
    if failures:
        log(f"setup done: {failures} failed phases")
        return 1
    log("setup done: all green")
    return 2 if _WARNINGS else 0


if __name__ == "__main__":
    sys.exit(main())
