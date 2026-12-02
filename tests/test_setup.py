"""Проверки чистых функций setup.py. Запускается без docker и без сервера."""
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

SETUP = Path(__file__).resolve().parent.parent / "setup.py"
spec = importlib.util.spec_from_file_location("setup_mod", SETUP)
setup = importlib.util.module_from_spec(spec)
sys.modules["setup_mod"] = setup
spec.loader.exec_module(setup)
setup._init_console()

failures = []


def check(name, condition, detail=""):
    status = "ok  " if condition else "FAIL"
    print(f"[{status}] {name}{(' — ' + str(detail)) if detail else ''}")
    if not condition:
        failures.append(name)


def fake_cache(**values):
    cache = setup.Cache(Path(tempfile.gettempdir()) / "setup_test_cache.json", reset=True)
    for key, value in values.items():
        cache.set(key, value)
    return cache


# --- GGUF ---------------------------------------------------------------
GEMMA = Path.home() / (".ollama/models/blobs/"
                       "sha256-370c2879f17648d337b0ab4e208fdce348e24d1060064e93d7645daafd56d39c")
if GEMMA.is_file():
    meta = setup.gguf_meta(GEMMA)
    check("gguf: arch=gemma4", meta and meta["arch"] == "gemma4", meta and meta["arch"])
    check("gguf: ctx_train=131072", meta and meta["ctx_train"] == 131072,
          meta and meta["ctx_train"])
    check("gguf: block_count=42", meta and meta["block_count"] == 42,
          meta and meta["block_count"])
    check("gguf: есть chat_template", bool(meta and meta["has_chat_template"]))
    weights = GEMMA.stat().st_size // setup.MIB
    plan = setup.plan_context(meta, weights, 6283)
    check("context: gemma4@5238MiB не влезает", plan["ctx_max"] < setup.MIN_CTX,
          f"ctx_max={plan['ctx_max']} reason={plan['reason'][:60]}")
    check("context: gemma4 KV = 16 KiB/токен", abs(plan["per_token_kib"] - 16) < 0.01,
          plan["per_token_kib"])
    plan2 = setup.plan_context(meta, 4362, 6283)
    check("context: Q4_0 4362MiB влезает (36-40k)",
          36_000 <= plan2["ctx_max"] <= 40_000, f"ctx_max={plan2['ctx_max']}")
    plan3 = setup.plan_context(meta, 4362, 7900)
    check("context: Q4_0 на 7900MiB — 128k?", plan3["ctx_max"] >= 126_976,
          f"ctx_max={plan3['ctx_max']}")
else:
    print("[skip] ollama gemma4 blob не найден")

check("gguf: мусорный файл -> None",
      setup.gguf_meta(Path(setup.__file__)) is None)

# --- порты --------------------------------------------------------------
ok, why = setup.port_state(8090)
check("port: 8090 свободен", ok, why)
ok, why = setup.port_state(80)
check("port: 80 отвергнут", not ok, why)
ranges = setup.excluded_port_ranges()
check("port: netsh-диапазоны прочитаны", isinstance(ranges, list), f"{len(ranges)} шт")
if ranges:
    start, end = ranges[0]
    ok, why = setup.port_state(start)
    check("port: зарезервированный порт отвергнут", not ok, why)

# --- зеркала и релизы ---------------------------------------------------
cands = setup.url_candidates(setup.GH_API)
check("mirror: зеркала подставлены", any("gh-proxy" in c for c in cands), len(cands))
check("mirror: не-github URL не зеркалится",
      setup.url_candidates("https://huggingface.co/api/x") == ["https://huggingface.co/api/x"])

RELEASE = {"tag_name": "b7075", "assets": [
    {"name": "llama-b7075-bin-win-cpu-x64.zip"},
    {"name": "llama-b7075-bin-win-cuda-12.4-x64.zip"},
    {"name": "llama-b7075-bin-win-cuda-13.0-x64.zip"},
    {"name": "cudart-llama-bin-win-cuda-12.4-x64.zip"},
    {"name": "ggml-org-llama.cpp-b7075.tar.gz"},
]}
main, cudart, cuda = setup.pick_llama_assets(RELEASE, "b7075")
check("release: выбрана cuda 12.4", main == "llama-b7075-bin-win-cuda-12.4-x64.zip", main)
check("release: cudart подобран", cudart == "cudart-llama-bin-win-cuda-12.4-x64.zip", cudart)
check("release: cuda-тег", cuda == "12.4", cuda)
main2, cudart2, cuda2 = setup.pick_llama_assets(None, "b7075")
check("release: без API — закреплённый шаблон",
      main2 == "llama-b7075-bin-win-cuda-12.4-x64.zip" and cudart2, f"{main2} / {cudart2}")

# --- help / команда сервера ---------------------------------------------
HELP = """usage: llama-server [options]

  -m, --model PATH              model path
  -c, --ctx-size N              context size (default: 4096)
  -fa, --flash-attn             enable flash attention
  -np, --parallel N             number of slots
  --jinja                       use jinja template
  --no-mmproj                   disable mmproj
  --cache-ram N                 host cache
  --reasoning-budget N          thinking budget
  -ngl N                        layers on GPU
  --host HOST --port PORT
"""
flags = setup.parse_help_flags(HELP)
for wanted in ("--jinja", "-fa", "-c", "-np", "--no-mmproj", "--cache-ram",
               "--reasoning-budget", "-ngl", "--host", "--port"):
    check(f"help: найден {wanted}", wanted in flags)

cache = fake_cache(llama_exe=r"C:\llama\llama-server.exe", llama_subcmd=None,
                   model_path=r"C:\m\model.gguf", llama_flags=sorted(flags),
                   ram_total_mib=16384)
cmd = setup.build_server_cmd(cache, 32768, 8090)
joined = " ".join(cmd)
check("cmd: --jinja всегда", "--jinja" in joined)
check("cmd: контекст передан", "-c 32768" in joined or "--ctx-size 32768" in joined)
check("cmd: host 127.0.0.1", "--host 127.0.0.1" in joined)
check("cmd: cache-ram на 16 ГБ", "--cache-ram 2048" in joined)
check("cmd: reasoning заглушён", "--reasoning-budget 0" in joined)
check("cmd: -fa on", "-fa on" in joined)
check("cmd: -ngl 999", "-ngl 999" in joined)

poor_flags = {"-c", "-np", "--host", "--port"}
cache2 = fake_cache(llama_exe="x", llama_subcmd=None, model_path="m",
                    llama_flags=sorted(poor_flags), ram_total_mib=16384)
cmd2 = setup.build_server_cmd(cache2, 8192, 8090)
joined2 = " ".join(cmd2)
check("cmd: без --no-mmproj в сборке — не добавляем", "--no-mmproj" not in joined2)
check("cmd: без -fa в сборке — не добавляем", "-fa" not in joined2)
check("cmd: без --cache-ram в сборке — не добавляем", "--cache-ram" not in joined2)
check("flags: нет --jinja -> провал", setup.llama_flags_ok(["x"], {"-c", "--host", "--port"},
                                                            fake_cache()) is False)

# --- прочее -------------------------------------------------------------
check("path: нормализация слэшей",
      setup._norm_path(r"C:\Mod els\a.gguf") == setup._norm_path("c:/mod els/a.gguf"))
check("ram: определён", setup.ram_total_mib() > 0, setup.ram_total_mib())
check("gpu: свободная VRAM", setup.gpu_free_mib() > 0, setup.gpu_free_mib())

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)} -> {failures}")
    sys.exit(1)
print("все проверки прошли")
