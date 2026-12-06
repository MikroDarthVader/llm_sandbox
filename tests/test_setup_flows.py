"""Behavioural checks for setup.py: branches that need no Docker, GPU or network.

This covers what tests/test_setup.py (pure functions) does not: dialogues,
flags, server reuse, failure paths and phase order.

    python tests/test_setup_flows.py
"""
import contextlib
import importlib.util
import io
import os
import sys
from pathlib import Path
from unittest import mock

SETUP = Path(__file__).resolve().parent.parent / "setup.py"
spec = importlib.util.spec_from_file_location("setup_flows_mod", SETUP)
setup = importlib.util.module_from_spec(spec)
sys.modules["setup_flows_mod"] = setup
spec.loader.exec_module(setup)
setup._init_console()

# A work directory inside the repository, not in %TEMP%: mkdtemp creates a
# directory whose DACL only lists the user, and the sandbox token is denied.
WORK = Path(__file__).resolve().parent / ".work" / str(os.getpid())
WORK.mkdir(parents=True, exist_ok=True)
_seq = 0


def workdir() -> Path:
    global _seq
    _seq += 1
    path = WORK / f"case{_seq}"
    path.mkdir(exist_ok=True)
    return path


# All logs go to a temporary directory so the tests do not write logs/setup.log.
TEST_LOGS = workdir() / "logs"
TEST_LOGS.mkdir()
setup.LOGS_DIR = TEST_LOGS
setup.SETUP_LOG = TEST_LOGS / "setup.log"

failures = []


def check(name, condition, detail=""):
    print(f"[{'ok  ' if condition else 'FAIL'}] {name}"
          f"{(' - ' + str(detail)) if detail else ''}")
    if not condition:
        failures.append(name)


def fresh_cache(**values):
    path = workdir() / "setup.json"
    cache = setup.Cache(path, reset=True)
    for key, value in values.items():
        cache.set(key, value)
    return cache


def fake_model() -> Path:
    path = workdir() / "model.gguf"
    path.write_bytes(b"GGUF" + b"\0" * 2048)
    return path


# --- dialogues -----------------------------------------------------------
with mock.patch("builtins.input", return_value=""):
    check("ask: empty input takes the default", setup.ask("Port", "8090") == "8090")

with mock.patch("builtins.input", side_effect=["", "", "8091"]):
    check("ask: retries until an answer", setup.ask("Port") == "8091")

with mock.patch("builtins.input", side_effect=["", "", ""]):
    check("ask: three empties without a default -> refuse", setup.ask("Port") == "")

with mock.patch("builtins.input", side_effect=EOFError):
    try:
        setup.ask("Port")
        code = None
    except SystemExit as exc:
        code = exc.code
    check("ask: EOF -> exit 130", code == 130)

with mock.patch("builtins.input", side_effect=["no", "y"]):
    check("ask_choice: retries", setup.ask_choice("?", "n", ("y", "n")) == "y")

# --- port: flags and server reuse ---------------------------------------
cache = fresh_cache()
with mock.patch.object(setup, "port_state", return_value=(True, "free")), \
        mock.patch.object(setup, "ask",
                          side_effect=AssertionError("must not ask")):
    status = setup.phase_port(cache, mock.Mock(port=9000, check=False))
check("port: --port asks no question", status == "ok" and cache.get("port") == 9000)

cache = fresh_cache()
with mock.patch.object(setup, "port_state", return_value=(False, "busy")):
    status = setup.phase_port(cache, mock.Mock(port=9000, check=False))
check("port: busy --port -> fail", status == "fail")

cache = fresh_cache(model_path=r"D:\m\model.gguf")
with mock.patch.object(setup, "server_health",
                       side_effect=lambda p, timeout=2: (
                           "ok" if p == 8090 else "refused", {})), \
        mock.patch.object(setup, "server_model_matches", return_value=True), \
        mock.patch.object(setup, "ask",
                          side_effect=AssertionError("must not ask")):
    status = setup.phase_port(cache, mock.Mock(port=None, check=False))
check("port: first run reuses a live server",
      status == "fixed" and cache.get("port") == 8090)

cache = fresh_cache()
asked = {}
with mock.patch.object(setup, "port_state", return_value=(True, "free")), \
        mock.patch.object(setup, "ask", side_effect=lambda prompt, default=None, **_: (
            asked.update(prompt=prompt, default=default) or "8091")):
    status = setup.phase_port(cache, mock.Mock(port=None, check=False))
check("port: first run asks with a default",
      status == "ok" and asked.get("default") == "8090" and cache.get("port") == 8091)

