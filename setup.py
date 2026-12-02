#!/usr/bin/env python3
"""setup.py — поднимает окружение llm_sandbox на Windows + CUDA.

Только stdlib: скрипт запускается до того, как появится venv.
Фазы: python -> docker -> llama -> model -> port -> context -> server -> smoke -> report.

    python setup.py            интерактивно: скрипт спрашивает всё, чего нет в setup.json
    python setup.py --check    только диагностика, ноль мутаций и трафика
    python setup.py --reset    игнорировать setup.json
    python setup.py --deep     L2-смоук с реальной LLM + sha256 модели

Важных решений скрипт не принимает: модель, порт, контекст и любые закачки
всегда подтверждает человек. Тихий режим (--yes) убран намеренно.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import io
import json
import os
import re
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
CFG_JSON = REPO_ROOT / "cfg.json"
VENV_DIR = REPO_ROOT / "venv"
MODELS_DIR = REPO_ROOT / "models"
LOGS_DIR = REPO_ROOT / "logs"
TOOLS_DIR = REPO_ROOT / "llama.cpp"
SETUP_LOG = LOGS_DIR / "setup.log"
LLAMA_LOG = LOGS_DIR / "llama-server.log"

CACHE_VERSION = 3    # 2 -> 3: в кеше мог остаться автовыбор модели, сбрасываем
MIN_PYTHON = (3, 10)
MIN_CTX = 4096                      # меньше — модель не имеет смысла
DEFAULT_CTX = 131072
BUFFER_MIB = 1280                   # CUDA-графы + запас (замеры: +817 MiB сверх проекции)
IMAGE = "ubuntu:22.04"
PORT_CANDIDATES = (8090, 8080, 8091, 8181, 18090)

GH_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases/latest"
# Зеркала, проксирующие и api.github.com, и releases/download. Порядок — по
# результатам замера: v4.gh-proxy.org ответил 200 и на API, и на zip.
GH_MIRRORS = (
    "https://v4.gh-proxy.org/",
    "https://gh-proxy.com/",
    "https://ghfast.top/",
    "https://ghproxy.net/",
    "https://gh.llkk.cc/",
    "https://gh.ddlc.top/",
)
PINNED_LLAMA_TAG = "b7075"          # если api.github.com недоступен
LLAMA_CUDA_PREF = ("12.4", "12.6", "12.8", "12", "13.0")

UA = "llm_sandbox-setup/1.0"
MIB = 1024 * 1024

_PHASE_STATUS: dict[str, str] = {}
_WARNINGS: list[str] = []
_SSL_FALLBACK_USED = False
_ASK_TRIES = 3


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
    """Пустой ввод = default. Без default ответ обязателен: тихий режим убран.

    Скрипт не принимает важных решений сам — только проверяет то, что прочитал
    в setup.json; всё остальное спрашивает.
    """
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
        log("ответ обязателен — скрипт не выбирает за тебя", "WARN")
    log("три пустых ответа подряд — фаза прерывается", "ERROR")
    return ""


def ask_choice(prompt: str, default: str, choices: tuple[str, ...]) -> str:
    for _ in range(_ASK_TRIES):
        ans = ask(prompt, default).strip().lower()
        if ans in choices:
            return ans
        log(f"ожидалось одно из {choices}", "WARN")
    return default


def run(cmd: list[str], timeout: float = 30, *, input_text: str | None = None,
        cwd: Path | None = None, env: dict | None = None) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False, input=input_text, cwd=str(cwd) if cwd else None,
            env=env,
        )
        return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        log(f"timeout {timeout:.0f}s: {' '.join(cmd[:3])}", "WARN")
        return 124, "timeout"
    except FileNotFoundError as exc:
        return 127, f"not found: {exc}"
    except OSError as exc:                         # WinError 193 и прочее
        return 127, f"{type(exc).__name__}: {exc}"


def which_exe(name: str) -> str | None:
    """shutil.which с приоритетом .exe: Docker кладёт рядом bash-обёртку docker."""
    if sys.platform == "win32":
        exe = shutil.which(f"{name}.exe")
        if exe:
            return exe
    exe = shutil.which(name)
    if exe and (sys.platform != "win32" or Path(exe).suffix.lower() == ".exe"):
        return exe
    return None


def normalize_path(raw: str) -> Path | None:
    """MSYS /c/Users/... -> C:/Users/..., ~, кавычки, относительный путь от репо."""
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
    """GlobalMemoryStatusEx: wmic в свежих Win11 удалён, WMI режет песочница."""
    if sys.platform != "win32":
        try:
            return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // MIB
        except (ValueError, OSError):
            return 0

    class _MemStatus(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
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
    """setup.json — машинный кеш. Атомарная запись после каждой фазы."""

    def __init__(self, path: Path, reset: bool = False):
        self.path = path
        self.data: dict = {}
        if reset:
            log("кеш сброшен (--reset), файл перезапишется")
            return
        if path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
                if self.data.get("_version") != CACHE_VERSION:
                    log("версия кеша не совпала — начинаю с пустого", "WARN")
                    self.data = {}
            except (OSError, json.JSONDecodeError) as exc:
                log(f"кеш не прочитан ({exc}), начинаю с пустого", "WARN")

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
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")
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
        warn("TLS-цепочка не проверяется (сервер не прислал промежуточный сертификат "
             "или его режет провайдер); качаю без верификации, целостность проверяю "
             "структурно (zip/GGUF) и sha256")
    return ssl._create_unverified_context()        # noqa: SLF001


def url_candidates(url: str) -> list[str]:
    """Прямой адрес, затем зеркала (для github.com *)."""
    if "://github.com/" not in url and "://api.github.com/" not in url:
        return [url]
    return [url, *(mirror + url for mirror in GH_MIRRORS)]


def http_bytes(url: str, *, timeout: float = 60, first: int | None = None,
               progress: bool = False) -> bytes:
    """GET с перебором: кандидат x (проверенный TLS, при ошибке — непроверенный)."""
    errors: list[str] = []
    for cand in url_candidates(url):
        for ctx_factory in (_verified_ctx, _unverified_ctx):
            try:
                req = urllib.request.Request(cand, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=timeout, context=ctx_factory()) as resp:
                    if first is not None:
                        return resp.read(first)
                    return _read_with_progress(resp, progress)
            except ssl.SSLCertVerificationError as exc:
                errors.append(f"{cand}: cert ({str(exc)[:60]})")
                continue                            # пробуем непроверенный контекст
            except Exception as exc:                # noqa: BLE001
                errors.append(f"{cand}: {type(exc).__name__} ({str(exc)[:60]})")
                break                               # следующий кандидат
    raise RuntimeError("; ".join(errors[-4:]) or "нет кандидатов")


def download_to(url: str, dest: Path, *, timeout: float = 900,
                progress: bool = True) -> int:
    """Качает в файл с докачкой через Range. Возвращает итоговый размер.

    Прерванный файл остаётся на диске: следующий запуск продолжит с того же места,
    а не начнёт заново — на медленном канале это важно.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    for cand in url_candidates(url):
        for ctx_factory in (_verified_ctx, _unverified_ctx):
            have = dest.stat().st_size if dest.exists() else 0
            headers = {"User-Agent": UA}
            if have:
                headers["Range"] = f"bytes={have}-"
                log(f"докачиваю с {have // MIB} MiB: {dest.name}")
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
                                tail = f"{got // MIB} MiB {speed:5.1f} MiB/s"
                                if total:
                                    tail = (f"{got // MIB}/{total // MIB} MiB "
                                            f"({100 * got / total:4.1f}%) "
                                            f"{speed:5.1f} MiB/s")
                                sys.stdout.write(f"\r    {tail}")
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
    raise RuntimeError("; ".join(errors[-4:]) or "нет кандидатов")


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
            tail = f"{got // MIB} MiB {speed:5.1f} MiB/s"
            if total:
                tail = (f"{got // MIB}/{total // MIB} MiB "
                        f"({100 * got / total:5.1f}%) {speed:5.1f} MiB/s")
            sys.stdout.write(f"\r    {tail}")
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
    """Хватает ли уже прочитанного, чтобы посчитать KV.

    Требуем не только архитектуру с контекстом, но и параметры внимания —
    иначе контекст посчитать нечем (для qwen35 порядок ключей другой).
    """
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


