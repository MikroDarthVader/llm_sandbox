"""Pure-function checks for setup.py. Runs without docker and without a server."""
import importlib.util
import json
import socket
import sys
import tempfile
from pathlib import Path
from unittest import mock

SETUP = Path(__file__).resolve().parent.parent / "setup.py"
spec = importlib.util.spec_from_file_location("setup_mod", SETUP)
setup = importlib.util.module_from_spec(spec)
sys.modules["setup_mod"] = setup
spec.loader.exec_module(setup)
setup._init_console()

failures = []


def check(name, condition, detail=""):
    status = "ok  " if condition else "FAIL"
    print(f"[{status}] {name}{(' - ' + str(detail)) if detail else ''}")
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
    check("gguf: chat_template present", bool(meta and meta["has_chat_template"]))
    template = setup.gguf_chat_template(GEMMA)
    check("gguf: the chat template body is readable",
          "<|tool_response>" in template and "<|turn>model" in template,
          len(template))
    patched, status = setup.patch_gemma4_template(template)
    check("template: the canonical Gemma 4 template is patched",
          status == "patched" and setup.GEMMA4_FIX_OLD not in patched
          and setup.GEMMA4_FIX_NEW in patched, status)
    check("template: the patch is idempotent",
          setup.patch_gemma4_template(patched)[1] == "already")
    weights = GEMMA.stat().st_size // setup.MIB
    plan = setup.plan_context(meta, weights, 6283)
    check("context: gemma4@5238MiB does not fit", plan["ctx_max"] < setup.MIN_CTX,
          f"ctx_max={plan['ctx_max']} reason={plan['reason'][:60]}")
    check("context: gemma4 ratio band covers 16 KiB/token",
      plan["per_token_lo_kib"] <= 16 <= plan["per_token_hi_kib"],
      (plan["per_token_lo_kib"], plan["per_token_hi_kib"]))
    plan2 = setup.plan_context(meta, 4362, 6283)
    check("context: Q4_0 4362MiB has a plausible safe context",
      4_000 <= plan2["ctx_safe"] <= 40_000,
      f"safe={plan2['ctx_safe']} max={plan2['ctx_max']}")
    plan3 = setup.plan_context(meta, 4362, 7900)
    check("context: Q4_0 on 7900MiB -> 128k?", plan3["ctx_max"] >= 126_976,
          f"ctx_max={plan3['ctx_max']}")
else:
    print("[skip] ollama gemma4 blob not found")

check("gguf: garbage file -> None",
      setup.gguf_meta(Path(setup.__file__)) is None)
check("template: an unknown template version is left alone",
      setup.patch_gemma4_template("plain text")[1] == "unexpected")

# --- ports --------------------------------------------------------------
# 8090 may be busy with a live llama-server: test a port the OS just handed
# out as free instead of a fixed one.
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
    probe.bind(("127.0.0.1", 0))
    free_port = probe.getsockname()[1]
ok, why = setup.port_state(free_port)
check(f"port: {free_port} is free", ok, why)
ok, why = setup.port_state(80)
check("port: 80 rejected", not ok, why)
ranges = setup.excluded_port_ranges()
check("port: netsh ranges parsed", isinstance(ranges, list), f"{len(ranges)} ranges")
if ranges:
    start, end = ranges[0]
    ok, why = setup.port_state(start)
    check("port: reserved port rejected", not ok, why)

# --- mirrors and releases ------------------------------------------------
cands = setup.url_candidates(setup.GH_API)
check("mirror: mirrors are added", any("gh-proxy" in c for c in cands), len(cands))
check("mirror: non-github URL is not mirrored",
      setup.url_candidates("https://huggingface.co/api/x") == ["https://huggingface.co/api/x"])