# --- model: first run ----------------------------------------------------
cache = fresh_cache()
with mock.patch.object(setup, "local_models", return_value=[]), \
        mock.patch.object(setup, "_MODEL_REQUEST", ""), \
        mock.patch.object(setup, "ask", return_value=""):
    status = setup.phase_model(cache, mock.Mock(check=False))
check("model: empty answer -> fail", status == "fail" and not cache.get("model_path"))

cache = fresh_cache()
model = fake_model()
with mock.patch.object(setup, "local_models", return_value=[]), \
        mock.patch.object(setup, "_MODEL_REQUEST", ""), \
        mock.patch.object(setup, "ask", return_value=str(model)):
    status = setup.phase_model(cache, mock.Mock(check=False))
check("model: path accepted", status == "ok" and cache.get("model_path") == str(model))

# --- context: confirmation and reuse ------------------------------------
cache = fresh_cache(model_path=str(model))
asked = {}
with mock.patch.object(setup, "gguf_meta", return_value={}), \
        mock.patch.object(setup, "gpu_free_mib", return_value=7900), \
        mock.patch.object(setup, "gpu_total_mib", return_value=8188), \
        mock.patch.object(setup, "ask", side_effect=lambda prompt, default=None, **_: (
            asked.update(default=default) or "16384")):
    status = setup.phase_context(cache, mock.Mock(ctx=None, check=False))
check("context: first run offers a default and accepts less",
      status == "ok" and asked.get("default") == "32768" and cache.get("ctx") == 16384)

cache = fresh_cache(model_path=str(model), port=8090)
with mock.patch.object(setup, "server_health", return_value=("ok", {})), \
        mock.patch.object(setup, "server_model_matches", return_value=True), \
        mock.patch.object(setup, "http_get_json",
                          return_value={"default_generation_settings": {"n_ctx": 43008}}), \
        mock.patch.object(setup, "ask",
                          side_effect=AssertionError("must not ask")):
    status = setup.phase_context(cache, mock.Mock(ctx=None, check=False))
check("context: reuses the live server context",
      status == "ok" and cache.get("ctx") == 43008)

# --- docker: diagnosis and install --------------------------------------
with mock.patch.object(setup, "run", return_value=(0, "27.0.1")):
    check("docker_state: up", setup.docker_state("docker.exe")[0] == "up")
with mock.patch.object(setup, "run", return_value=(1, "permission denied while "
                                                         "trying to connect to the "
                                                         "docker API")):
    check("docker_state: denied", setup.docker_state("docker.exe")[0] == "denied")
with mock.patch.object(setup, "run", return_value=(1, "error during connect")):
    check("docker_state: down", setup.docker_state("docker.exe")[0] == "down")

cache = fresh_cache(docker=r"C:\Program Files\Docker\Docker\resources\bin\docker.exe")
with mock.patch.object(setup, "docker_state",
                       return_value=("denied", "permission denied")), \
        mock.patch.object(setup, "start_docker_desktop",
                          side_effect=AssertionError("must not start")):
    status = setup.phase_docker(cache, mock.Mock(check=False))
check("docker: denied -> fail without autostart", status == "fail")

cache = fresh_cache()
with mock.patch.object(setup, "which_exe", return_value="winget"), \
        mock.patch.object(setup, "ask_choice", return_value="y"), \
        mock.patch.object(setup, "run", return_value=(0, "")), \
        mock.patch.object(setup, "find_docker", return_value=r"C:\docker.exe"):
    found = setup.install_docker_desktop()
check("docker: winget install on consent",
      bool(found) and str(found).lower().endswith("docker.exe"), found)

# --- process ownership ---------------------------------------------------
with mock.patch.object(setup, "proc_image", return_value="llama-server.exe"), \
        mock.patch.object(setup, "proc_cmdline", return_value=""):
    check("ownership: unreadable cmdline is not ours",
          setup.is_our_llama(1234, 8090) is False)
with mock.patch.object(setup, "proc_image", return_value="llama-server.exe"), \
        mock.patch.object(setup, "proc_cmdline", return_value="llama-server --port 8090"):
    check("ownership: matching port is ours", setup.is_our_llama(1234, 8090) is True)
with mock.patch.object(setup, "proc_image", return_value="llama-server.exe"), \
        mock.patch.object(setup, "proc_cmdline", return_value="llama-server --port 8091"):
    check("ownership: another port is not ours", setup.is_our_llama(1234, 8090) is False)
with mock.patch.object(setup, "proc_image", return_value="python.exe"), \
        mock.patch.object(setup, "proc_cmdline", return_value="--port 8090"):
    check("ownership: non-llama image is not ours", setup.is_our_llama(1234, 8090) is False)

