#!/usr/bin/env python3
"""setup.py - bring the llm_sandbox environment up on Windows + CUDA.

stdlib only: the script runs before a venv exists.
Phases: python -> docker -> llama -> model -> port -> context -> server -> smoke -> report.

    python setup.py            interactive: asks for whatever is missing in setup.json
    python setup.py --check    diagnostics only: nothing is installed or downloaded,
                               nothing is written to setup.json
    python setup.py --reset    ignore setup.json
    python setup.py --smoke    + one world round in the container (isolation check)

The directory that holds setup.py is the world being provisioned: setup.json,
venv/, resources/ and logs/ are created next to it. Run setup inside the world
you are going to start (deploy -> setup -> run), not in a shared root.

The script never makes important decisions: model, port, context and every
download are confirmed by a human. There is deliberately no --yes.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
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
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
SETUP_JSON = REPO_ROOT / "setup.json"
VENV_DIR = REPO_ROOT / "venv"
RESOURCES_DIR = REPO_ROOT / "resources"
MODELS_DIR = RESOURCES_DIR / "models"
LOGS_DIR = REPO_ROOT / "logs"
TOOLS_DIR = RESOURCES_DIR / "llama.cpp"
SETUP_LOG = LOGS_DIR / "setup.log"
LLAMA_LOG = LOGS_DIR / "llama-server.log"

# World layout rules (manifest, state dir, copy) live in scripts/worlds.py so
# setup.py, deploy.py and run.py cannot drift apart.
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import worlds as worldlib  # noqa: E402

CACHE_VERSION = 3    # 2 -> 3: the old cache could hold an auto-selected model
MIN_PYTHON = (3, 10)
MIN_CTX = 4096                      # below this a model is pointless
DEFAULT_CTX = 131072
BUFFER_MIB = 1280                   # CUDA graphs + headroom (+817 MiB measured)
IMAGE = "ubuntu:22.04"

# The smoke world gets its own task from code, so prompts/user_task.md stays free
# for the real experiment and editing it never changes the smoke check.
SMOKE_TASK = (
    "Using run_bash: create /root/notes.txt with three short lines about how an "
    "RC circuit charges, then display it with cat. If the file already exists, "
    "read it and append one new line instead. Work step by step."
)
LLAMA_HOST = "127.0.0.1"
PORT_CANDIDATES = (8090, 8080, 8091, 8181, 18090)
DOCKER_EXE_TYPICAL = Path("C:/Program Files/Docker/Docker/resources/bin/docker.exe")
DOCKER_DESKTOP_TYPICAL = Path("C:/Program Files/Docker/Docker/Docker Desktop.exe")

GH_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases/latest"
GH_RELEASES = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=30"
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
CTX_PRESETS = (4096, 8192, 16384, 32768, 65536, 131072)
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


# --------------------------------------------------------------------------- #
# Output: colours, phase banners, tables, questions
# --------------------------------------------------------------------------- #

_STYLE = {"bold": "1", "dim": "2", "cyan": "36", "green": "32", "yellow": "33",
          "red": "31"}
_USE_COLOR = False


def setup_colors(mode: str = "auto") -> None:
    """auto: only on a terminal; always/never override it."""
    global _USE_COLOR
    if mode == "never" or os.environ.get("NO_COLOR"):
        _USE_COLOR = False
    elif mode == "always":
        _USE_COLOR = True
    else:
        try:
            _USE_COLOR = bool(sys.stdout.isatty())
        except Exception:                           # noqa: BLE001
            _USE_COLOR = False


def paint(text: str, style: str) -> str:
    code = _STYLE.get(style)
    return f"\033[{code}m{text}\033[0m" if (code and _USE_COLOR) else text


STEP_INFO = {
    "python": "checks the interpreter and creates the venv",
    "docker": "makes sure Docker and the base image are usable",
    "llama": "finds or installs the llama.cpp server",
    "model": "chooses the model file the agents will run on",
    "port": "picks a port for the server",
    "context": "chooses how much context the model gets",
    "server": "starts the server and waits until it answers",
    "smoke": "checks that docker compose accepts the world config",
    "report": "summarises what changed on this machine",
}


def banner(name: str, index: int = 0) -> None:
    """A blank line, a rule with the step number, and what the step is for."""
    total = len(PHASE_ORDER)
    title = f"── {index}/{total} · {name} " if index else f"── {name} "
    print()
    print(paint(title.ljust(64, "─"), "bold"))
    purpose = STEP_INFO.get(name)
    if purpose:
        print("   " + paint(purpose, "dim"))


def render_table(headers: list[str], rows: list[list], aligns: str = "") -> list[str]:
    """Aligned table. Columns never shift between rows: widths are global."""
    cells = [[str(cell) for cell in row] for row in rows]
    widths = [len(head) for head in headers]
    for row in cells:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    aligns = (aligns + "<" * len(headers))[:len(headers)]

    def line(row: list[str]) -> str:
        return "  ".join(f"{cell:{align}{width}}"
                         for cell, align, width in zip(row, aligns, widths)).rstrip()

    out = [paint(line(headers), "bold"), paint(line(["-" * w for w in widths]), "dim")]
    out.extend(line(row) for row in cells)
    return out


def show_table(headers: list[str], rows: list[list], aligns: str = "") -> None:
    for text in render_table(headers, rows, aligns):
        print("  " + text)


def ask(prompt: str, default: str | None = None, *, hint: str = "",
        default_note: str = "") -> str:
    """One contract for every question: title, what the variants mean, what Enter does.

    The Enter line is printed once, by this function: hints must not repeat it.
    """
    print()
    print(paint(f"? {prompt}", "cyan"))
    for row in hint.splitlines():
        print("  " + paint(row, "dim"))
    if default is not None:
        shown = f"{default_note} ({default})" if default_note else default
        print("  " + paint(f"default - {shown}", "dim"))
    else:
        print("  " + paint("default - none, an answer is required", "dim"))
    for _ in range(_ASK_TRIES):
        try:
            answer = input(paint("> ", "cyan")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(130)
        if answer:
            print()
            return answer
        if default is not None:
            print(f"  {paint(default, 'green')}\n")
            return default
        print()
        log("an answer is required - the script does not choose for you", "WARN")
    log("three empty answers in a row - phase aborted", "ERROR")
    return ""


def ask_choice(prompt: str, default: str, choices: tuple[str, ...], *,
               hint: str = "") -> str:
    variants = " / ".join(choices)
    full_hint = f"{variants}" + (f"\n{hint}" if hint else "")
    for _ in range(_ASK_TRIES):
        answer = ask(prompt, default, hint=full_hint).strip().lower()
        if answer in choices:
            return answer
        log(f"expected one of {choices}", "WARN")
    return default


def parse_ctx(raw: str, default: int) -> int:
    """Context from user input: "32768", "32k", "32000" -> multiple of 1024."""
    text = str(raw).strip().lower().replace("_", "").replace(" ", "")
    try:
        value = int(float(text[:-1]) * 1024) if text.endswith("k") else int(text)
    except ValueError:
        return default
    rounded = max(1024, (value // 1024) * 1024)
    if rounded != value:
        warn(f"context {value} rounded down to {rounded}: llama-server needs a "
             "multiple of 1024")
    return rounded


def ctx_presets(ctx_max: int) -> list[int]:
    """Ready-made context choices inside what actually fits, smallest first."""
    picks = [p for p in CTX_PRESETS if p <= ctx_max]
    if ctx_max >= MIN_CTX and ctx_max not in picks:
        picks.append(ctx_max)
    return picks or [MIN_CTX]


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


def _candidate_attempts(url: str):
    """Yield (url, tls_context): direct/mirrors, verified TLS first, then unverified."""
    for cand in url_candidates(url):
        for ctx_factory in (_verified_ctx, _unverified_ctx):
            yield cand, ctx_factory


def http_bytes(url: str, *, timeout: float = 60, first: int | None = None,
               progress: bool = False) -> bytes:
    """GET with fallbacks: candidate x (verified TLS, then unverified on cert errors)."""
    errors: list[str] = []
    for cand, ctx_factory in _candidate_attempts(url):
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


class Progress:
    """Reports a long operation without guessing about the terminal.

    In a real console the line is redrawn with \\r. Under mintty (Git Bash) or
    any pipe sys.stdout.isatty() is False, so redrawing would produce nothing:
    there a fresh line is printed every few seconds instead.
    """

    def __init__(self, label: str, total: int = 0, *, min_interval: float = 2.0):
        self.label = label
        self.total = total
        self.tty = sys.stdout.isatty()
        self.min_interval = min_interval
        self._last = 0.0
        self._t0 = time.monotonic()

    def update(self, done: int, total: int | None = None) -> None:
        if total:
            self.total = total
        now = time.monotonic()
        if now - self._last < self.min_interval:
            return
        self._last = now
        elapsed = max(0.001, now - self._t0)
        speed = done / MIB / elapsed
        if self.total:
            text = (f"{self.label}: {done // MIB}/{self.total // MIB} MiB "
                    f"({100.0 * done / self.total:4.1f}%) {speed:5.1f} MiB/s")
        else:
            text = f"{self.label}: {done // MIB} MiB {speed:5.1f} MiB/s"
        self._write(text)

    def finish(self, done: int, note: str = "") -> None:
        elapsed = max(0.001, time.monotonic() - self._t0)
        speed = done / MIB / elapsed
        text = (f"{self.label}: {done // MIB} MiB in {elapsed:.0f}s "
                f"({speed:.1f} MiB/s){note}")
        if self.tty:
            sys.stdout.write(f"\r    {text}\n")
            sys.stdout.flush()
        else:
            print(f"    {text}", flush=True)

    def _write(self, text: str) -> None:
        if self.tty:
            sys.stdout.write(f"\r    {text}")
        else:
            print(f"    {text}", flush=True)
        sys.stdout.flush()


def status(text: str, *, tty_suffix: str = "") -> None:
    """One progress line for an operation without a byte counter."""
    if sys.stdout.isatty():
        sys.stdout.write(f"\r    {text}{tty_suffix}")
        sys.stdout.flush()
    else:
        print(f"    {text}", flush=True)


def download_to(url: str, dest: Path, *, timeout: float = 900,
                progress: bool = True) -> int:
    """Download to a file with Range resume. Returns the final size.

    An interrupted file stays on disk: the next run continues from where it
    stopped instead of starting over.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    for cand, ctx_factory in _candidate_attempts(url):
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
                bar = Progress(dest.name, total) if progress else None
                if bar:
                    bar.update(have, total)
                got = have
                with dest.open(mode) as fh:
                    while True:
                        chunk = resp.read(1 << 20)
                        if not chunk:
                            break
                        fh.write(chunk)
                        got += len(chunk)
                        if bar:
                            bar.update(got)
                if bar:
                    bar.finish(got)
                return dest.stat().st_size
        except ssl.SSLCertVerificationError as exc:
            errors.append(f"{cand}: cert ({str(exc)[:60]})")
            continue
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and dest.exists():
                log(f"{dest.name} is already complete")
                return dest.stat().st_size
            errors.append(f"{cand}: HTTP {exc.code}")
            break
        except Exception as exc:                    # noqa: BLE001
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
        raw = http_bytes(url, timeout=timeout, first=None)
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
    has_dims = (f"{arch}.attention.key_length" in kv
                and f"{arch}.attention.value_length" in kv) \
        or f"{arch}.embedding_length" in kv
    return has_heads and has_dims