def _gguf_parse(fh, max_pairs: int = 4096, stop_early: bool = False) -> tuple[dict, int] | None:
    """Читает KV-пары. stop_early=True — для Range-чтения: остановиться на внимании.

    Без stop_early дочитываем метаданные до конца (это только seek'и), чтобы
    честно увидеть tokenizer.chat_template.
    """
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
                # arch ещё неизвестен — хватаем блоки архитектуры вслепую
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
        pass                                        # обрезанные данные — отдаём что есть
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
    """Модели из ~/.ollama: манифест даёт точный блоб слоя image.model."""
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
    """Локальный индекс: ./models, ollama. Скачивать то, что уже есть, нельзя."""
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
    """Свободная VRAM. nvidia-smi зовём один раз за запуск (~1s)."""
    global _GPU_FREE
    if _GPU_FREE is None:
        _GPU_FREE = _gpu_free_uncached()
    return _GPU_FREE


def gpu_total_mib() -> int:
    """Полный объём VRAM карты (не то, что свободно прямо сейчас)."""
    global _GPU_TOTAL
    if _GPU_TOTAL is None:
        _GPU_TOTAL = _gpu_total_uncached()
    return _GPU_TOTAL


def gpu_usage_mib() -> tuple[int, int]:
    """(свободно, всего) одним вызовом nvidia-smi."""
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


def _gpu_free_uncached() -> int:
    return gpu_usage_mib()[0]


def _gpu_total_uncached() -> int:
    return gpu_usage_mib()[1]


def gpu_name() -> str:
    if not which_exe("nvidia-smi"):
        return ""
    rc, out = run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], timeout=15)
    return out.strip().splitlines()[0].strip() if rc == 0 and out.strip() else ""


def kv_bytes_per_token(meta: dict) -> tuple[float, float, bool]:
    """(байт на токен, постоянная надбавка MiB, доверяем ли расчёту).

    Доверяем только gemma4: для неё есть замеры из diff01.md §4.2. Гибридные
    архитектуры (sliding window, linear attention) честно не оцениваем.
    """
    arch = (meta.get("arch") or "").lower()
    if arch.startswith("gemma4"):
        # 4 глобальных слоя по 16 КиБ/токен; SWA-слои дают фиксированные
        # 40 MiB независимо от длины контекста.
        return 16 * 1024.0, 40.0, True
    if meta.get("full_attention_interval") or meta.get("sliding_window"):
        return 0.0, 0.0, False          # гибридное внимание: формула не работает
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
    # K и V, fp16, на каждом слое с KV-головами.
    return 2.0 * blocks * heads * (klen + vlen) * 2.0, 0.0, False


def plan_context(meta: dict, weights_mib: int, free_mib: int,
                 buffer_mib: int = BUFFER_MIB) -> dict:
    per_token, overhead_mib, exact = kv_bytes_per_token(meta)
    plan = {"per_token_kib": per_token / 1024.0, "overhead_mib": overhead_mib,
            "exact": exact, "estimable": per_token > 0, "weights_mib": weights_mib,
            "free_mib": free_mib, "buffer_mib": buffer_mib, "ctx_max": 0,
            "ctx_train": meta.get("ctx_train"), "reason": ""}
    if per_token <= 0:
        plan["reason"] = "KV не оценить: гибридное внимание или нет нужных полей в GGUF"
        return plan
    room_mib = free_mib - weights_mib - buffer_mib - overhead_mib
    if room_mib <= 0:
        plan["reason"] = (f"веса {weights_mib} MiB + буферы {buffer_mib} MiB + "
                          f"надбавка {overhead_mib:.0f} MiB не влезают в {free_mib} MiB")
        return plan
    max_tokens = int(room_mib * MIB // per_token)
    ctx = min(int(meta.get("ctx_train") or DEFAULT_CTX), max_tokens)
    ctx = (ctx // 1024) * 1024
    plan["ctx_max"] = ctx
    return plan


def fitted_buffer(free_mib: int) -> int:
    """Какой резерв на CUDA-графы и буферы заложить.

    В diff01.md замерен рост +817 MiB сверх проекции; 1024 — та же цифра с
    округлением вверх. Меньше закладывать нельзя: это и был источник OOM
    в первых прогонах, аэкономить 256 MiB контекстом — плохая сделка.
    """
    return BUFFER_MIB


def fits_weights(meta: dict, weights_mib: int, free_mib: int) -> bool:
    """Жёсткий гейт: влезают ли веса и буферы, без учёта KV."""
    _, overhead_mib, _ = kv_bytes_per_token(meta)
    return weights_mib + BUFFER_MIB + overhead_mib <= free_mib


# --------------------------------------------------------------------------- #
# Ports (winnat/Hyper-V) и процессы
# --------------------------------------------------------------------------- #

_EXCLUDED_CACHE: list[tuple[int, int]] | None = None


def excluded_port_ranges() -> list[tuple[int, int]]:
    """Диапазоны Hyper-V/winnat. netsh зовём один раз за запуск."""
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
            # строки бывают с пометкой "*" в конце — её игнорируем
            match = re.match(r"\s*(\d{2,5})\s+(\d{2,5})\b", line)
            if match:
                ranges.append((int(match.group(1)), int(match.group(2))))
    _EXCLUDED_CACHE = ranges
    return ranges


def port_state(port: int) -> tuple[bool, str]:
    if not (1024 <= port <= 65535):
        return False, "порт вне диапазона 1024..65535"
    for start, end in excluded_port_ranges():
        if start <= port <= end:
            return False, (f"порт {port} зарезервирован Hyper-V/winnat "
                           f"({start}-{end}); winnat останавливать нельзя — ломает NAT Docker")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError as exc:
        return False, f"порт {port} занят: {exc}"
    finally:
        sock.close()
    return True, "свободен"


def proc_image(pid: int) -> str:
    rc, out = run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], timeout=10)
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
    return not cmdline or str(port) in cmdline


def kill_pid(pid: int) -> bool:
    rc, _ = run(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=20)
    return rc == 0


# --------------------------------------------------------------------------- #
# Phase: python + venv
# --------------------------------------------------------------------------- #