# --- --check must not mutate or launch -----------------------------------
venv_dir = workdir() / "venv"
venv_dir.mkdir()
broken_venv_python = venv_dir / "Scripts" / "python.exe"
broken_venv_python.parent.mkdir()
broken_venv_python.write_bytes(b"")


def python_ok(exe):
    return (True, sys.executable) if str(exe) == sys.executable else (False, "broken")


cache = fresh_cache(python=sys.executable)
with mock.patch.object(setup, "venv_python_path", return_value=broken_venv_python), \
        mock.patch.object(setup, "VENV_DIR", venv_dir), \
        mock.patch.object(setup, "_python_ok", side_effect=python_ok):
    status = setup.phase_python(cache, mock.Mock(check=True))
check("python --check: broken venv is not deleted",
      status == "todo" and venv_dir.exists(), status)

cache = fresh_cache(port=8090, model_path=str(model), ctx=16384)
with mock.patch.object(setup, "server_health", return_value=("refused", {})), \
        mock.patch.object(setup, "launch_server",
                          side_effect=AssertionError("must not launch")):
    status = setup.phase_server(cache, mock.Mock(check=True, no_start=False))
check("server --check: never launches", status == "fail", status)

health_calls = {"n": 0}


def health_after_loading(port, timeout=2.0):
    health_calls["n"] += 1
    return ("loading", {}) if health_calls["n"] == 1 else ("ok", {})


cache = fresh_cache(port=8090, model_path=str(model), ctx=16384)
with mock.patch.object(setup, "server_health", side_effect=health_after_loading), \
        mock.patch.object(setup, "server_model_matches", return_value=True), \
        mock.patch.object(setup, "launch_server",
                          side_effect=AssertionError("must not launch")):
    status = setup.phase_server(cache, mock.Mock(check=False, no_start=False))
check("server: loading -> ok is reused, not duplicated", status == "ok", status)

# --- flags outrank a warm cache ------------------------------------------
warm_model = fake_model()
cache = fresh_cache(model_path=str(warm_model))
with mock.patch.object(setup, "_MODEL_REQUEST", "org/repo"), \
        mock.patch.object(setup, "local_models", return_value=[]), \
        mock.patch.object(setup, "_model_from_hf", return_value="fixed") as from_hf, \
        mock.patch.object(setup, "ask",
                          side_effect=AssertionError("must not ask")):
    status = setup.phase_model(cache, mock.Mock(check=False))
check("model: --model NAME outranks the warm cache",
      status == "fixed" and from_hf.call_args is not None
      and from_hf.call_args.args[2] == "org/repo", from_hf.call_args)

# --- context: the model-does-not-fit branch must not crash ---------------
CTX_META = {"arch": "gemma4", "ctx_train": 131072, "block_count": 42,
            "head_count_kv": 2, "key_length": 512, "value_length": 512,
            "sliding_window": 512, "swa_pattern": [True] * 36 + [False] * 6,
            "shared_kv_layers": 18}
cache = fresh_cache(model_path=str(fake_model()))
with mock.patch.object(setup, "gguf_meta", return_value=CTX_META), \
        mock.patch.object(setup, "gpu_free_mib", return_value=100), \
        mock.patch.object(setup, "local_models", return_value=[]), \
        mock.patch.object(setup, "server_health", return_value=("refused", None)):
    status = setup.phase_context(cache, mock.Mock(ctx=None, check=False))
check("context: no-fit branch fails cleanly (no KeyError)", status == "fail", status)

# --- flags ---------------------------------------------------------------
cache = fresh_cache()
setup.apply_overrides(cache, mock.Mock(llama=None, llama_tag=None, model=str(model),
                                       device=0))
check("flags: --model path cached", cache.get("model_path") == str(model))
check("flags: --device cached", cache.get("device") == 0)

# --- cache ---------------------------------------------------------------
path = workdir() / "setup.json"
path.write_text('{"_version": 1, "port": 8090}', encoding="utf-8")
old = setup.Cache(path)
check("cache: foreign version resets", old.get("port") is None)


# --- phase order and exit codes ------------------------------------------
def run_main(statuses, check_mode=False, warnings_after=0):
    setup._PHASE_STATUS.clear()
    setup._WARNINGS.clear()
    order = list(statuses) + ["report"]
    phases = {name: (lambda c, a, s=st: s) for name, st in statuses.items()}

    def report_phase(cache, args):
        # main() resets warnings at start, so inject them during the run.
        for _ in range(warnings_after):
            setup.warn("test")
        return "ok"

    phases["report"] = report_phase
    tmp = workdir()
    with mock.patch.object(setup, "PHASE_ORDER", order), \
            mock.patch.object(setup, "PHASES", phases), \
            mock.patch.object(setup, "SETUP_JSON", tmp / "setup.json"), \
            mock.patch.object(setup, "LOGS_DIR", tmp), \
            mock.patch.object(setup, "SETUP_LOG", tmp / "setup.log"), \
            mock.patch.object(sys, "argv", ["setup.py"] +
                              (["--check"] if check_mode else [])):
        return setup.main(), tmp, dict(setup._PHASE_STATUS)