RELEASE = {"tag_name": "b7075", "assets": [
    {"name": "llama-b7075-bin-win-cpu-x64.zip"},
    {"name": "llama-b7075-bin-win-cuda-12.4-x64.zip"},
    {"name": "llama-b7075-bin-win-cuda-13.0-x64.zip"},
    {"name": "cudart-llama-bin-win-cuda-12.4-x64.zip"},
    {"name": "ggml-org-llama.cpp-b7075.tar.gz"},
]}
main, cudart, cuda = setup.pick_llama_assets(RELEASE, "b7075")
check("release: cuda 12.4 selected", main == "llama-b7075-bin-win-cuda-12.4-x64.zip", main)
check("release: cudart paired", cudart == "cudart-llama-bin-win-cuda-12.4-x64.zip", cudart)
check("release: cuda tag", cuda == "12.4", cuda)
main2, cudart2, cuda2 = setup.pick_llama_assets(None, "b7075")
check("release: no API -> pinned template",
      main2 == "llama-b7075-bin-win-cuda-12.4-x64.zip" and cudart2, f"{main2} / {cudart2}")

# --- help / server command ----------------------------------------------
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
    check(f"help: {wanted} found", wanted in flags)

cache = fake_cache(llama_exe=r"C:\llama\llama-server.exe", llama_subcmd=None,
                   model_path=r"C:\m\model.gguf", llama_flags=sorted(flags),
                   ram_total_mib=16384)
cmd = setup.build_server_cmd(cache, 32768, 8090)
joined = " ".join(cmd)
check("cmd: --jinja always", "--jinja" in joined)
check("cmd: context passed", "-c 32768" in joined or "--ctx-size 32768" in joined)
check("cmd: host 127.0.0.1", "--host 127.0.0.1" in joined)
check("cmd: cache-ram on 16 GB", "--cache-ram 2048" in joined)
check("cmd: reasoning muted", "--reasoning-budget 0" in joined)
check("cmd: -fa on", "-fa on" in joined)
check("cmd: -ngl 999", "-ngl 999" in joined)

template_cache = fake_cache(
    llama_exe="llama-server.exe", llama_subcmd=None, model_path="model.gguf",
    llama_flags=sorted(set(flags) | {"--chat-template-file"}),
    chat_template_path=r"C:\res\chat_templates\gemma4-x.jinja")
cmd_template = setup.build_server_cmd(template_cache, 4096, 8090)
check("cmd: the patched chat template is passed as a file",
      "--chat-template-file" in cmd_template
      and cmd_template[cmd_template.index("--chat-template-file") + 1]
      == r"C:\res\chat_templates\gemma4-x.jinja", cmd_template[-4:])

fixture = "header\n" + setup.GEMMA4_FIX_OLD + "\nfooter"
resources = Path(tempfile.mkdtemp(prefix="llmsbx-templates-"))
with mock.patch.object(setup, "RESOURCES_DIR", resources), \
        mock.patch.object(setup, "gguf_chat_template", return_value=fixture):
    template_cache = fake_cache(model_arch="gemma4", model_has_template=True,
                                model_path="model.gguf",
                                llama_flags=["--chat-template-file"])
    written = setup.prepare_gemma4_template(template_cache, mock.Mock(check=False))
    text = Path(written).read_text(encoding="utf-8") if written else ""
    check("template: gemma4 gets a patched template file",
          bool(written) and Path(written).is_file()
          and setup.GEMMA4_FIX_NEW in text
          and template_cache.get("chat_template_path") == written, written)
    check("template: the patch file lives under resources/chat_templates",
          (resources / "chat_templates").is_dir(), resources)
    checking_cache = fake_cache(model_arch="gemma4", model_has_template=True,
                                model_path="model.gguf",
                                llama_flags=["--chat-template-file"])
    result = setup.prepare_gemma4_template(checking_cache, mock.Mock(check=True))
    check("template: --check writes nothing",
          result is None and checking_cache.get("chat_template_path") is None)