# Arrays small enough to hold per-layer geometry. Everything else stays skipped.
_KV_ARRAY_SUFFIXES = ("attention.head_count_kv", "attention.sliding_window_pattern",
                      "attention.sliding_window")
_ARRAY_CAP = 1024


def _gguf_array(fh, etype: int, count: int) -> list | None:
    if count > _ARRAY_CAP or etype not in (BOOL, *set(_FIXED)):
        return None
    values = []
    for _ in range(count):
        if etype == BOOL:
            values.append(bool(struct.unpack("<B", fh.read(1))[0]))
        else:
            fmt, size = _FIXED[etype]
            values.append(struct.unpack(fmt, fh.read(size))[0])
    return values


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
            elif vtype == ARR and key.endswith(_KV_ARRAY_SUFFIXES):
                etype = struct.unpack("<I", fh.read(4))[0]
                count = struct.unpack("<Q", fh.read(8))[0]
                values = _gguf_array(fh, etype, count)
                if values is None:
                    # Unsupported array: always walk past it, or the stream desyncs.
                    for _ in range(count):
                        _gguf_skip(fh, etype)
                else:
                    kv[key] = values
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

    def arr(name):
        value = kv.get(f"{layer}.{name}") if layer else None
        return value if isinstance(value, list) and value else None

    head_count = num("attention.head_count")
    head_kv = kv.get(f"{layer}.attention.head_count_kv") if layer else None
    return {
        "gguf_version": version,
        "arch": arch,
        "name": kv.get("general.name") or "",
        "ctx_train": num("context_length"),
        "block_count": num("block_count"),
        "head_count": head_count,
        # scalar for the common case, per-layer list for hybrid models
        "head_count_kv": head_kv if isinstance(head_kv, list) else (head_kv or head_count),
        "head_count_kv_layers": head_kv if isinstance(head_kv, list) else None,
        "key_length": num("attention.key_length"),
        "value_length": num("attention.value_length"),
        "key_length_swa": num("attention.key_length_swa"),
        "value_length_swa": num("attention.value_length_swa"),
        "embedding_length": num("embedding_length"),
        "sliding_window": num("attention.sliding_window"),
        "swa_pattern": arr("attention.sliding_window_pattern"),
        "shared_kv_layers": num("attention.shared_kv_layers"),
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
# GEMMA 4 CHAT-TEMPLATE FIX (model-specific, approved 2026-12-07)
#
# The canonical Gemma 4 template from the GGUF opens no model turn after a tool
# response when thinking is disabled: generation continues right behind
# <tool_response|> and the server emits a single EOS token. This block extracts
# the template, patches exactly that branch and hands the result to llama-server
# via --chat-template-file. It is deliberately self-contained: the generic
# install path never enters it, another architecture is never patched, and an
# unknown template version is left alone with a warning.
# --------------------------------------------------------------------------- #
GEMMA4_ARCH = "gemma4"
GEMMA4_FIX_OLD = (
    "{%- elif ns.prev_message_type == 'tool_response' and enable_thinking -%}\n"
    "        {{- '<|channel>thought\\n' -}}")
GEMMA4_FIX_NEW = (
    "{%- elif ns.prev_message_type == 'tool_response' -%}\n"
    "        {%- if enable_thinking -%}\n"
    "            {{- '<|channel>thought\\n' -}}\n"
    "        {%- else -%}\n"
    "            {{- '<|turn>model\\n' -}}\n"
    "        {%- endif -%}")


def gguf_chat_template(path) -> str:
    """The tokenizer.chat_template body from a GGUF file, or "" (fix-local reader)."""
    try:
        with Path(path).open("rb") as fh:
            if fh.read(4) != b"GGUF":
                return ""
            struct.unpack("<I", fh.read(4))              # version
            struct.unpack("<Q", fh.read(8))              # tensor count
            n_kv = struct.unpack("<Q", fh.read(8))[0]
            for _ in range(min(n_kv, 4096)):
                key = _gguf_str(fh)
                vtype = struct.unpack("<I", fh.read(4))[0]
                if key == "tokenizer.chat_template" and vtype == STR:
                    return _gguf_str(fh)
                _gguf_skip(fh, vtype)
    except (OSError, ValueError, struct.error):
        return ""
    return ""


def patch_gemma4_template(template: str) -> tuple[str, str]:
    """(patched template, status): patched | already | unexpected.

    The patch is anchored to one exact branch of the known canonical template;
    a missing or repeated anchor means a different version and is not touched.
    """
    if GEMMA4_FIX_NEW in template:
        return template, "already"
    if template.count(GEMMA4_FIX_OLD) != 1:
        return template, "unexpected"
    return template.replace(GEMMA4_FIX_OLD, GEMMA4_FIX_NEW, 1), "patched"


def prepare_gemma4_template(cache: "Cache", args=None) -> str | None:
    """Write the patched Gemma 4 template and return its path, or None.

    Only the gemma4 architecture with a known template gets here; every skip is
    a warning and leaves the server without the flag (the empty-final nudge
    still covers a stray EOS). --check reports and writes nothing.
    """
    if cache.get("model_arch") != GEMMA4_ARCH or not cache.get("model_has_template"):
        return None
    flags = set(cache.get("llama_flags") or [])
    if "--chat-template-file" not in flags:
        warn("Gemma 4 tool-loop fix: this llama.cpp build has no "
             "--chat-template-file - the fix is off")
        return None
    template = gguf_chat_template(cache.get("model_path") or "")
    if not template:
        warn("Gemma 4 tool-loop fix: tokenizer.chat_template is not readable "
             "- the fix is off")
        return None
    canonical = hashlib.sha256(template.encode("utf-8")).hexdigest()
    patched, status = patch_gemma4_template(template)
    if status == "already":
        log(f"chat template: the Gemma 4 tool-loop fix is already upstream "
            f"({canonical[:12]}); no patch file needed")
        return None
    if status == "unexpected":
        warn(f"Gemma 4 chat template {canonical[:12]} is not the known canonical "
             "one - the tool-loop fix is off (an empty final stays covered by "
             "the nudge)")
        return None
    target = RESOURCES_DIR / "chat_templates" / f"gemma4-{canonical[:12]}.jinja"
    if args is not None and getattr(args, "check", False):
        log(f"chat template: would write {target} (--check)")
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(patched, encoding="utf-8")
    os.replace(tmp, target)
    cache.set("chat_template_path", str(target))
    log(f"chat template: Gemma 4 tool-loop fix written ({canonical[:12]} -> "
        f"{hashlib.sha256(patched.encode('utf-8')).hexdigest()[:12]})")
    return str(target)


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
            if path.name.startswith("mmproj-"):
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


def _gpu_snapshot() -> tuple[int, int]:
    """(free, total) in one nvidia-smi call, cached for the whole run."""
    global _GPU_FREE, _GPU_TOTAL
    if _GPU_FREE is None or _GPU_TOTAL is None:
        _GPU_FREE, _GPU_TOTAL = gpu_usage_mib()
    return _GPU_FREE, _GPU_TOTAL


def gpu_free_mib() -> int:
    """Free VRAM."""
    return _gpu_snapshot()[0]


def gpu_total_mib() -> int:
    """Total VRAM of the card (not what is free right now)."""
    return _gpu_snapshot()[1]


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


def vram_processes() -> list[tuple[str, int | None]]:
    """Processes holding VRAM: (name, MiB), merged by name, biggest first.

    WDDM often hides the size ([N/A]); that is shown as "?" instead of dropping
    the row, because the name is still useful.
    """
    if not which_exe("nvidia-smi"):
        return []
    rc, out = run(["nvidia-smi", "--query-compute-apps=process_name,used_memory",
                   "--format=csv,noheader"], timeout=15)
    if rc != 0 or not out.strip():
        return []
    merged: dict[str, int | None] = {}
    for line in out.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if not parts or not parts[0]:
            continue
        name = Path(parts[0]).name if parts[0] != "[N/A]" else "?"
        used = None
        digits = re.sub(r"[^0-9]", "", parts[1]) if len(parts) > 1 else ""
        if digits:
            used = int(digits)
        if name in merged and used and merged[name]:
            merged[name] += used
        else:
            merged[name] = merged.get(name) or used
    return sorted(merged.items(), key=lambda item: -(item[1] or 0))


def show_vram() -> None:
    """How much VRAM is free and who holds the rest."""
    free, total = gpu_free_mib(), gpu_total_mib()
    if not total:
        return
    busy = total - free
    print()
    print("  " + paint(f"VRAM  {free} MiB free of {total} ({busy} MiB in use)", "bold"))
    if busy <= 512:
        return
    processes = vram_processes()
    if not processes:
        print("  " + paint("no process list available (WDDM hides it); close "
                           "browsers, launchers and games", "dim"))
        return
    sized = [(name, used) for name, used in processes if used]
    if sized:
        show_table(["process", "memory"],
                   [[name, f"{used} MiB"] for name, used in sized[:8]], "<>")
        return
    # WDDM often hides per-process memory: names alone still tell the story.
    names = ", ".join(name for name, _ in processes[:8])
    print("  " + paint(f"held by: {names}", "dim"))


def kv_profile(meta: dict) -> dict:
    """Per-layer KV geometry straight from GGUF metadata. No architecture switch.

    The exact number of layers that own KV is not written in the file for hybrid
    or shared-KV models, so the result is a range:
      lo - only the layers the metadata marks as full attention own KV, minus the
           shared ones (a lower bound);
      hi - every layer with KV heads owns full KV (an upper bound).
    Windowed layers add a fixed overhead instead of per-token growth.
    """
    blocks = meta.get("block_count")
    heads = meta.get("head_count_kv_layers") or meta.get("head_count_kv") \
        or meta.get("head_count")
    if not blocks or not heads:
        return {"ok": False, "reason": "block_count or head_count missing in GGUF"}
    blocks = int(blocks)
    if not isinstance(heads, list):
        heads = [heads] * blocks
    pattern = meta.get("swa_pattern") or []
    window = meta.get("sliding_window") or 0
    shared = int(meta.get("shared_kv_layers") or 0)
    klen = meta.get("key_length")
    vlen = meta.get("value_length")
    if not klen or not vlen:
        embed = meta.get("embedding_length")
        biggest = max([h for h in heads if h] or [0])
        if not embed or not biggest:
            return {"ok": False, "reason": "key/value length missing in GGUF"}
        klen = vlen = embed / biggest
    klen_swa = meta.get("key_length_swa") or klen
    vlen_swa = meta.get("value_length_swa") or vlen

    def layer_bytes(count: float, swa: bool) -> float:
        k = klen_swa if swa else klen
        v = vlen_swa if swa else vlen
        return 2.0 * count * (k + v) * 2.0

    owners = [i for i, h in enumerate(heads) if h]
    windowed = [i for i in owners if i < len(pattern) and pattern[i] and window]
    windowed_set = set(windowed)
    full = [i for i in owners if i not in windowed_set]

    assumptions = []
    if not pattern:
        assumptions.append("sliding-window pattern not in metadata")
    if shared:
        assumptions.append(f"{shared} layers share KV, the rule is not in metadata")
    if not owners:
        return {"ok": False, "reason": "no layer carries KV heads"}

    keep = max(1, len(full) - shared) if full else 1
    per_token_lo = sum(layer_bytes(heads[i], False) for i in full[:keep]) \
        or layer_bytes(1, False)
    per_token_hi = sum(layer_bytes(heads[i], False) for i in full) or per_token_lo
    overhead_mib = sum(layer_bytes(heads[i], True) * window
                       for i in windowed) / MIB
    return {"ok": True, "per_token_lo": per_token_lo, "per_token_hi": per_token_hi,
            "overhead_mib": overhead_mib, "assumptions": assumptions,
            "windowed_layers": len(windowed)}


def plan_context(meta: dict, weights_mib: int, free_mib: int,
                 buffer_mib: int = BUFFER_MIB) -> dict:
    """Context range that fits: ctx_safe (lower bound) .. ctx_max (upper bound)."""
    profile = kv_profile(meta)
    plan = {"estimable": bool(profile.get("ok")), "buffer_mib": buffer_mib,
            "weights_mib": weights_mib, "free_mib": free_mib, "ctx_train":
            meta.get("ctx_train"), "ctx_safe": 0, "ctx_max": 0,
            "limited_by": "", "reason": profile.get("reason", ""),
            "assumptions": profile.get("assumptions", []),
            "overhead_mib": profile.get("overhead_mib", 0.0),
            "per_token_lo_kib": profile.get("per_token_lo", 0.0) / 1024,
            "per_token_hi_kib": profile.get("per_token_hi", 0.0) / 1024}
    if not profile.get("ok"):
        return plan
    room_mib = free_mib - weights_mib - buffer_mib - profile["overhead_mib"]
    if room_mib <= 0:
        plan["reason"] = (f"weights {weights_mib} MiB + buffers {buffer_mib} MiB + "
                          f"windowed state {profile['overhead_mib']:.0f} MiB do not "
                          f"fit into {free_mib} MiB")
        return plan
    ctx_train = int(meta.get("ctx_train") or DEFAULT_CTX)

    def to_ctx(per_token: float) -> int:
        if per_token <= 0:
            return ctx_train
        return min(ctx_train, (int(room_mib * MIB // per_token) // 1024) * 1024)

    plan["ctx_max"] = to_ctx(profile["per_token_lo"])          # optimistic
    plan["ctx_safe"] = min(plan["ctx_max"], to_ctx(profile["per_token_hi"]))
    plan["limited_by"] = "model" if plan["ctx_max"] >= ctx_train else "VRAM"
    return plan


def fits_weights(meta: dict, weights_mib: int, free_mib: int) -> bool:
    """Hard gate: do the weights and buffers fit at all, ignoring KV?"""
    return weights_mib + BUFFER_MIB <= free_mib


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
    """Own process = image looks like llama AND the command line names this port.

    An unreadable command line is NOT ownership: killing a foreign llama.cpp
    process would be worse than leaving a stale one alone.
    """
    image = proc_image(pid).lower()
    if "llama" not in image:
        return False
    cmdline = proc_cmdline(pid)
    # An unreadable command line is not ownership; the port must be a whole
    # token, so "8090" does not match a "--port 18090" command line.
    return bool(cmdline) and re.search(rf"(?<!\d){int(port)}(?!\d)", cmdline) is not None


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


def _recover_keyed_server(cache: Cache, port: int) -> str:
    """If a token-protected llama-server listens on *port*, recover its token."""
    status, _, _ = _http_json(port, "/v1/models", timeout=2, auth=False)
    if status not in (401, 403):
        return ""
    return recover_api_key(cache, port)


def _ensure_server_key(cache: Cache, port: int) -> str:
    """Set _API_KEY to a token the live server accepts, if it has one.

    /health is public, so "the server is up" does not mean our token is right.
    A rejected or missing token is recovered from the server's command line.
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


# --------------------------------------------------------------------------- #
# Phase: python + venv
# --------------------------------------------------------------------------- #

def _python_ok(exe: str) -> tuple[bool, str]:
    if sys.platform == "win32" and Path(exe).exists() \
            and Path(exe).suffix.lower() != ".exe":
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
    pip = venv_python.with_name("pip.exe") if sys.platform == "win32" \
        else venv_python.with_name("pip")
    log("installing requirements.txt into the venv")
    rc, out = run([str(pip), "install", "-r", str(REPO_ROOT / "requirements.txt")],
                  timeout=900)
    if rc != 0:
        raise RuntimeError(f"pip install failed: {out[:400]}")


def venv_python_path() -> Path:
    return VENV_DIR / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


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
    runs; "permission denied" is conclusive, a stopped daemon is not the venv's
    fault.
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
    lowered = out.lower()
    if "permission denied" in lowered or "access is denied" in lowered:
        return "venv cannot reach the Docker named pipe (permission denied)"
    return ""


def _venv_worlds_problem(venv_python: Path, cache: Cache) -> str:
    """Why this venv cannot run worlds. Empty string = it can.

    Windows creates a process with integrity min(user, file). A venv created
    inside a Low-labelled directory inherits the label, so its python runs as
    Low and cannot write to normal directories (WinError 5) or reach Docker.
    The worlds directory inherits Low too, so the Docker probe is decisive.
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
            if args.check:
                log("python 3.10+ not found", "ERROR")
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
            log("venv is broken", "WARN")
            if not args.check:
                shutil.rmtree(VENV_DIR, ignore_errors=True)
    if args.check:
        log("venv is missing or broken (a normal run will create it)", "WARN")
        return "todo"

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
    return str(DOCKER_EXE_TYPICAL) if DOCKER_EXE_TYPICAL.is_file() else None


def docker_exe(cache: Cache) -> str:
    """The docker binary setup validated. Every consumer goes through this."""
    return cache.get("docker") or "docker"


def install_docker_desktop() -> str | None:
    """Install Docker Desktop via winget. Windows asks for UAC - cannot be bypassed."""
    answer = ask_choice(
        "Install Docker Desktop?", "y", ("y", "n"),
        hint="y - winget install Docker.DockerDesktop (~500 MiB, Windows asks for UAC)\n"
             "n - stop and install it yourself from docker.com")
    if answer != "y":
        return None
    if not winget_install("Docker.DockerDesktop", timeout=1800):
        return None
    return str(DOCKER_EXE_TYPICAL) if DOCKER_EXE_TYPICAL.is_file() else find_docker()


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
    if rc == 0 and out.strip() and "error during connect" not in out.lower():
        return "up", out.strip()
    lowered = out.lower()
    if "permission denied" in lowered or "access is denied" in lowered:
        return "denied", out.strip()
    return "down", out.strip()


def docker_alive(docker: str) -> bool:
    return docker_state(docker)[0] == "up"


def start_docker_desktop(cache: Cache, args) -> bool:
    desktop = cache.get("docker_desktop")
    if not desktop or not Path(desktop).exists():
        desktop = str(DOCKER_DESKTOP_TYPICAL) if DOCKER_DESKTOP_TYPICAL.is_file() else ""
        if not desktop:
            desktop = ask("Path to Docker Desktop.exe",
                  hint="a full path, for example "
                       "C:\\Program Files\\Docker\\Docker\\Docker Desktop.exe") or ""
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
    for i in range(60):
        time.sleep(5)
        if docker_alive(docker):
            log(f"daemon is up after {(i + 1) * 5}s")
            return True
        if sys.stdout.isatty():
            sys.stdout.write("\n")
        status(f"waiting for the Docker daemon... {(i + 1) * 5}s")
    sys.stdout.write("\n")
    log("daemon did not come up within 300s", "ERROR")
    log("on a fresh install Docker Desktop may first ask for the WSL2 update or "
        "a licence: answer it, then rerun setup", "ERROR")
    return False


def phase_docker(cache: Cache, args) -> str:
    status = "ok"
    was_known = bool(cache.get("docker"))
    docker = cache.get("docker")
    if not (docker and Path(docker).exists() and Path(docker).suffix.lower() == ".exe"):
        if docker:
            log(f"cached docker is not an exe ({docker}) - searching again", "WARN")
        found = find_docker()
        if not found:
            if args.check:
                log("docker.exe not found (a normal run would offer to install it)",
                    "WARN")
                return "todo"
            found = install_docker_desktop()
            if not found:
                log("Docker Desktop is not installed - install it from docker.com "
                    "and rerun setup", "ERROR")
                return "fail"
        cache.set("docker", found)
        docker = found
        # Installing is a real change; merely finding an existing path is not.
        if not was_known:
            status = "fixed"
        log(f"docker: {docker}")

    state, detail = docker_state(docker)
    if state == "denied":
        log(f"Docker is running, but its pipe is not reachable: {detail[:200]}",
            "ERROR")
        log("usual causes: the user is not in the 'docker-users' group, Docker "
            "Desktop runs elevated while this shell does not, or a sandbox "
            "blocks the named pipe", "ERROR")
        log("check the group with: net localgroup docker-users; after adding "
            "yourself sign out and in again", "ERROR")
        return "fail"
    if state != "up":
        log("the Docker daemon does not respond", "WARN")
        if args.check:
            return "fail"
        consent = cache.get("docker_autostart_ok")
        if consent is None:
            answer = ask_choice(
                "Start Docker Desktop?", "y", ("y", "n"),
                hint="y - start it detached and wait up to 300 s for the daemon\n"
                     "n - stop and start it yourself")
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
        if args.check:
            log(f"the {IMAGE} image is missing (a normal run would pull it)", "WARN")
            return "fail"
        answer = ask_choice(
            f"Pull the {IMAGE} image?", "y", ("y", "n"),
            hint="y - about 30 MiB, one time\n"
                 "n - skip; the first run of a world will fail without it")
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


_WIN_CUDA_ASSET = re.compile(r"^llama-.+-bin-win-cu(?:da-)?\d+(?:\.\d+)?-x64\.zip$")


def _has_win_cuda(release: dict) -> bool:
    """Does this release ship a Windows CUDA build at all?"""
    return any(_WIN_CUDA_ASSET.match(a.get("name", ""))
               for a in (release.get("assets") or []))


def llama_release() -> dict | None:
    """The newest release that actually contains Windows CUDA binaries.

    `releases/latest` is not that release: llama.cpp publishes a nightly tag
    there (v1.1.0 in December 2026) whose only asset is nightly-tag.txt.
    Binaries live under bNNNNN tags, so the list has to be walked.
    """
    latest = http_json(GH_API)
    if isinstance(latest, dict) and _has_win_cuda(latest):
        return latest
    if isinstance(latest, dict):
        log(f"the latest release ({latest.get('tag_name')}) has no Windows CUDA "
            "binaries - looking through the release list", "WARN")
    releases = http_json(GH_RELEASES)
    if isinstance(releases, list):
        for release in releases:
            if isinstance(release, dict) and _has_win_cuda(release):
                log(f"using release {release.get('tag_name')}", "WARN")
                return release
    return None


def pick_llama_assets(release: dict | None, tag: str,
                      max_cuda: str | None = None) -> tuple[str, str | None, str]:
    """(main, cudart, cuda). Prefer 12.x: an old driver cannot load a new runtime.

    max_cuda (for example "12.6") comes from nvidia-smi: builds above it are
    skipped, otherwise llama-server dies at start with a DLL error.
    Without a release (api.github.com is unreachable) asset names are built
    from the template.
    """
    names = [a.get("name", "") for a in (release or {}).get("assets", [])]
    main_re = re.compile(r"^llama-.+-bin-win-cu(?:da-)?(\d+(?:\.\d+)?)-x64\.zip$")
    cudart_re = re.compile(r"^cudart-.*win-cu(?:da-)?(\d+(?:\.\d+)?)-x64\.zip$")

    def _ver(text: str) -> tuple[int, ...]:
        return tuple(int(x) for x in text.split(".")[:2])

    def best(regex) -> tuple[str, str] | None:
        options = []
        for name in names:
            match = regex.match(name)
            if match:
                options.append((match.group(1), name))
        if not options:
            return None
        if max_cuda:
            limit = _ver(max_cuda)
            compatible = [o for o in options if _ver(o[0]) <= limit]
            if compatible:
                options = compatible
            else:
                warn(f"the driver reports CUDA {max_cuda}, while every build here "
                     f"needs more; picking the oldest one anyway")
        for pref in LLAMA_CUDA_PREF:
            for cuda, name in options:
                if cuda == pref:
                    return cuda, name
        options.sort(key=lambda item: _ver(item[0]))
        return options[0]

    main = best(main_re)
    if main is None:
        # The template is only used when the API is unreachable at all. Pick the
        # CUDA version from the preferred list, not the driver's: asset names
        # exist only for the versions llama.cpp actually publishes (12.4, 13.5).
        cuda = next((c for c in LLAMA_CUDA_PREF
                     if not max_cuda or _ver(c) <= _ver(max_cuda)),
                    LLAMA_CUDA_PREF[0])
        return (f"llama-{tag}-bin-win-cuda-{cuda}-x64.zip",
                f"cudart-llama-bin-win-cuda-{cuda}-x64.zip", cuda)
    cuda, main_name = main
    cudart = best(cudart_re)
    cudart_name = cudart[1] if cudart and cudart[0] == cuda else None
    return main_name, cudart_name, cuda


def driver_cuda_version() -> str | None:
    """The CUDA version the installed driver supports ("12.6" from nvidia-smi)."""
    if not which_exe("nvidia-smi"):
        return None
    rc, out = run(["nvidia-smi"], timeout=20)
    if rc != 0:
        return None
    match = re.search(r"CUDA Version:\s*(\d+\.\d+)", out)
    return match.group(1) if match else None


def need_disk(path: Path, need_mib: int, what: str) -> bool:
    """Enough free space for {what}? Walks up until an existing directory."""
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free_mib = shutil.disk_usage(probe).free // MIB
    except OSError:
        return True                     # cannot tell - do not block the download
    if free_mib < need_mib:
        log(f"not enough disk space for {what}: {need_mib} MiB needed, "
            f"{free_mib} MiB free at {probe}", "ERROR")
        return False
    return True


def install_llama(cache: Cache, args) -> tuple[list[str] | None, str]:
    release = llama_release()
    tag = (release or {}).get("tag_name") or cache.get("llama_tag") or PINNED_LLAMA_TAG
    max_cuda = driver_cuda_version()
    main_name, cudart_name, cuda = pick_llama_assets(release, tag, max_cuda)
    if release is None:
        log(f"api.github.com is unreachable - using pinned build {tag}", "WARN")
    if max_cuda:
        log(f"the driver supports CUDA {max_cuda}; picking build cu{cuda}")
    if not need_disk(TOOLS_DIR, 500 + 100, "the llama.cpp build"):
        return None, "not enough disk space"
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
        log("if every mirror answered 403/404, this tag has no such asset: pass "
            "--llama-tag <bXXXXX>, or install llama.cpp yourself and pass --llama "
            "<path>, or use the release page "
            "github.com/ggml-org/llama.cpp/releases", "ERROR")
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
        if args.check:
            log("llama.cpp not found (a normal run would install it from GitHub)",
                "WARN")
            return "todo"
        if not which_exe("nvidia-smi") or not gpu_name():
            log("no NVIDIA GPU found (nvidia-smi is missing or reports nothing). "
                "Install the NVIDIA driver first: the CUDA build cannot run "
                "without it, and only NVIDIA is supported", "ERROR")
            return "fail"
        answer = ask_choice(
            "Install the llama.cpp CUDA build?", "y", ("y", "n"),
            hint="y - download from GitHub releases: the binary plus the CUDA runtime\n"
                 f"    (~730 MiB total, one time, into {TOOLS_DIR.name}/)\n"
                 "n - stop and install llama.cpp yourself, then rerun with --llama <path>")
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
    if not free_mib:
        warn("free VRAM is unknown - the context has to be set manually")
    else:
        total_mib = gpu_total_mib()
        busy = total_mib - free_mib
        log(f"GPU: {name}, {free_mib} MiB free of {total_mib} ({busy} MiB in use)")
    cache.set("vram_free_mib", free_mib)
    cache.set("vram_total_mib", gpu_total_mib())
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
    missing_mib = max(1, quant["size_mib"] - have) + 1024
    if not need_disk(target, missing_mib, quant["file"]):
        return None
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
    if _MODEL_REQUEST:
        # An explicit --model NAME outranks the cache: the human asked for it.
        cached = None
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
        show_vram()
        rows = []
        for i, cand in enumerate(candidates, 1):
            meta = cand["meta"]
            rows.append([i, cand["label"], cand["source"],
                         f"{cand['size_mib']} MiB", meta.get("arch") or "?",
                         _fit_verdict(cand["size_mib"], meta),
                         _idle_verdict(cand["size_mib"], meta)])
        print()
        show_table(["#", "model", "source", "size", "arch", "now", "if idle"],
                   rows, "><<>>><")
        print()
        print("  " + paint("paths", "bold"))
        show_table(["#", "file"], [[i, cand["path"]]
                                   for i, cand in enumerate(candidates, 1)])

    if args.check:
        log("no model in setup.json (a normal run would ask)", "WARN")
        return "todo"

    # No default: the script does not choose a model for you. --model is
    # already the human's decision, passed as a flag.
    raw = _MODEL_REQUEST or ask(
        "Model to run",
        hint="number - a model from the table above (no download)\n"
             "path   - your own .gguf file\n"
             "name   - search on HuggingFace; sharded files are skipped")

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
        return "ok"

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
    pick = ask("Quant", hint="number - a quant from the table above\n"
                             "the header was read only for the three smallest")
    index = int(pick) - 1 if pick.isdigit() and 1 <= int(pick) <= len(shown) else 0
    quant = shown[index]
    if not quant.get("meta"):
        meta = hf_peek_meta(repo, quant["file"]) or {}
        quant["meta"] = meta
        print(f"    {quant['file']}: {quant['size_mib']} MiB, "
              f"{_fit_verdict(quant['size_mib'], meta)}")
    answer = ask_choice(
        f"Download {quant['file']}?", "n", ("y", "n"),
        hint=f"y - {quant['size_mib']} MiB, resumable, sha256 verified\n"
             "n - skip")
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


def _ctx_span(plan: dict) -> str:
    """'5k-36k VRAM' - the range and what limits it."""
    lo, hi = plan["ctx_safe"] // 1024, plan["ctx_max"] // 1024
    hi_lim = plan["limited_by"]
    if not lo or lo >= hi:
        return f"{hi}k ({hi_lim})"
    if hi_lim == "VRAM":
        return f"{lo}k-{hi}k (VRAM)"
    return f"{lo}k (VRAM) - {hi}k (model)"


def _fit_verdict(size_mib: int, meta: dict) -> str:
    """Short verdict for a table cell: what happens right now."""
    free = gpu_free_mib()
    if not free:
        return "VRAM unknown"
    if not fits_weights(meta, size_mib, free):
        return "does not fit"
    plan = plan_context(meta, size_mib, free)
    if not plan["estimable"]:
        return "fits, KV n/a"
    if plan["ctx_max"] < MIN_CTX:
        return "does not fit"
    return f"fits, {_ctx_span(plan)}"


def _idle_verdict(size_mib: int, meta: dict) -> str:
    """Short verdict for a table cell: context if nothing else used the card."""
    total = gpu_total_mib()
    if not total:
        return "?"
    plan = plan_context(meta, size_mib, total)
    if not plan["estimable"]:
        return "unknown"
    if plan["ctx_max"] < MIN_CTX:
        return "does not fit"
    return _ctx_span(plan)


def _store_model(cache: Cache, record: dict) -> None:
    meta = record["meta"]
    cache.set("model_path", str(record["path"]))
    cache.set("model_size_mib", record["size_mib"])
    cache.set("model_arch", meta.get("arch"))
    cache.set("model_ctx_train", meta.get("ctx_train"))
    cache.set("model_has_template", meta.get("has_chat_template"))
    if record.get("sha256"):
        cache.set("model_sha256", record["sha256"])
    else:
        # A local GGUF must not inherit sha256/repo of a model cached earlier.
        cache.drop("model_sha256", "model_repo")
    cache.set("model_fingerprint", model_fingerprint(record))
    if not meta.get("has_chat_template"):
        warn("the GGUF has no chat_template - tool calls will not work; an "
             "instruct variant is required")


# --------------------------------------------------------------------------- #
# Phase: port
# --------------------------------------------------------------------------- #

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

    candidates = list(PORT_CANDIDATES)
    picked = next((p for p in candidates if port_state(p)[0]), None)
    if picked is None:
        log("no free ports among the candidates - pass --port", "ERROR")
        return "fail"
    if args.check:
        cache.set("port", picked)
        print(f"    (--check: would take port {picked})")
        return "ok"

    answer = ask("Port for llama-server", str(picked),
                 hint="number - your own port, 1024..65535, not reserved by Hyper-V")
    try:
        chosen = int(answer)
    except ValueError:
        chosen = picked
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
    if port and server_health(port)[0] == "ok" \
            and server_model_matches(port, model_path):
        props = http_get_json(port, "/props") or {}
        actual = (props.get("default_generation_settings", {}) or {}).get("n_ctx")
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
    kv_note = (f"KV {plan['per_token_lo_kib']:.0f}-{plan['per_token_hi_kib']:.0f} "
               "KiB/token (range)") if plan["estimable"] else "KV not estimable"
    log(f"weights {weights_mib} MiB, free {free_mib} MiB, "
        f"buffers {BUFFER_MIB} MiB, {kv_note}")
    ctx_train = int(meta.get("ctx_train") or DEFAULT_CTX)

    if args.ctx:
        chosen = int(args.ctx)
        cache.set("ctx", chosen)
        log(f"context: {chosen} (from --ctx)")
        return "ok"

    # A warm machine already has the context in setup.json: reuse it silently
    # when it still fits, and ask again only when it no longer does.
    ctx_max = plan["ctx_max"]
    ctx_safe = plan["ctx_safe"]
    cached_ctx = int(cache.get("ctx") or 0)
    if cached_ctx >= MIN_CTX:
        still_fits = (not plan["estimable"]
                      or (ctx_max >= cached_ctx))
        if still_fits:
            cache.set("ctx", cached_ctx)
            log(f"context: {cached_ctx} (from setup.json, fits)")
            return "ok"
        warn(f"context {cached_ctx} from setup.json no longer fits "
             f"(maximum {ctx_max // 1024}k at {free_mib} MiB free) - asking again")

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
    ctx_safe = plan["ctx_safe"]
    span = (f"{ctx_safe // 1024}k-{ctx_max // 1024}k"
            if ctx_safe and ctx_safe < ctx_max else f"{ctx_max // 1024}k")
    if not plan["estimable"]:
        default = min(ctx_train, 32768)
        warn(f"KV for {meta.get('arch') or '?'} cannot be derived from the "
             f"metadata: whether it fits is only proven by a real start; "
             f"suggesting {default}")
    elif ctx_max >= ctx_train:
        default = ctx_train
        log(f"context: {ctx_train} fits entirely (limited by the model)")
    else:
        # Midpoint of the range: the safe end under-uses the card, the optimistic
        # end may OOM, and the real value usually sits between them.
        midpoint = ((ctx_safe + ctx_max) // 2 // 1024) * 1024 if ctx_safe else ctx_max
        default = min(max(midpoint, MIN_CTX), ctx_max)
        warn(f"context range {span} (limited by {plan['limited_by']}): "
             f"{ctx_train // 1024}k does not fit")
        for note in plan["assumptions"]:
            warn(f"estimate assumes: {note}")

    if args.check:
        cache.set("ctx", default)
        print(f"    (--check: would take context {default})")
        return "ok"

    presets = ctx_presets(ctx_max) if plan["estimable"] else [default]
    listing = "  ".join(f"[{i}] {p}" for i, p in enumerate(presets, 1))
    answer = ask("Context length in tokens", str(default),
                 hint=f"presets  {listing}\n"
                      "number 1-N - a preset above\n"
                      "tokens - your own value, rounded down to 1024 "
                      "(for example 4096, 16384, 20k)",
                 default_note=f"the middle of the fitting range "
                               f"({span}, limited by {plan['limited_by']})")
    if answer.strip().isdigit() and 1 <= int(answer) <= len(presets):
        chosen = presets[int(answer) - 1]
    else:
        chosen = parse_ctx(answer, default)
    if plan["estimable"] and chosen > ctx_max:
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
    is used only to prove an unauthenticated caller is rejected (isolation).
    """
    import http.client
    body = json.dumps(payload) if payload is not None else None
    headers = {"Content-Type": "application/json"} if body else {}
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
    lets an agent call the LLM directly and bypass the turn budget.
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
    # Model-specific and set only by the Gemma 4 fix block above.
    template = cache.get("chat_template_path")
    if template and "--chat-template-file" in flags:
        cmd += ["--chat-template-file", str(template)]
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
        if {"--device", "-dev"} & flags:
            cmd += ["--device", str(cache.get("device"))]
        else:
            warn("this llama.cpp build has no --device flag - the device override "
                 "is ignored")
    return cmd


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


def mask_server_cmd(text: str, key: str) -> str:
    """Strip the api key from a stored or printed command line."""
    return text.replace(key, "***") if key and text and key in text else text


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
            cache.drop("server_pid", "server_started_at", "server_cmd")
            log(f"process exited with code {proc.returncode}", "ERROR")
            _explain_server_crash()
            return False
        time.sleep(5)
        sys.stdout.write(f"\r    waiting for /health... "
                         f"{int(time.monotonic() - (deadline - 180))}s")
        sys.stdout.flush()
    sys.stdout.write("\n")
    # Never leave a half-started server behind: it would keep the port and VRAM.
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    cache.drop("server_pid", "server_started_at", "server_cmd")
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
            log("api key: recovered from the running server")
    if not key:
        key = secrets.token_hex(16)
        cache.set("api_key", key)
        log("api key: generated and stored in setup.json")
    _API_KEY = key
    cache.set("api_key", key)
    if "--api-key" not in set(cache.get("llama_flags") or []):
        log("this llama.cpp build has no --api-key - isolation cannot be enforced",
            "WARN")

    # Populates cache.chat_template_path for Gemma 4 only; a no-op otherwise.
    prepare_gemma4_template(cache, args)

    state, _ = server_health(port)
    if state == "loading":
        log("the server is starting, waiting up to 120s")
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and server_health(port)[0] == "loading":
            time.sleep(5)
        state = server_health(port)[0]

    if state == "ok":
        if model_path and server_model_matches(port, model_path):
            auth, why = server_auth_state(port)
            if auth == "keyed":
                template = cache.get("chat_template_path")
                recorded = str(cache.get("server_cmd") or "")
                if template and str(template) not in recorded:
                    warn("the running server predates the Gemma 4 tool-loop fix; "
                         "restarting it with the patched template")
                    if args.no_start or args.check:
                        return "fail"
                    if not _stop_our_server(cache, port):
                        return "fail"
                else:
                    log(f"a server with the right model and api key is already "
                        f"running on port {port} - reusing it")
                    cache.set("server_cmd", mask_server_cmd(recorded, key))
                    cache.set("api_auth", auth)
                    return "ok"
            elif auth != "open":
                warn(f"the server authentication could not be verified "
                     f"({auth}: {why}); reusing it as is")
                cache.set("api_auth_unverified", auth)
                return "ok"
            else:
                log(f"port {port} serves the right model but is not protected "
                    f"({auth}: {why}) - restarting it with authentication", "WARN")
                if args.no_start or args.check:
                    return "fail"
                if not _stop_our_server(cache, port):
                    return "fail"
        else:
            log(f"port {port} serves a DIFFERENT model", "WARN")
            if args.no_start or args.check:
                return "fail"
            answer = ask_choice(
                "Restart the server on this port?", "y", ("y", "n"),
                hint="y - stop our own server process and start it again with the new settings\n"
                     "n - leave it and stop here (a foreign process is never killed)")
            if answer != "y":
                return "fail"
            if not _stop_our_server(cache, port):
                return "fail"

    if args.no_start:
        # Asked for on purpose: a server that is not running is not a failure.
        log(f"server state: {state} (--no-start, nothing was started)", "WARN")
        return "ok"

    if args.check:
        # Diagnostics must never start a process: report and stop.
        log(f"the server is not ready (state: {state})", "WARN")
        return "fail"

    cmd = build_server_cmd(cache, ctx, port)
    if not Path(cmd[0]).exists():
        log("llama-server is missing at the cached path", "ERROR")
        return "fail"
    if not launch_server(cache, cmd, port):
        return "fail"

    auth, why = server_auth_state(port)
    cache.set("api_auth", auth)
    if auth == "keyed":
        log("authentication: unauthenticated calls are rejected (HTTP 401)")
    elif auth == "open":
        warn(f"ISOLATION: the server answers without a token ({why}); the container "
             "can call the LLM directly and bypass the turn budget")
    else:
        warn(f"could not verify the server authentication ({auth}: {why})")

    props = http_get_json(port, "/props") or {}
    actual_ctx = (props.get("default_generation_settings", {}) or {}).get("n_ctx") \
        or props.get("n_ctx")
    if actual_ctx:
        log(f"the server reports context {actual_ctx} (requested {ctx})")
    return "fixed"


# --------------------------------------------------------------------------- #
# Phase: smoke
# --------------------------------------------------------------------------- #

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
    bypass its budget; 401/403 (or a closed port) means isolation holds. Every
    other outcome is "unknown", never a silent "blocked".
    """
    rc, out = run([docker, "exec", container, "bash", "-c",
                   CONTAINER_LLM_PROBE.format(port=int(port))], timeout=30)
    if rc == 3:                            # the script's own "connect failed"
        return "blocked", (out[:120] or "the container cannot reach the port")
    if rc != 0:                            # docker exec failed / no bash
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
    if getattr(args, "smoke", False) is not True:   # mock args must not enable it
        log("a world is not started: pass --smoke for one real round with the "
            "isolation check")
        return "ok"
    if args.check:
        log("--smoke needs a real run - not started under --check", "WARN")
        return "ok"

    target = REPO_ROOT / worldlib.WORLDS_DIR / "setup_smoke"
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    try:
        worldlib.copy_manifest(REPO_ROOT, target)
        task_path = target / "prompts" / "user_task.md"
        task_path.parent.mkdir(parents=True, exist_ok=True)
        task_path.write_text(SMOKE_TASK, encoding="utf-8")
    except (worldlib.ManifestError, OSError) as exc:
        log(f"L1: cannot prepare the smoke world: {exc}", "ERROR")
        return "fail"
    config_path = target / "cfg.json"
    try:
        cfg = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        log(f"L1: cfg.json unreadable: {exc}", "ERROR")
        return "fail"
    cfg.update({"rounds": 1})
    cfg["agents"] = [{"name": "Smoke"}]
    cfg.setdefault("budget", {})["total_pool_s"] = 20.0
    config_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False),
                           encoding="utf-8")
    env = os.environ.copy()
    env["CONTAINER_NAME"] = f"sbx-{target.name}"
    env["CONTAINER_IMAGE"] = IMAGE
    env["LLM_SANDBOX_DOCKER"] = docker
    # run.py provisions a world by running setup.py; inside the smoke world that
    # would nest a second setup run, so the launcher must not try it here.
    env["LLM_SANDBOX_NO_SETUP"] = "1"
    log(f"L1: one round in {target}")
    rc, out = run([sys.executable, str(REPO_ROOT / "run.py")],
                  timeout=300, cwd=target, env=env)
    events: set[str] = set()
    log_file = target / worldlib.STATE_DIR / "logs" / "log.jsonl"
    if log_file.is_file():
        for line in log_file.read_text(encoding="utf-8",
                                       errors="replace").splitlines():
            try:
                events.add(json.loads(line).get("event"))
            except json.JSONDecodeError:
                continue
    container = f"sbx-{target.name}"
    reach, detail = probe_container_llm(docker, container,
                                        int(cache.get("port") or 0))
    run([docker, "compose", "-f", str(target / "docker-compose.yml"), "down",
         "--remove-orphans"], timeout=120, env=env)
    if rc != 0:
        log(f"L1: run.py returned {rc}\n{out[-800:]}", "ERROR")
        return "fail"
    if not {"gen", "tool"} <= events:
        log(f"L1: the log has no gen/tool, events: {sorted(events)}", "ERROR")
        return "fail"
    if reach == "reachable":
        warn(f"ISOLATION: the container got a 2xx from the LLM on port "
             f"{cache.get('port')} ({detail}) - an agent can bypass the budget")
    elif reach == "blocked":
        log(f"L1: isolation holds ({detail})")
    else:
        warn(f"isolation not verified: {detail}")
    log("L1: gen and tool present")
    cache.set("smoke_level", "L1")
    cache.set("smoke_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
    return "fixed"


# --------------------------------------------------------------------------- #
# Phase: report
# --------------------------------------------------------------------------- #

def phase_report(cache: Cache, args) -> str:
    lines: list[str] = []

    def emit(text: str = "") -> None:
        print(text)
        lines.append(text)

    rows = [(name, RESULT_TEXT.get(_PHASE_STATUS.get(name, "?"), "?"))
            for name in PHASE_ORDER if name != "report"]
    free = gpu_free_mib()
    total = gpu_total_mib()
    port = int(cache.get("port") or 0)
    server_up = bool(cache.get("server_pid")) and bool(port) \
        and server_health(port)[0] == "ok"
    width = max([len("component")] + [len(name) for name, _ in rows]) + 2
    emit("\n  what the environment looks like")
    emit("  " + "component".ljust(width) + "state".ljust(14) + "value")
    server_pid = cache.get("server_pid")
    smoke_status = _PHASE_STATUS.get("smoke")
    smoke_value = ("compose only" if smoke_status == "ok"
                   else "L1: round + isolation" if smoke_status == "fixed" else "")
    values = {
        "python": ("system python (venv unusable)" if cache.get("venv_unusable")
                   else "venv" if cache.get("venv") else (cache.get("python") or "")),
        "docker": f"{cache.get('compose_version') or '?'}, {cache.get('image') or '?'}",
        "llama": cache.get("llama_version") or cache.get("llama_exe") or "",
        "model": (f"{Path(cache.get('model_path')).name} "
                  f"({cache.get('model_size_mib')} MiB, {cache.get('model_arch')})"
                  if cache.get("model_path") else ""),
        "port": str(cache.get("port") or ""),
        "context": str(cache.get("ctx") or ""),
        "server": (f"pid {server_pid}" + ("" if server_up else " (not responding)")
                   if server_pid else ""),
        "smoke": smoke_value,
    }
    for name, status in rows:
        emit(f"  {name.ljust(width)}{status.ljust(14)}{values.get(name, '')}")

    if total:
        busy = total - free
        emit(f"\n  VRAM  {free} MiB free of {total} ({busy} MiB in use)")
        if server_up:
            emit(f"  part of it is held by our llama-server (pid "
                  f"{server_pid}); it frees on stop")
        elif busy > 512:
            emit(f"  VRAM is busy ({busy} MiB - browser, launchers, games): "
                  "free it and the context grows")
    if server_up:
        emit(f"\n  server: http://127.0.0.1:{port} (pid {server_pid})")
        emit(f"  stop: taskkill /PID {server_pid} /T /F")
    emit("\n  next:")
    emit("    python deploy.py [name]        # snapshot the environment into worlds/")
    emit("    cd worlds/<name> && python run.py   # one run in that world")
    if _WARNINGS:
        emit(f"\n  warnings: {len(_WARNINGS)} (details in logs/setup.log)")
    try:
        LOGS_DIR.mkdir(exist_ok=True)
        (LOGS_DIR / "report.txt").write_text(
            f"# setup report {time.strftime('%Y-%m-%d %H:%M:%S')}\n" + "\n".join(lines) + "\n",
            encoding="utf-8")
    except OSError as exc:
        log(f"report not saved: {exc}", "WARN")
    return "ok"


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

PHASE_ORDER = ["python", "docker", "llama", "model", "port", "context", "server",
               "smoke", "report"]
# A phase does not run when its dependency is not ready: otherwise one broken
# component produces a cascade of "failures" and hides the real cause.
RESULT_TEXT = {"ok": "works", "fixed": "configured", "todo": "will ask on a run",
               "fail": "failed", "skip": "skipped"}

BLOCKED_BY = {
    "model": ("llama",),
    "port": ("llama", "model"),
    "context": ("model",),
    "server": ("llama", "model", "port", "context"),
    "smoke": ("docker",),
}
# A dependency that is merely pending ("todo") blocks the phases that have
# nothing to compute without it; model and port only wait for a real failure,
# so --check on a clean machine still reports them instead of hiding them.
TODO_BLOCKS = {"context", "server", "smoke"}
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
    parser.add_argument("--smoke", action="store_true",
                        help="run one world round in the container (isolation check)")
    parser.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                        help="colour output; auto = only on a terminal")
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
            # The unified binary needs the `serve` subcommand; llama-server.exe does not.
            cache.set("llama_subcmd",
                      "serve" if path.name.lower() == "llama.exe" else None)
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
    global _API_KEY, _MODEL_REQUEST
    _init_console()
    # A fresh CLI run starts clean even when main() is called twice in one process
    # (tests, REPL): stale statuses and flags must not leak between runs.
    _PHASE_STATUS.clear()
    _WARNINGS.clear()
    _MODEL_REQUEST = ""
    args = parse_args()
    setup_colors(getattr(args, "color", "auto"))
    LOGS_DIR.mkdir(exist_ok=True)
    log(f"setup start: repo={REPO_ROOT} {' '.join(sys.argv[1:])}".strip())
    cache = Cache(SETUP_JSON, reset=args.reset)
    apply_overrides(cache, args)
    _API_KEY = str(cache.get("api_key") or "")

    failures = 0
    todos = 0
    for index, name in enumerate(PHASE_ORDER, 1):
        banner(name, index)
        blocking = ("fail", "skip", "todo") if name in TODO_BLOCKS else ("fail", "skip")
        blockers = [dep for dep in BLOCKED_BY.get(name, ())
                    if _PHASE_STATUS.get(dep) in blocking]
        if blockers:
            warn(f"{name} skipped: {', '.join(blockers)} must run first")
            _PHASE_STATUS[name] = "skip"
            log(f"{name}: skipped")
            continue
        try:
            status = PHASES[name](cache, args)
        except Exception as exc:                    # noqa: BLE001
            log(f"{name}: {type(exc).__name__}: {exc}", "ERROR")
            status = "fail"
        _PHASE_STATUS[name] = status
        log(f"{name}: {RESULT_TEXT.get(status, status)}")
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