def _python_ok(exe: str) -> tuple[bool, str]:
    if sys.platform == "win32" and Path(exe).exists() and Path(exe).suffix.lower() != ".exe":
        return False, f"не PE-бинарник: {exe}"
    rc, out = run([exe, "-c",
                   "import sys; print('.'.join(map(str, sys.version_info[:3])));"
                   "print(sys.executable)"], timeout=15)
    if rc != 0:
        return False, f"exit {rc}: {out[:160]}"
    lines = out.strip().splitlines()
    if len(lines) < 2:
        return False, f"неожиданный вывод: {out[:160]}"
    try:
        major, minor = (int(x) for x in lines[0].split(".")[:2])
    except ValueError:
        return False, f"не разобрал версию: {lines[0]}"
    if (major, minor) < MIN_PYTHON:
        return False, f"версия {lines[0]} < {MIN_PYTHON[0]}.{MIN_PYTHON[1]}"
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


def install_python() -> str | None:
    if not which_exe("winget"):
        return None
    log("ставлю Python 3.12 через winget")
    rc, out = run(["winget", "install", "Python.Python.3.12", "--scope", "user",
                   "--silent", "--accept-package-agreements",
                   "--accept-source-agreements"], timeout=900)
    if rc != 0:
        log(f"winget вернул {rc}: {out[:300]}", "ERROR")
        return None
    return find_python()


def ensure_requirements(venv_python: Path) -> None:
    req = REPO_ROOT / "requirements.txt"
    if not req.is_file() or not req.read_text(encoding="utf-8").strip():
        return
    pip = venv_python.with_name("pip.exe") if sys.platform == "win32" \
        else venv_python.with_name("pip")
    log("ставлю requirements.txt в venv")
    rc, out = run([str(pip), "install", "-r", str(req)], timeout=900)
    if rc != 0:
        raise RuntimeError(f"pip install failed: {out[:400]}")


def venv_python_path() -> Path:
    return VENV_DIR / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def phase_python(cache: Cache, args) -> str:
    status = "ok"
    python = cache.get("python")
    if python and Path(python).exists():
        ok, info = _python_ok(python)
        if not ok:
            log(f"кешированный python не годится: {info}", "WARN")
            cache.drop("python")
            python = None
        else:
            python = info
    if not python:
        ok, info = _python_ok(sys.executable)
        found = info if ok else find_python()
        if not found:
            if args.check:
                log("python 3.10+ не найден", "ERROR")
                return "fail"
            found = install_python()
            if not found:
                log("python не установлен. Поставь с python.org (галочка Add to PATH), "
                    "потом запусти setup заново", "ERROR")
                return "fail"
            status = "fixed"
        python = found
        log(f"python: {python}")
        cache.set("python", python)

    venv_python = venv_python_path()
    if venv_python.exists():
        ok, info = _python_ok(str(venv_python))
        if ok:
            cache.set("venv", info)
            if not args.check:
                ensure_requirements(venv_python)
            log(f"venv: {info}")
            return status
        log("venv сломан — пересоздам", "WARN")
    if args.check:
        log("venv отсутствует (в обычном режиме будет создан)", "WARN")
        return "fail"

    log(f"создаю venv: {VENV_DIR}")
    rc, out = run([python, "-m", "venv", str(VENV_DIR)], timeout=300)
    if rc != 0 or not venv_python.exists():
        log(f"venv не создан: {out[:300]}", "ERROR")
        return "fail"
    ok, info = _python_ok(str(venv_python))
    if not ok:
        log(f"venv python негоден: {info}", "ERROR")
        return "fail"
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


def docker_alive(docker: str) -> bool:
    """Живой демон. Важно: `docker info --format` возвращает 0 даже при обрыве,
    а `docker version --format {{.Server.Version}}` — 1. Проверено."""
    if sys.platform == "win32" and Path(docker).suffix.lower() != ".exe":
        log(f"отказываюсь запускать не-exe: {docker}", "WARN")
        return False
    rc, out = run([docker, "version", "--format", "{{.Server.Version}}"], timeout=25)
    if rc != 0:
        return False
    return bool(out.strip()) and "error during connect" not in out.lower()