with mock.patch.object(setup, "RESOURCES_DIR", resources), \
        mock.patch.object(setup, "gguf_chat_template", return_value="plain text"):
    unknown_cache = fake_cache(model_arch="gemma4", model_has_template=True,
                               model_path="model.gguf",
                               llama_flags=["--chat-template-file"])
    result = setup.prepare_gemma4_template(unknown_cache, mock.Mock(check=False))
    check("template: an unexpected template version is not patched",
          result is None and unknown_cache.get("chat_template_path") is None)
check("template: another architecture gets no fix",
      setup.prepare_gemma4_template(
          fake_cache(model_arch="qwen3", model_has_template=True,
                     llama_flags=["--chat-template-file"]),
          mock.Mock(check=False)) is None)
check("template: a build without --chat-template-file gets no fix",
      setup.prepare_gemma4_template(
          fake_cache(model_arch="gemma4", model_has_template=True,
                     llama_flags=[]),
          mock.Mock(check=False)) is None)

poor_flags = {"-c", "-np", "--host", "--port"}
cache2 = fake_cache(llama_exe="x", llama_subcmd=None, model_path="m",
                    llama_flags=sorted(poor_flags), ram_total_mib=16384)
cmd2 = setup.build_server_cmd(cache2, 8192, 8090)
joined2 = " ".join(cmd2)
check("cmd: no --no-mmproj in build -> not added", "--no-mmproj" not in joined2)
check("cmd: no -fa in build -> not added", "-fa" not in joined2)
check("cmd: no --cache-ram in build -> not added", "--cache-ram" not in joined2)
check("flags: no --jinja -> fail", setup.llama_flags_ok(
    ["x"], {"-c", "--host", "--port"}, fake_cache()) is False)

# --- misc ---------------------------------------------------------------
check("path: slash normalisation",
      setup._norm_path(r"C:\Mod els\a.gguf") == setup._norm_path("c:/mod els/a.gguf"))
check("ram: detected", setup.ram_total_mib() > 0, setup.ram_total_mib())
check("gpu: free VRAM", setup.gpu_free_mib() > 0, setup.gpu_free_mib())

# --- release selection ----------------------------------------------------
NIGHTLY = {"tag_name": "v1.1.0", "assets": [{"name": "nightly-tag.txt"}]}
GOOD = {"tag_name": "b12939", "assets": [
    {"name": "llama-b12939-bin-win-cuda-12.4-x64.zip"},
    {"name": "llama-b12939-bin-win-cuda-13.5-x64.zip"},
    {"name": "cudart-llama-bin-win-cuda-12.4-x64.zip"},
]}


def fake_json(url, timeout=20):
    if url == setup.GH_API:
        return NIGHTLY
    if "per_page" in url:
        return [GOOD, NIGHTLY]
    return None


with mock.patch.object(setup, "http_json", side_effect=fake_json):
    release = setup.llama_release()
check("release: nightly 'latest' is skipped for a build with binaries",
      bool(release) and release.get("tag_name") == "b12939",
      release and release.get("tag_name"))

main_name, cudart_name, cuda = setup.pick_llama_assets(GOOD, "b12939", "12.6")
check("release: driver 12.6 picks cu12.4, not cu13.5", cuda == "12.4", cuda)
check("release: cudart matches the main build",
      cudart_name == "cudart-llama-bin-win-cuda-12.4-x64.zip", cudart_name)
templated = setup.pick_llama_assets(None, "b7075", "12.6")[0]
check("release: template respects the driver (cu12.4, not cu12.6)",
      "cuda-12.4" in templated, templated)

# --- KV estimation: universal per-layer range ---------------------------
GEMMA_META = {"arch": "gemma4", "block_count": 42, "head_count_kv": 2,
              "key_length": 512, "value_length": 512, "sliding_window": 512,
              "key_length_swa": 256, "value_length_swa": 256,
              "swa_pattern": [True] * 36 + [False] * 6, "shared_kv_layers": 18}
profile = setup.kv_profile(GEMMA_META)
check("kv: profile is a range, low <= high",
      profile["ok"] and profile["per_token_lo"] <= profile["per_token_hi"],
      (profile.get("per_token_lo"), profile.get("per_token_hi")))