base = {"python": "ok", "docker": "ok", "llama": "ok", "model": "ok",
        "port": "ok", "context": "ok", "server": "ok", "smoke": "ok"}

code, tmp, statuses = run_main(base)
check("main: all green -> exit 0", code == 0, code)

broken = dict(base, docker="fail")
code, tmp, statuses = run_main(broken)
check("main: fail -> exit 1", code == 1, code)
check("main: smoke skipped because of docker", statuses.get("smoke") == "skip",
      statuses)

code, tmp, statuses = run_main(base, check_mode=True)
check("main: --check writes nothing", not (tmp / "setup.json").exists())

code, tmp, statuses = run_main(base, warnings_after=1)
check("main: warnings -> exit 2", code == 2, code)

# --- api key recovery and the optional world smoke ----------------------
recover_cache = setup.Cache(tmp / "recover.json", reset=True)
recover_cache.set("port", 8090)
recover_cache.set("model_path", "model.gguf")
recover_cache.set("ctx", 4096)
recover_cache.set("llama_flags", ["--api-key"])
with mock.patch.object(setup, "server_health", return_value=("ok", {})), \
        mock.patch.object(setup, "server_model_matches", return_value=True), \
        mock.patch.object(setup, "_recover_keyed_server", return_value="recovered"), \
        mock.patch.object(setup, "server_auth_state", return_value=("keyed", "")):
    status = setup.phase_server(recover_cache,
                                mock.Mock(no_start=False, check=False))
check("server: a token is recovered from a running keyed server",
      status == "ok" and recover_cache.get("api_key") == "recovered",
      (status, recover_cache.get("api_key")))

smoke_cache = setup.Cache(tmp / "smoke.json", reset=True)
smoke_cache.set("docker", "C:/Docker/docker.exe")
smoke_cache.set("port", 8090)
with mock.patch.object(setup, "docker_exe", return_value="C:/Docker/docker.exe"), \
        mock.patch.object(setup, "run", return_value=(0, "ok")) as smoke_run:
    status = setup.phase_smoke(smoke_cache,
                               mock.Mock(check=False, smoke=False))
check("smoke: a default run only validates the compose config", status == "ok")
check("smoke: no world is started without --smoke", smoke_run.call_count == 1,
      smoke_run.call_count)

with mock.patch.object(setup, "docker_exe", return_value="C:/Docker/docker.exe"), \
        mock.patch.object(setup, "run", return_value=(0, "ok")):
    status = setup.phase_smoke(smoke_cache, mock.Mock(check=False, smoke=True))
check("smoke: --smoke under a fake docker reports a failure, not a crash",
      status == "fail", status)
smoke_task = (setup.REPO_ROOT / "worlds" / "setup_smoke" / "prompts" /
              "user_task.md")
check("smoke: the task is SMOKE_TASK from setup.py, not prompts/user_task.md",
      smoke_task.is_file()
      and smoke_task.read_text(encoding="utf-8") == setup.SMOKE_TASK,
      smoke_task)

# --- report: the smoke line reflects the level actually run --------------
def report_text(smoke_status, smoke_level=None):
    cache = fresh_cache()
    if smoke_level is not None:
        cache.set("smoke_level", smoke_level)
    setup._PHASE_STATUS.clear()
    setup._PHASE_STATUS.update(
        {name: "ok" for name in setup.PHASE_ORDER if name != "report"})
    setup._PHASE_STATUS["smoke"] = smoke_status
    setup._WARNINGS.clear()
    logs = workdir() / "logs"
    logs.mkdir()
    out = io.StringIO()
    with mock.patch.object(setup, "LOGS_DIR", logs), \
            mock.patch.object(setup, "gpu_free_mib", return_value=0), \
            mock.patch.object(setup, "gpu_total_mib", return_value=0), \
            contextlib.redirect_stdout(out):
        _status = setup.phase_report(cache, mock.Mock())
    return (logs / "report.txt").read_text(encoding="utf-8")


l0_report = report_text("ok")
check("report: L0 names the compose-only smoke",
      "compose only" in l0_report, l0_report)
l1_report = report_text("fixed", "L1")
check("report: L1 does not claim compose only",
      "compose only" not in l1_report, l1_report)
check("report: L1 names the round and the isolation check",
      "L1: round + isolation" in l1_report, l1_report)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all behavioural checks passed")