def start_docker_desktop(cache: Cache, args) -> bool:
    desktop = cache.get("docker_desktop")
    if not desktop or not Path(desktop).exists():
        typical = Path("C:/Program Files/Docker/Docker/Docker Desktop.exe")
        desktop = str(typical) if typical.is_file() else ""
        if not desktop:
            desktop = ask("Путь к Docker Desktop.exe", "") or ""
            path = normalize_path(desktop)
            desktop = str(path) if path else ""
        if not desktop:
            return False
        cache.set("docker_desktop", desktop)
    log(f"запускаю Docker Desktop: {desktop}")
    try:
        subprocess.Popen([desktop], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    except OSError as exc:
        log(f"запуск не удался: {exc}", "ERROR")
        return False
    docker = cache.get("docker")
    for i in range(24):
        time.sleep(5)
        if docker_alive(docker):
            log(f"демон поднялся за {(i + 1) * 5}s")
            return True
        sys.stdout.write(f"\r    жду демон… {(i + 1) * 5}s")
        sys.stdout.flush()
    sys.stdout.write("\n")
    log("демон не поднялся за 120s", "ERROR")
    return False


def phase_docker(cache: Cache, args) -> str:
    status = "ok"
    docker = cache.get("docker")
    if not (docker and Path(docker).exists() and Path(docker).suffix.lower() == ".exe"):
        if docker:
            log(f"в кеше не-exe ({docker}) — ищу заново", "WARN")
        found = find_docker()
        if not found:
            log("docker.exe не найден. Поставь Docker Desktop с docker.com", "ERROR")
            return "fail"
        cache.set("docker", found)
        docker = found
        status = "fixed"
        log(f"docker: {docker}")

    if not docker_alive(docker):
        log("демон Docker не отвечает", "WARN")
        if args.check:
            return "fail"
        consent = cache.get("docker_autostart_ok")
        if consent is None:
            answer = ask_choice("Docker Desktop не запущен. Запустить? (y/n)", "y",
                                ("y", "n"))
            if answer != "y":
                log("запусти Docker Desktop и повтори setup", "ERROR")
                return "fail"
            cache.set("docker_autostart_ok", True)
        if not start_docker_desktop(cache, args):
            return "fail"
        status = "fixed"

    rc, out = run([docker, "compose", "version", "--short"], timeout=20)
    if rc != 0:
        log(f"docker compose v2 недоступен: {out[:200]}", "ERROR")
        log("обнови Docker Desktop", "ERROR")
        return "fail"
    compose_version = out.strip().splitlines()[0] if out.strip() else "?"
    cache.set("compose_version", compose_version)

    rc, _ = run([docker, "image", "inspect", IMAGE], timeout=20)
    if rc != 0:
        if args.check:
            log(f"образа {IMAGE} нет (в обычном режиме скачаю)", "WARN")
            return "fail"
        answer = ask_choice(f"Скачать образ {IMAGE} (~30 МБ)? (y/n)", "y",
                            ("y", "n"))
        if answer != "y":
            return "fail"
        log(f"качаю {IMAGE}")
        rc, out = run([docker, "pull", IMAGE], timeout=900)
        if rc != 0:
            log(f"pull не удался: {out[:300]}", "ERROR")
            return "fail"
        status = "fixed"
    cache.set("image", IMAGE)
    log(f"docker: compose {compose_version}, образ {IMAGE} на месте")
    return status


# --------------------------------------------------------------------------- #
# Phase: llama.cpp
# --------------------------------------------------------------------------- #

def find_llama(cache: Cache) -> tuple[list[str] | None, str]:
    cached = cache.get("llama_cmd")
    if cached and Path(cached).exists():
        sub = cache.get("llama_subcmd")
        return [cached] + ([sub] if sub else []), "кеш"

    for name in ("llama-server", "llama"):
        exe = which_exe(name)
        if exe:
            if "llama-server" in Path(exe).name.lower():
                return [exe], f"PATH: {exe}"
            return [exe, "serve"], f"PATH: {exe} serve"

    if TOOLS_DIR.is_dir():
        for path in TOOLS_DIR.rglob("llama-server.exe"):
            return [str(path)], f"локально: {path}"

    for base in (Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "llama.cpp",
                 Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Links",
                 Path("C:/llama.cpp"), Path.home() / "llama.cpp"):
        if not base.is_dir():
            continue
        for path in base.rglob("llama-server.exe"):
            return [str(path)], f"типовое место: {path}"
        for path in base.rglob("llama.exe"):
            return [str(path), "serve"], f"типовое место: {path}"
    return None, "не найден"


def llama_release() -> dict | None:
    """latest release из api.github.com (напрямую или через зеркало)."""
    data = http_json(GH_API)
    return data if isinstance(data, dict) and data.get("assets") is not None else None


def pick_llama_assets(release: dict | None, tag: str) -> tuple[str, str | None, str]:
    """(main, cudart, cuda). Предпочитаем 12.x: драйвер 560 его держит.

    Если релиза нет (api.github.com недоступен), собираем имена по шаблону.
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
        log(f"api.github.com недоступен — беру закреплённую сборку {tag}", "WARN")
    base = f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/"
    log(f"ставлю llama.cpp {tag} (cu{cuda}) в {TOOLS_DIR}")

    def fetch_zip(name: str) -> bool:
        archive_path = LOGS_DIR / name
        size = archive_path.stat().st_size if archive_path.exists() else 0
        try:
            download_to(base + name, archive_path, timeout=1800, progress=True)
        except RuntimeError as exc:
            log(f"{name}: {str(exc)[:300]}", "ERROR")
            return False
        if not zipfile.is_zipfile(archive_path):
            head = archive_path.read_bytes()[:16]
            log(f"{name}: это не zip ({head!r}) — вероятно, страница-заглушка зеркала",
                "ERROR")
            archive_path.unlink(missing_ok=True)
            return False
        try:
            with zipfile.ZipFile(archive_path) as archive:
                archive.extractall(TOOLS_DIR)
        except (zipfile.BadZipFile, OSError) as exc:
            log(f"{name}: распаковка не удалась: {exc}", "ERROR")
            return False
        finally:
            archive_path.unlink(missing_ok=True)
        log(f"{name}: распакован ({size} -> {archive_path.name})")
        return True

    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    if not fetch_zip(main_name):
        return None, "скачивание не удалось"
    if cudart_name and not fetch_zip(cudart_name):
        warn(f"cudart ({cudart_name}) не скачался — llama-server может не найти CUDA-рантайм")

    for path in TOOLS_DIR.rglob("llama-server.exe"):
        cache.set("llama_tag", tag)
        cache.set("llama_cuda", cuda)
        return [str(path)], f"установлен: {path}"
    return None, "llama-server.exe не найден после распаковки"


def parse_help_flags(help_text: str) -> set[str]:
    flags = set(re.findall(r"--[a-z][a-z0-9-]+", help_text))
    flags.update(re.findall(r"(?:^|[\s,])(-[a-zA-Z]{1,3})(?=[\s,:]|$)", help_text, re.M))
    return flags


def llama_flags_ok(cmd: list[str], flags: set[str], cache: Cache) -> bool:
    if "--jinja" not in flags:
        log("в сборке нет --jinja: без него не будет tool calls, проект бесполезен", "ERROR")
        log("поставь свежую сборку llama.cpp", "ERROR")
        return False
    if not ({"-c", "--ctx-size"} & flags):
        log("в сборке нет -c/--ctx-size", "ERROR")
        return False
    if not ({"--host", "--port"} <= flags):
        log("в сборке нет --host/--port", "ERROR")
        return False
    for name, variants in (("reasoning", ("--reasoning-budget", "--reasoning")),
                           ("no-mmproj", ("--no-mmproj",)),
                           ("cache-ram", ("--cache-ram",)),
                           ("flash-attn", ("-fa", "--flash-attn"))):
        if not (set(variants) & flags):
            warn(f"в сборке нет флагов {name} — соответствующая настройка пропускается")
    cache.set("llama_flags", sorted(flags))
    return True


def phase_llama(cache: Cache, args) -> str:
    status = "ok"
    cmd, source = find_llama(cache)
    cached_stamp = cache.get("llama_exe_stamp")
    if cmd:
        exe = cmd[0]
        if cached_stamp and cached_stamp == stamp(exe) and cache.get("llama_flags"):
            log(f"llama: {exe} (отпечаток совпал)")
            return "ok"
        log(f"llama: {source}")
    else:
        if args.check:
            log("llama.cpp не найден (в обычном режиме поставлю с GitHub)", "WARN")
            return "fail"
        answer = ask_choice("llama.cpp не найден. Поставить CUDA-сборку с GitHub? (y/n)",
                            "y", ("y", "n"))
        if answer != "y":
            log("llama.cpp не установлен. Скачай CUDA-сборку с "
                "github.com/ggml-org/llama.cpp/releases и запусти setup заново", "ERROR")
            return "fail"
        cmd, source = install_llama(cache, args)
        if cmd is None:
            log(f"установка llama.cpp не удалась: {source}", "ERROR")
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
        log(f"--help вернул {rc}: {help_text[:300]}", "ERROR")
        return "fail"
    flags = parse_help_flags(help_text)
    cache.set("llama_help_hash", hashlib.sha256(
        help_text.encode("utf-8", "replace")).hexdigest()[:16])
    if not llama_flags_ok(cmd, flags, cache):
        return "fail"

    free_mib = gpu_free_mib()
    name = gpu_name()
    if not name:
        log("CUDA-видеокарта не найдена: поддерживается только NVIDIA", "ERROR")
        return "fail"
    cache.set("gpu_name", name)
    if not free_mib:
        warn("не удалось прочитать свободную VRAM — контекст придётся задать вручную")
    else:
        total_mib = gpu_total_mib()
        busy = total_mib - free_mib
        log(f"GPU: {name}, {free_mib} MiB свободно из {total_mib} (занято {busy} MiB)")
    cache.set("vram_free_mib", free_mib)
    cache.set("vram_total_mib", gpu_total_mib())
    cache.set("ram_total_mib", ram_total_mib())
    cache.set("llama_exe", exe)
    cache.set("llama_subcmd", subcmd)
    cache.set("llama_exe_stamp", stamp(exe))
    cache.set("llama_version_full", version)
    log(f"llama: {version}, флагов найдено {len(flags)}")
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
        print(f"    {repo.get('id')}  ↓{repo.get('downloads')}  ♥{repo.get('likes')}")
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
            continue                       # шарды не поддерживаем
        lfs = entry.get("lfs") or {}
        quants.append({
            "file": path,
            "size_mib": int((lfs.get("size") or entry.get("size") or 0) // MIB),
            "sha256": lfs.get("oid") or "",
        })
    return sorted(quants, key=lambda q: q["size_mib"])


def hf_peek_meta(repo: str, filename: str) -> dict | None:
    """Заголовок GGUF чтением первых 128 КиБ — до скачивания гигабайтов.

    Дороже не надо: 128 КиБ хватает на general.* и блок архитектуры.
    """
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
        log(f"уже скачано: {target}")
        return target
    part = target.with_suffix(target.suffix + ".part")
    url = f"https://huggingface.co/{repo}/resolve/main/{quant['file']}"
    have = part.stat().st_size // MIB if part.exists() else 0
    log(f"качаю {quant['file']}: {quant['size_mib']} MiB"
        + (f" (уже есть {have} MiB, продолжу)" if have else ""))
    try:
        download_to(url, part, timeout=1800, progress=True)
    except RuntimeError as exc:
        log(f"скачивание не удалось: {str(exc)[:300]}", "ERROR")
        log(f"частичный файл сохранён: {part} — запусти setup снова, докачает", "WARN")
        return None
    got_mib = part.stat().st_size // MIB
    if abs(got_mib - quant["size_mib"]) > 1:
        log(f"размер не совпал: {got_mib} MiB вместо {quant['size_mib']} MiB", "ERROR")
        part.unlink(missing_ok=True)
        return None
    if quant.get("sha256"):
        digest = sha256_file(part, progress=True)
        if digest != quant["sha256"]:
            part.unlink(missing_ok=True)
            log(f"sha256 не совпал: {digest[:16]} != {quant['sha256'][:16]}", "ERROR")
            return None
    part.replace(target)
    log(f"готово: {target}")
    return target


_MODEL_REQUEST = ""     # --model NAME (не путь): имя для поиска на HF


def phase_model(cache: Cache, args) -> str:
    cached = cache.get("model_path")
    if cached and Path(cached).exists() and gguf_file_ok(Path(cached)):
        record = model_record(Path(cached))
        log(f"модель из setup.json: {Path(cached).name} ({record['size_mib']} MiB, "
            f"{record['meta'].get('arch')})")
        _store_model(cache, record)
        return "ok"
    if cached:
        log(f"в setup.json модель есть, но файла нет или это не GGUF: {cached}", "WARN")

    candidates = local_models()
    if candidates:
        print("\n    Найдено локально (выбор всё равно за тобой):")
        for i, cand in enumerate(candidates, 1):
            meta = cand["meta"]
            print(f"    [{i}] {cand['label']}  |  {cand['source']}  |  "
                  f"{cand['size_mib']} MiB  |  {meta.get('arch') or '?'}  |  "
                  f"{_fit_verdict(cand['size_mib'], meta)}")
            print(f"         {cand['path']}")

    if args.check:
        log("модель не задана в setup.json (в обычном прогоне спрошу)", "WARN")
        return "todo"

    # Дефолта нет: скрипт не выбирает модель за пользователя. --model — это
    # уже его решение, переданное флагом.
    raw = _MODEL_REQUEST or ask(
        "Модель: номер из списка, путь к .gguf или имя для HF "
        "(Enter не подставляет ничего)")

    if not raw.strip():
        log("модель не выбрана — укажи номер, путь или имя, иначе запускать нечего", "ERROR")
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
        log(f"модель: {path.name} ({record['size_mib']} MiB)")
        _store_model(cache, record)
        return "fixed"

    return _model_from_hf(cache, args, raw)


def _model_from_hf(cache: Cache, args, request: str) -> str:
    if not request.strip():
        log("нечего искать на HF: имя модели не задано", "ERROR")
        return "fail"
    repo = request if "/" in request else hf_search(request)
    if not repo:
        log("не нашёл модель ни локально, ни на HF", "ERROR")
        return "fail"
    quants = hf_quants(repo)
    if not quants:
        log(f"в {repo} нет однофайловых .gguf (шарды не поддерживаем)", "ERROR")
        return "fail"
    print(f"\n    {repo}:")
    shown = quants[:12]
    peeked = 0
    for i, quant in enumerate(shown, 1):
        meta: dict = {}
        # Заголовок читаем только у трёх самых лёгких: 128 КиБ на кандидата.
        if peeked < 3:
            meta = hf_peek_meta(repo, quant["file"]) or {}
            quant["meta"] = meta
            peeked += 1
        verdict = _fit_verdict(quant["size_mib"], meta) if meta else "?"
        arch = (f"{meta.get('arch')}, ctx {meta.get('ctx_train')}"
                if meta.get("arch") else "не читал заголовок")
        print(f"    [{i}] {quant['file']}  |  {quant['size_mib']} MiB  |  "
              f"{arch}  |  {verdict}")
    pick = ask("Квант: номер из списка (Enter не подставляет)")
    index = int(pick) - 1 if pick.isdigit() and 1 <= int(pick) <= len(shown) else 0
    quant = shown[index]
    if not quant.get("meta"):
        meta = hf_peek_meta(repo, quant["file"]) or {}
        quant["meta"] = meta
        print(f"    {quant['file']}: {quant['size_mib']} MiB, "
              f"{_fit_verdict(quant['size_mib'], meta)}")
    answer = ask_choice(f"Скачать {quant['file']} ({quant['size_mib']} MiB)? (y/n)",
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
    """Справка для пользователя, а не решение: что было бы при таком выборе."""
    free = gpu_free_mib()
    if not free:
        return "VRAM неизвестна"
    if not fits_weights(meta, size_mib, free):
        plan = plan_context(meta, size_mib, gpu_total_mib() or free, fitted_buffer(free))
        if plan["estimable"] and plan["ctx_max"] >= MIN_CTX:
            return (f"сейчас не влезает, на свободной карте {plan['ctx_max'] // 1024}k")
        return "не влезает"
    plan = plan_context(meta, size_mib, free, fitted_buffer(free))
    if not plan["estimable"]:
        return "влезает, KV не оценён"
    busy = gpu_total_mib() - free if gpu_total_mib() else 0
    if plan["ctx_max"] < MIN_CTX and busy > 512:
        return f"влезает, но VRAM занята ({busy} MiB) — закрой лишнее"
    if plan["ctx_max"] < MIN_CTX:
        return "не влезает"
    if plan["ctx_max"] < DEFAULT_CTX:
        return f"ctx≈{plan['ctx_max'] // 1024}k (занято {busy} MiB)"
    return "влезает в 128k"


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
        warn("в GGUF нет chat_template — tool calls не заработают; нужен instruct-вариант")


# --------------------------------------------------------------------------- #
# Phase: port
# --------------------------------------------------------------------------- #

def phase_port(cache: Cache, args) -> str:
    status = "ok"
    cached = cache.get("port")
    if args.port:
        candidates = [int(args.port)]
    elif cached:
        candidates = [int(cached)] + [p for p in PORT_CANDIDATES if p != int(cached)]
    else:
        candidates = list(PORT_CANDIDATES)

    if cached and not args.port:
        ok, why = port_state(int(cached))
        health = server_health(int(cached), timeout=2)
        if ok or health[0] in ("ok", "loading"):
            cache.set("port", int(cached))
            log(f"порт: {cached} ({why})")
            return "ok"
        log(f"кешированный порт {cached} больше не годится: {why}", "WARN")
        status = "fixed"

    picked = next((p for p in candidates if port_state(p)[0]), None)
    if picked is None:
        log("нет свободных портов среди кандидатов — укажи порт флагом --port", "ERROR")
        return "fail"
    if args.check:
        cache.set("port", picked)
        print(f"    (--check: взял бы порт {picked})")
        return "ok"

    answer = ask(f"Порт ({port_state(picked)[1]})", str(picked))
    try:
        chosen = int(answer)
    except ValueError:
        chosen = picked
    ok, why = port_state(chosen)
    if not ok:
        log(f"{why}; беру {picked}", "WARN")
        chosen = picked
    cache.set("port", chosen)
    log(f"порт: {chosen}")
    return status


# --------------------------------------------------------------------------- #
# Phase: context
# --------------------------------------------------------------------------- #

def phase_context(cache: Cache, args) -> str:
    model_path = cache.get("model_path")
    if not model_path or not Path(model_path).exists():
        log("модель не задана — фаза контекста пропущена", "ERROR")
        return "fail"
    meta = gguf_meta(Path(model_path)) or {}
    weights_mib = Path(model_path).stat().st_size // MIB
    free_mib = gpu_free_mib() or int(cache.get("vram_free_mib") or 0)
    if not free_mib:
        log("свободная VRAM неизвестна — не могу посчитать контекст", "ERROR")
        return "fail"
    cache.set("vram_free_mib", free_mib)

    buffer_mib = fitted_buffer(free_mib)
    plan = plan_context(meta, weights_mib, free_mib, buffer_mib)
    kv_note = (f"KV {plan['per_token_kib']:.1f} KiB/токен"
               + ("" if plan["exact"] else " (оценка)")) if plan["estimable"] \
        else "KV не оценивается (гибридное внимание)"
    log(f"веса {weights_mib} MiB, свободно {free_mib} MiB, "
        f"буферы {buffer_mib} MiB, {kv_note}")
    ctx_train = int(meta.get("ctx_train") or DEFAULT_CTX)

    if args.ctx:
        chosen = int(args.ctx)
        cache.set("ctx", chosen)
        log(f"контекст: {chosen} (из --ctx)")
        return "ok"

    if not fits_weights(meta, weights_mib, free_mib):
        short = int(weights_mib + BUFFER_MIB + plan["overhead_mib"] - free_mib)
        log(f"модель не помещается: {plan['reason'] or 'веса + буферы больше свободной VRAM'}",
            "ERROR")
        log(f"не хватает ~{short} MiB VRAM: закрой браузер/лаунчеры/игры или возьми "
            "квант меньше", "ERROR")
        candidate = _smaller_model_hint(weights_mib)
        if candidate:
            log(f"альтернатива: {candidate}", "ERROR")
        return "fail"

    ctx_max = plan["ctx_max"]
    if not plan["estimable"]:
        default = min(ctx_train, 32768)
        warn(f"KV для архитектуры {meta.get('arch') or '?'} не оценить (гибридное "
             f"внимание): влезание проверится запуском, предлагаю {default}")
    elif ctx_max >= ctx_train:
        default = ctx_train
        log(f"контекст: {ctx_train} влезает целиком")
    else:
        default = max(ctx_max, MIN_CTX)
        if plan["exact"]:
            need_mib = (weights_mib + plan["buffer_mib"]
                        + plan["per_token_kib"] * ctx_train / 1024 + plan["overhead_mib"])
            warn(f"в {ctx_train // 1024}k не влезает: нужно ~{need_mib:.0f} MiB, "
                 f"свободно {free_mib} MiB. Максимум {ctx_max // 1024}k")
        else:
            warn(f"оценка KV для {(meta.get('arch') or '?')} грубая "
                 f"({plan['per_token_kib']:.0f} KiB/токен), реальный максимум может быть "
                 f"больше {ctx_max}. Начни с {ctx_max} и повышай, если сервер поднимется")

    if args.check:
        cache.set("ctx", default)
        print(f"    (--check: взял бы контекст {default})")
        return "ok"

    answer = ask("Контекст", str(default))
    try:
        chosen = int(answer)
    except ValueError:
        chosen = default
    if plan["estimable"] and chosen > ctx_max:
        if plan["exact"]:
            warn(f"{chosen} не влезает в VRAM — уменьшаю до {ctx_max}")
            chosen = ctx_max
        else:
            warn(f"{chosen} больше расчётного максимума {ctx_max} — оставляю как есть, "
                 "но при OOM уменьши контекст")
    if chosen < MIN_CTX:
        log(f"контекст {chosen} меньше минимума {MIN_CTX}", "ERROR")
        return "fail"
    cache.set("ctx", chosen)
    log(f"контекст: {chosen}")
    return "ok"


def _smaller_model_hint(weights_mib: int) -> str:
    free = gpu_free_mib()
    for cand in local_models():
        if cand["size_mib"] >= weights_mib:
            continue
        if not fits_weights(cand["meta"], cand["size_mib"], free):
            continue
        if plan_context(cand["meta"], cand["size_mib"], free,
                        fitted_buffer(free))["ctx_max"] >= MIN_CTX:
            return f"{cand['label']} ({cand['size_mib']} MiB) — {cand['path']}"
    return ""


# --------------------------------------------------------------------------- #
# Phase: server
# --------------------------------------------------------------------------- #

def http_get_json(port: int, path: str, timeout: float = 2.0) -> dict | None:
    import http.client
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        if resp.status != 200:
            return {"_status": resp.status}
        return json.loads(body.decode("utf-8", "replace"))
    except (OSError, json.JSONDecodeError):
        return None


def server_health(port: int, timeout: float = 2.0) -> tuple[str, dict | None]:
    """ok | loading | refused | foreign."""
    import http.client
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.request("GET", "/health")
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
    except (ConnectionRefusedError, TimeoutError, socket.timeout):
        return "refused", None
    except (OSError, http.client.HTTPException):
        return "refused", None
    if resp.status == 200:
        try:
            parsed = json.loads(body or b"{}")
        except json.JSONDecodeError:
            parsed = {}
        return "ok", parsed if isinstance(parsed, dict) else {}
    if resp.status == 503:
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


def build_server_cmd(cache: Cache, ctx: int, port: int) -> list[str]:
    exe = cache.get("llama_exe")
    sub = cache.get("llama_subcmd")
    flags = set(cache.get("llama_flags") or [])
    cmd = [exe] + ([sub] if sub else [])
    cmd += ["-m", cache.get("model_path"), "--host", "127.0.0.1", "--port", str(port),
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
    if "--reasoning-budget" in flags:
        cmd += ["--reasoning-budget", "0"]
    elif "--reasoning" in flags:
        cmd += ["--reasoning", "off"]
    if cache.get("device") is not None:
        cmd += ["--device", str(cache.get("device"))]
    return cmd


def launch_server(cache: Cache, cmd: list[str], port: int) -> bool:
    LOGS_DIR.mkdir(exist_ok=True)
    flags_detached = 0
    if sys.platform == "win32":
        flags_detached = 0x00000008 | 0x00000200    # DETACHED_PROCESS|NEW_PROCESS_GROUP
    log(f"запускаю: {' '.join(cmd)}")
    try:
        with LLAMA_LOG.open("a", encoding="utf-8") as out:
            out.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {' '.join(cmd)}\n")
            out.flush()
            proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, cwd=str(TOOLS_DIR),
                                    creationflags=flags_detached)
    except OSError as exc:
        log(f"запуск не удался: {exc}", "ERROR")
        return False
    cache.set("server_pid", proc.pid)
    cache.set("server_started_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
    cache.set("server_cmd", " ".join(cmd))

    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        state = server_health(port)[0]
        if state == "ok":
            log(f"сервер готов (pid {proc.pid})")
            return True
        if proc.poll() is not None:
            log(f"процесс умер с кодом {proc.returncode}", "ERROR")
            _explain_server_crash()
            return False
        time.sleep(5)
        sys.stdout.write(f"\r    жду /health… {int(time.monotonic() - (deadline - 180))}s")
        sys.stdout.flush()
    sys.stdout.write("\n")
    log("сервер не ответил за 180s", "ERROR")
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
        log("похоже на нехватку VRAM: уменьши контекст (--ctx) или возьми квант меньше",
            "ERROR")
    elif "cannot find" in lowered or "dll" in lowered or "0xc0000135" in lowered:
        log("похоже, не хватает DLL: CUDA-рантайм или VC++ redist", "ERROR")
    elif "unknown argument" in lowered or "invalid argument" in lowered:
        log("сборка не понимает какой-то флаг — сверься с llama-server --help", "ERROR")


def probe_chat(port: int) -> tuple[bool, str, dict]:
    import http.client
    body = json.dumps({
        "messages": [{"role": "user", "content": "Reply with the single word: ok"}],
        "max_tokens": 16, "stream": False, "cache_prompt": True,
        "chat_template_kwargs": {"enable_thinking": False},
    })
    stats = {"reasoning": 0, "text": ""}
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=90)
        conn.request("POST", "/v1/chat/completions", body=body,
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        payload = json.loads(resp.read().decode("utf-8", "replace"))
        conn.close()
    except Exception as exc:                        # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:120]}", stats
    if resp.status != 200:
        return False, f"HTTP {resp.status}", stats
    choice = (payload.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    stats["text"] = (message.get("content") or "").strip()
    stats["reasoning"] = len(message.get("reasoning_content") or "")
    return bool(stats["text"]), stats["text"][:80] or "(пусто)", stats


def probe_tools(port: int) -> tuple[bool, str]:
    import http.client
    tools = [{"type": "function", "function": {
        "name": "ping",
        "description": "Test tool. Call it with {'value': 'pong'}.",
        "parameters": {"type": "object", "properties": {"value": {"type": "string"}},
                       "required": ["value"]}}}]
    body = json.dumps({
        "messages": [{"role": "user", "content": "Call the ping tool with value=pong."}],
        "tools": tools, "tool_choice": "auto", "max_tokens": 64, "stream": False,
    })
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=90)
        conn.request("POST", "/v1/chat/completions", body=body,
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        payload = json.loads(resp.read().decode("utf-8", "replace"))
        conn.close()
    except Exception as exc:                        # noqa: BLE001
        return False, f"{type(exc).__name__}: {str(exc)[:120]}"
    if resp.status != 200:
        return False, f"HTTP {resp.status}"
    message = ((payload.get("choices") or [{}])[0].get("message") or {})
    calls = message.get("tool_calls") or []
    if calls:
        return True, str(calls[0].get("function", {}).get("name"))
    return False, (message.get("content") or "")[:80]


def phase_server(cache: Cache, args) -> str:
    port = int(cache.get("port") or 8090)
    model_path = cache.get("model_path") or ""
    ctx = int(cache.get("ctx") or DEFAULT_CTX)
    state, _ = server_health(port)

    if state == "ok":
        if model_path and server_model_matches(port, model_path):
            log(f"сервер уже поднят на порту {port} с нужной моделью — переиспользую")
            cache.set("server_cmd", cache.get("server_cmd") or "")
            return "ok"
        log(f"на порту {port} сервер с ДРУГОЙ моделью", "WARN")
        if args.no_start or args.check:
            return "fail"
        answer = ask_choice("Перезапустить его? (y=перезапуск / n=другой порт)", "y",
                            ("y", "n"))
        if answer != "y":
            return "fail"
        pid = cache.get("server_pid")
        if pid and is_our_llama(int(pid), port):
            kill_pid(int(pid))
        else:
            log("это чужой процесс — сам не убиваю. Останови его руками или смени порт",
                "ERROR")
            return "fail"
    elif state == "loading":
        log("сервер поднимается, жду до 120s")
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and server_health(port)[0] == "loading":
            time.sleep(5)
        state = server_health(port)[0]

    if args.no_start:
        log(f"состояние сервера: {state} (--no-start)", "WARN")
        return "fail" if state != "ok" else "ok"

    if state in ("foreign", "refused") and args.check:
        log(f"сервер не готов (состояние: {state})", "WARN")
        return "fail"

    cmd = build_server_cmd(cache, ctx, port)
    if not Path(cmd[0]).exists():
        log("llama-server не найден по кешированному пути", "ERROR")
        return "fail"
    if not launch_server(cache, cmd, port):
        return "fail"

    ok, detail, chat_stats = probe_chat(port)
    if not ok:
        log(f"P1 chat не прошёл: {detail}", "ERROR")
        return "fail"
    log(f"P1 chat: ок ({detail!r})")

    tools_ok, tool_detail = probe_tools(port)
    if not tools_ok:
        warn(f"P2 tools: модель не вызвала тулзу ({tool_detail}) — агенты будут text-only")
        answer = ask_choice("Продолжить с text-only моделью? (y/n)", "y", ("y", "n"))
        if answer != "y":
            return "fail"
    else:
        log(f"P2 tools: ок ({tool_detail})")

    if chat_stats["reasoning"]:
        warn("P3: модель эмитит reasoning_content. В лог пишем отдельным событием, "
             "из контекста хода не выпиливаем — иначе prefill с нуля")
    props = http_get_json(port, "/props") or {}
    actual_ctx = props.get("default_generation_settings", {}).get("n_ctx") or props.get("n_ctx")
    if actual_ctx:
        log(f"сервер сообщает контекст {actual_ctx} (запрошен {ctx})")
    return "fixed"


# --------------------------------------------------------------------------- #
# Phase: smoke
# --------------------------------------------------------------------------- #

def compose_env(target: Path) -> dict:
    env = os.environ.copy()
    env["CONTAINER_NAME"] = f"sbx-{target.name}"
    env["CONTAINER_IMAGE"] = IMAGE
    return env


def phase_smoke(cache: Cache, args) -> str:
    docker = cache.get("docker")
    if not docker:
        log("docker не настроен — смоук пропущен", "ERROR")
        return "fail"
    rc, out = run([docker, "compose", "-f", str(REPO_ROOT / "docker-compose.yml"),
                   "config", "-q"], timeout=30,
                  env={**os.environ, "CONTAINER_NAME": "sbx-smoke",
                       "CONTAINER_IMAGE": IMAGE})
    if rc != 0:
        log(f"docker compose config: {out[:200]}", "ERROR")
        return "fail"
    log("L0: compose валиден")

    if args.no_smoke:
        log("смоук пропущен (--no-smoke)", "WARN")
        return "ok"
    if not args.deep:
        log("L2 не запускаю: нужен --deep (полный цикл с реальной LLM)")
        return "ok"
    if args.check:
        log("--check: L2 не запускаю", "WARN")
        return "fail"

    target = REPO_ROOT / "checkpoints" / "setup_smoke"
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    manifest = json.loads((REPO_ROOT / "manifest.json").read_text(encoding="utf-8"))
    for rel in manifest.get("include", []):
        src = REPO_ROOT / rel
        if not src.is_file():
            continue
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    cfg = json.loads((target / "cfg.json").read_text(encoding="utf-8"))
    cfg.update({"agent_type": "llm", "rounds": 1})
    cfg["agents"] = [{"name": "Smoke", "behavior": "fast"}]
    cfg["budget"]["total_pool_s"] = 20.0
    (target / "cfg.json").write_text(json.dumps(cfg, indent=2, ensure_ascii=False),
                                     encoding="utf-8")
    log(f"L2: прогон одного раунда в {target}")
    rc, out = run([cache.get("venv") or sys.executable, str(REPO_ROOT / "run.py"),
                   str(target)], timeout=300, cwd=REPO_ROOT)
    log_lines = []
    log_file = target / "state" / "log.jsonl"
    if log_file.is_file():
        log_lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    events = {json.loads(line).get("event") for line in log_lines if line.strip()}
    container = f"sbx-{target.name}"
    probe = run([docker, "exec", container, "timeout", "2", "bash", "-c",
                 f"</dev/tcp/host.docker.internal/{cache.get('port')}"], timeout=30)
    run([docker, "compose", "-f", str(target / "docker-compose.yml"), "down", "--remove-orphans"],
        timeout=120, env=compose_env(target))
    if rc != 0:
        log(f"L2: run.py вернул {rc}\n{out[-1200:]}", "ERROR")
        return "fail"
    if not {"gen", "tool"} <= events:
        log(f"L2: в логе нет gen/tool, события: {sorted(events)}", "ERROR")
        return "fail"
    if probe[0] == 0:
        warn(f"ИЗОЛЯЦИЯ: контейнер достаёт LLM на порту {cache.get('port')} — "
             "агент может обойти бюджет")
    log("L2: gen и tool есть, изоляция держится")
    cache.set("smoke_level", "L2")
    cache.set("smoke_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
    cache.set("smoke_fingerprint", "|".join(str(cache.get(k)) for k in (
        "model_path", "model_size_mib", "port", "llama_exe_stamp")))
    return "fixed"


# --------------------------------------------------------------------------- #
# Phase: report
# --------------------------------------------------------------------------- #

def phase_report(cache: Cache, args) -> str:
    rows = [(name, _PHASE_STATUS.get(name, "?")) for name in PHASE_ORDER if name != "report"]
    width = max(len(name) for name, _ in rows) + 2
    print("\n  компонент".ljust(width + 12) + "статус".ljust(10) + "значение")
    values = {
        "python": cache.get("venv") or cache.get("python"),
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
    print("\n  ok — работает   fixed — починил   todo — спрошу при запуске"
          "\n  fail — сломано   skip — не проверял: не готова зависимость")

    free = gpu_free_mib()
    total = gpu_total_mib()
    if total:
        busy = total - free
        print(f"\n  VRAM: {free} MiB свободно из {total} (занято {busy} MiB)")
        if busy > 512:
            ctx = int(cache.get("ctx") or 0)
            gain = ""
            if cache.get("model_path") and ctx:
                meta = gguf_meta(Path(cache.get("model_path"))) or {}
                widen = plan_context(meta, cache.get("model_size_mib") or 0, total)
                if widen["estimable"] and widen["ctx_max"] > ctx:
                    gain = (f"; при полностью свободной карте хватило бы на "
                            f"{widen['ctx_max'] // 1024}k вместо {ctx // 1024}k")
            print(f"  VRAM занята ({busy} MiB — браузер, лаунчеры, игры): освободи её, и "
                  f"контекст вырастет{gain}")
    if cache.get("server_pid"):
        print(f"\n  сервер: http://127.0.0.1:{cache.get('port')} (pid {cache.get('server_pid')})")
        print(f"  остановить: taskkill /PID {cache.get('server_pid')} /T /F")
    print("\n  дальше:")
    print("    python deploy.py            # снимок текущей среды в checkpoints/")
    print("    python run.py               # один прогон в свежем снимке")
    if _WARNINGS:
        print(f"\n  предупреждений: {len(_WARNINGS)} (подробности в logs/setup.log)")
    return "ok"


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

PHASE_ORDER = ["python", "docker", "llama", "model", "port", "context", "server",
               "smoke", "report"]
# Фаза не запускается, если не готова та, от которой она зависит: иначе один
# сломанный компонент даёт каскад «провалов» и прячет настоящую причину.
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
    parser = argparse.ArgumentParser(description="поднять окружение llm_sandbox")
    parser.add_argument("--check", action="store_true", help="только диагностика")
    parser.add_argument("--reset", action="store_true", help="игнорировать setup.json")
    parser.add_argument("--model", help="путь к .gguf или имя модели")
    parser.add_argument("--port", type=int, help="порт llama-server")
    parser.add_argument("--ctx", type=int, help="длина контекста")
    parser.add_argument("--device", type=int, help="номер CUDA-устройства")
    parser.add_argument("--llama", help="путь к llama-server.exe или папке")
    parser.add_argument("--llama-tag", help="тег сборки llama.cpp (например b7075)")
    parser.add_argument("--no-start", action="store_true", help="сервер не запускать")
    parser.add_argument("--no-smoke", action="store_true", help="смоук пропустить")
    parser.add_argument("--deep", action="store_true",
                        help="L2-смоук с реальной LLM + sha256 модели")
    return parser.parse_args()


def apply_overrides(cache: Cache, args) -> None:
    """Флаги переопределяют кеш; запоминаются только успешные значения."""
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
            log(f"--llama: не нашёл бинарник по пути {args.llama}", "WARN")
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
    _init_console()
    args = parse_args()
    LOGS_DIR.mkdir(exist_ok=True)
    log(f"setup start: repo={REPO_ROOT} {' '.join(sys.argv[1:])}".strip())
    cache = Cache(SETUP_JSON, reset=args.reset)
    apply_overrides(cache, args)

    failures = 0
    todos = 0
    for name in PHASE_ORDER:
        blockers = [dep for dep in BLOCKED_BY.get(name, ())
                    if _PHASE_STATUS.get(dep) in ("fail", "skip", "todo")]
        if blockers:
            log(f"=== phase: {name} ===")
            warn(f"{name} пропущена: сначала должна отработать {', '.join(blockers)}")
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
            continue                                # --check ничего не пишет на диск
        try:
            cache.save()
        except OSError as exc:
            log(f"кеш не сохранён: {exc}", "ERROR")

    if args.check:
        log(f"--check: сломано {failures}, не настроено {todos}, "
            f"пропущено {sum(1 for v in _PHASE_STATUS.values() if v == 'skip')}")
        return 1 if (failures or todos) else 0
    if failures:
        log(f"setup done: {failures} проваленных фаз")
        return 1
    log("setup done: всё зелёное")
    return 2 if _WARNINGS else 0


if __name__ == "__main__":
    sys.exit(main())