check("kv: windowed layers contribute a fixed overhead",
      profile["overhead_mib"] > 0, profile["overhead_mib"])
check("kv: assumptions are reported", bool(profile["assumptions"]),
      profile["assumptions"])

HYBRID = {"arch": "qwen35", "block_count": 32,
          "head_count_kv_layers": [0, 0, 0, 4] * 8,
          "key_length": 256, "value_length": 256}
profile = setup.kv_profile(HYBRID)
check("kv: only layers with KV heads are counted",
      profile["ok"]
      and profile["per_token_hi"] == 8 * 2 * 4 * (256 + 256) * 2
      and profile["per_token_lo"] == profile["per_token_hi"],
      (profile["per_token_lo"], profile["per_token_hi"]))
check("kv: hybrid estimate yields a positive context",
      setup.plan_context(HYBRID, 1048, 7000)["ctx_max"] >= setup.MIN_CTX)
_plan = setup.plan_context(HYBRID, 1048, 7000)
check("kv: plan exposes overhead for the no-fit hint",
      "overhead_mib" in _plan and _plan["overhead_mib"] >= 0,
      _plan.get("overhead_mib"))

check("kv: missing fields are not estimated",
      setup.kv_profile({"arch": "x"})["ok"] is False)

# --- context presets -----------------------------------------------------
presets = setup.ctx_presets(36864)
check("ctx presets: fit inside the range and end with its maximum",
      presets[-1] == 36864 and all(p <= 36864 for p in presets), presets)
check("ctx presets: never empty, even for a tiny range",
      setup.ctx_presets(0) == [setup.MIN_CTX], setup.ctx_presets(0))
check("ctx parse: shorthand and rounding",
      setup.parse_ctx("20k", 4096) == 20480
      and setup.parse_ctx("31744", 4096) == 31744
      and setup.parse_ctx("32000", 4096) == 31744
      and setup.parse_ctx("junk", 4096) == 4096)

# --- api key, masking and the isolation probes --------------------------
bom_cache = Path(tempfile.mkdtemp(prefix="llmsbx-cache-")) / "setup.json"
bom_cache.write_text("\ufeff" + json.dumps({"port": 8090, "api_key": "tok",
                                             "_version": setup.CACHE_VERSION}),
                     encoding="utf-8")
check("cache: a UTF-8 BOM in setup.json is tolerated",
      setup.Cache(bom_cache).get("api_key") == "tok")

cmd = setup.build_server_cmd(fake_cache(llama_exe="llama-server.exe",
                                        llama_flags=["--api-key"], api_key="tok",
                                        model_path="model.gguf"), 4096, 8090)
check("api key: the server command carries the token",
      cmd[-2:] == ["--api-key", "tok"], cmd[-3:])
check("api key: the printed command hides the token",
      "tok" not in setup.mask_cmd(cmd) and "***" in setup.mask_cmd(cmd))
check("api key: a stored command line is masked",
      setup.mask_server_cmd("llama --api-key tok --port 8090", "tok")
      == "llama --api-key *** --port 8090")

with mock.patch.object(setup, "_http_json",
                       side_effect=[(401, None, ""), (200, {}, "")]):
    check("auth: a keyed server is detected", setup.server_auth_state(8090)[0] == "keyed")
with mock.patch.object(setup, "_http_json", return_value=(200, {}, "")):
    check("auth: an open server is reported", setup.server_auth_state(8090)[0] == "open")
with mock.patch.object(setup, "_http_json", return_value=(0, None, "refused")):
    check("auth: an unreachable server is unknown",
          setup.server_auth_state(8090)[0] == "unknown")
with mock.patch.object(setup, "_http_json",
                       side_effect=[(401, None, ""), (401, None, "")]):
    check("auth: a wrong stored token is reported",
          setup.server_auth_state(8090)[0] == "wrong-key")

with mock.patch.object(setup, "run", return_value=(0, "HTTP/1.0 200 OK")):
    check("isolation: a 2xx from the container is reachable",
          setup.probe_container_llm("docker", "c", 8090)[0] == "reachable")
with mock.patch.object(setup, "run", return_value=(0, "HTTP/1.0 401 Unauthorized")):
    check("isolation: a 401 from the container is blocked",
          setup.probe_container_llm("docker", "c", 8090)[0] == "blocked")
with mock.patch.object(setup, "run", return_value=(3, "")):
    check("isolation: no TCP route is blocked",
          setup.probe_container_llm("docker", "c", 8090)[0] == "blocked")
with mock.patch.object(setup, "run", return_value=(1, "docker exec failed")):
    check("isolation: a docker error is unknown, not blocked",
          setup.probe_container_llm("docker", "c", 8090)[0] == "unknown")

with mock.patch.object(sys, "argv", ["setup.py", "--smoke"]):
    check("cli: --smoke is accepted", setup.parse_args().smoke is True)

with mock.patch.object(setup, "proc_image", return_value="llama.exe"), \
        mock.patch.object(setup, "proc_cmdline",
                          return_value="llama.exe serve --port 18090"):
    check("process: port 8090 does not match 18090 in a command line",
          not setup.is_our_llama(1234, 8090))
with mock.patch.object(setup, "proc_image", return_value="llama.exe"), \
        mock.patch.object(setup, "proc_cmdline",
                          return_value="llama.exe serve --port 8090"):
    check("process: an exact port token still identifies our server",
          setup.is_our_llama(1234, 8090))

with mock.patch.object(setup, "run", return_value=(1, "Access is denied.")):
    check("venv: a Docker pipe denial is conclusive",
          "Docker named pipe" in setup._venv_docker_problem(Path("python.exe"),
                                                           fake_cache(docker=sys.executable)))
with mock.patch.object(setup, "run", return_value=(0, "5.1.3")):
    check("venv: a reachable Docker daemon is fine",
          setup._venv_docker_problem(Path("python.exe"),
                                     fake_cache(docker=sys.executable)) == "")

# --- phase_server reuses a verified keyed server ------------------------
server_cache = fake_cache(port=8090, model_path="model.gguf", ctx=4096,
                          api_key="tok", llama_flags=["--api-key"])
with mock.patch.object(setup, "server_health", return_value=("ok", {})), \
        mock.patch.object(setup, "server_model_matches", return_value=True), \
        mock.patch.object(setup, "server_auth_state",
                          return_value=("keyed", "")):
    status = setup.phase_server(server_cache,
                                mock.Mock(no_start=False, check=False))
check("server: a keyed server with the right model is reused",
      status == "ok" and server_cache.get("api_auth") == "keyed",
      (status, server_cache.get("api_auth")))

stale_cache = fake_cache(port=8090, model_path="model.gguf", ctx=4096,
                         api_key="tok", llama_exe=sys.executable,
                         llama_flags=["--api-key", "--chat-template-file"],
                         server_cmd="llama-server -m model.gguf --jinja",
                         chat_template_path=r"C:\res\gemma4-x.jinja")
with mock.patch.object(setup, "server_health", return_value=("ok", {})), \
        mock.patch.object(setup, "server_model_matches", return_value=True), \
        mock.patch.object(setup, "server_auth_state",
                          return_value=("keyed", "")), \
        mock.patch.object(setup, "_stop_our_server", return_value=True) as stopped, \
        mock.patch.object(setup, "launch_server", return_value=True) as launched, \
        mock.patch.object(setup, "http_get_json", return_value={}):
    status = setup.phase_server(stale_cache, mock.Mock(no_start=False, check=False))
check("server: a running server without the Gemma 4 fix is restarted",
      status == "fixed" and stopped.call_count == 1 and launched.call_count == 1
      and "--chat-template-file" in launched.call_args.args[1],
      (status, stopped.call_count, launched.call_count))

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all checks passed")
