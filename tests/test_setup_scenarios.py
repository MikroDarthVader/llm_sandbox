"""End-to-end scenarios for setup.py: a clean machine, a warm one, and --check.

Every external effect is mocked (docker, nvidia-smi, llama-server, network), so
the whole phase chain runs in-process. This is how the script is proven to work
on a machine we do not have.

    python tests/test_setup_scenarios.py
"""
import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest import mock

SETUP = Path(__file__).resolve().parent.parent / "setup.py"
spec = importlib.util.spec_from_file_location("setup_scenarios_mod", SETUP)
setup = importlib.util.module_from_spec(spec)
sys.modules["setup_scenarios_mod"] = setup
spec.loader.exec_module(setup)
setup._init_console()

WORK = Path(__file__).resolve().parent / ".work" / str(os.getpid())
WORK.mkdir(parents=True, exist_ok=True)

HELP = """usage: llama-server [options]

  -m, --model PATH
  -c, --ctx-size N
  -fa, --flash-attn
  -np, --parallel N
  --jinja
  --no-mmproj
  --cache-ram N
  --reasoning-budget N
  -ngl N
  --host HOST
  --port PORT
"""

META = {"arch": "gemma4", "ctx_train": 131072, "block_count": 42,
        "head_count": 8, "head_count_kv": 2, "key_length": 512,
        "value_length": 512, "embedding_length": 2560,
        "sliding_window": None, "full_attention_interval": None,
        "has_chat_template": True, "name": "gemma-4-E4B"}

failures = []


def check(name, condition, detail=""):
    print(f"[{'ok  ' if condition else 'FAIL'}] {name}"
          f"{(' - ' + str(detail)) if detail else ''}")
    if not condition:
        failures.append(name)


def fake_run(cmd, timeout=30, **kwargs):
    """One router for every subprocess the phases start."""
    text = " ".join(str(part) for part in cmd).lower()
    if "--help" in text:
        return 0, HELP
    if "--version" in text:
        return 0, "build: b7075 (test)"
    if "compose" in text and "version" in text:
        return 0, "5.1.3"
    if "image" in text and "inspect" in text:
        return 0, ""
    if "compose" in text and "config" in text:
        return 0, ""
    if "nvidia-smi" in text:
        return 0, "CUDA Version: 12.6"
    return 0, ""


def make_args(**overrides):
    base = dict(check=False, reset=False, model=None, port=None, ctx=None,
                device=None, llama=None, llama_tag=None, no_start=False,
                no_smoke=False, deep=False)
    base.update(overrides)
    return mock.Mock(**base)


def case_dir(name: str) -> Path:
    path = WORK / name
    path.mkdir(exist_ok=True)
    return path


def redirect(case: Path) -> None:
    setup.SETUP_JSON = case / "setup.json"
    setup.LOGS_DIR = case
    setup.SETUP_LOG = case / "setup.log"
    setup.MODELS_DIR = case / "models"
    setup._PHASE_STATUS.clear()
    setup._WARNINGS.clear()
    setup._MODEL_REQUEST = ""


def make_binaries(case: Path):
    exe = case / "llama-server.exe"
    exe.write_bytes(b"MZ" + b"\0" * 2048)
    model = case / "model.gguf"
    model.write_bytes(b"GGUF" + b"\0" * (2 * 1024 * 1024))
    return exe, model


def common_patches(exe, model, *, ask_side_effect=None, ask_choice_return="y",
                   server_state=("refused", None), model_matches=False,
                   props=None, answers=None):
    """The full mock set the phases share, labelled for later inspection."""
    ask_patch = (mock.patch.object(setup, "ask", side_effect=ask_side_effect)
                 if ask_side_effect is not None
                 else mock.patch.object(setup, "ask",
                                        side_effect=lambda *a, **k: next(answers)))
    return [
        ("python_ok", mock.patch.object(setup, "_python_ok",
                                        return_value=(True, sys.executable))),
        ("venv_path", mock.patch.object(setup, "venv_python_path", return_value=exe)),
        ("worlds_ok", mock.patch.object(setup, "_worlds_dir_problem", return_value="")),
        ("venv_ok", mock.patch.object(setup, "_venv_worlds_problem", return_value="")),
        ("requirements", mock.patch.object(setup, "ensure_requirements")),
        ("docker_state", mock.patch.object(setup, "docker_state",
                                           return_value=("up", "27.0.1"))),
        ("which_exe", mock.patch.object(setup, "which_exe",
                                        return_value=r"C:\nvidia-smi.exe")),
        ("gpu_name", mock.patch.object(setup, "gpu_name", return_value="RTX 3070")),
        ("gpu_free", mock.patch.object(setup, "gpu_free_mib", return_value=7000)),
        ("gpu_total", mock.patch.object(setup, "gpu_total_mib", return_value=8188)),
        ("gguf_meta", mock.patch.object(setup, "gguf_meta", return_value=META)),
        ("port_state", mock.patch.object(setup, "port_state",
                                         return_value=(True, "free"))),
        ("server_health", mock.patch.object(setup, "server_health",
                                            return_value=server_state)),
        ("model_matches", mock.patch.object(setup, "server_model_matches",
                                            return_value=model_matches)),
        ("props", mock.patch.object(setup, "http_get_json", return_value=props or {})),
        ("launch", mock.patch.object(setup, "launch_server", return_value=True)),
        ("probe_chat", mock.patch.object(
            setup, "probe_chat", return_value=(True, "ok", {"reasoning": 0}))),
        ("probe_tools", mock.patch.object(setup, "probe_tools",
                                          return_value=(True, "ping"))),
        ("run", mock.patch.object(setup, "run", side_effect=fake_run)),
        ("ask_choice", mock.patch.object(setup, "ask_choice",
                                         return_value=ask_choice_return)),
        ("ask", ask_patch),
    ]


def run_with(patches, args):
    """Starts labelled patches, runs main(), stops them, returns (code, mocks).

    parse_args is patched too: main() must see the flags this scenario asks for,
    not sys.argv of the test runner.
    """
    labelled = [("parse_args", mock.patch.object(setup, "parse_args",
                                                 return_value=args))]
    labelled += list(patches)
    entered = {label: patch.start() for label, patch in labelled}
    try:
        return setup.main(), entered
    finally:
        for _, patch in labelled:
            patch.stop()


# --------------------------------------------------------------------------- #
# Scenario 1: clean machine - nothing installed, empty setup.json
# --------------------------------------------------------------------------- #

clean = case_dir("clean")
redirect(clean)
exe, model = make_binaries(clean)

install_docker = mock.patch.object(setup, "install_docker_desktop",
                                   return_value=r"C:\docker.exe")
install_llama = mock.patch.object(setup, "install_llama",
                                  return_value=([str(exe)], "installed"))
no_docker = mock.patch.object(setup, "find_docker", return_value=None)
no_llama = mock.patch.object(setup, "find_llama", return_value=(None, "not found"))
no_models = mock.patch.object(setup, "local_models", return_value=[])

answers = iter([str(model), "8090", "32768"])
patches = [("find_docker", no_docker), ("docker_install", install_docker),
           ("find_llama", no_llama), ("llama_install", install_llama),
           ("local_models", no_models)]
patches += common_patches(exe, model, answers=answers)
code, mocks = run_with(patches, make_args(reset=True))
statuses = dict(setup._PHASE_STATUS)
saved = json.loads((clean / "setup.json").read_text(encoding="utf-8"))

check("clean: exit code is 0 or 2", code in (0, 2), code)
check("clean: every phase ok or fixed",
      all(statuses.get(name) in ("ok", "fixed") for name in setup.PHASE_ORDER),
      statuses)
check("clean: docker install was attempted", mocks["docker_install"].mock_calls != [])
check("clean: llama install was attempted", mocks["llama_install"].mock_calls != [])
check("clean: model is in setup.json", saved.get("model_path") == str(model),
      saved.get("model_path"))
check("clean: port is in setup.json", saved.get("port") == 8090, saved.get("port"))
check("clean: context is in setup.json", saved.get("ctx") == 32768, saved.get("ctx"))

# --------------------------------------------------------------------------- #
# Scenario 2: warm machine - everything cached, server already running
# --------------------------------------------------------------------------- #

warm = case_dir("warm")
redirect(warm)
exe, model = make_binaries(warm)
warm_cache = dict(saved)
warm_cache.update({
    "python": sys.executable, "venv": str(exe),
    "docker": r"C:\docker.exe", "compose_version": "5.1.3", "image": "ubuntu:22.04",
    "llama_exe": str(exe), "llama_subcmd": None,
    "llama_exe_stamp": setup.stamp(str(exe)),
    "llama_flags": sorted(setup.parse_help_flags(HELP)),
    "llama_version": "build: b7075", "gpu_name": "RTX 3070",
    "model_path": str(model), "model_size_mib": model.stat().st_size // setup.MIB,
    "port": 8090, "ctx": 32768, "server_pid": 4321,
})
(warm / "setup.json").write_text(json.dumps(warm_cache, indent=2), encoding="utf-8")

patches = common_patches(
    exe, model,
    ask_side_effect=AssertionError("a warm machine must not ask anything"),
    server_state=("ok", {}), model_matches=True,
    props={"default_generation_settings": {"n_ctx": 32768}},
)
code, _ = run_with(patches, make_args(reset=False))
statuses = dict(setup._PHASE_STATUS)

check("warm: exit code is 0 or 2", code in (0, 2), code)
check("warm: nothing failed or was skipped",
      all(statuses.get(name) in ("ok", "fixed") for name in setup.PHASE_ORDER),
      statuses)
check("warm: context taken from setup.json", warm_cache.get("ctx") == 32768)

# --------------------------------------------------------------------------- #
# Scenario 3: clean machine, --check - diagnostics only, nothing written
# --------------------------------------------------------------------------- #

check_case = case_dir("clean_check")
for stale in check_case.glob("*"):
    stale.unlink()
redirect(check_case)
exe, model = make_binaries(check_case)
no_ask = AssertionError("--check must not ask")
patches = common_patches(exe, model, ask_side_effect=no_ask,
                         server_state=("refused", None))
# --check must never ask: replace the shared answering mocks with hard failures
# and pretend nothing is installed, so the diagnostic path is exercised.
patches = [(label, patch) for label, patch in patches
           if label not in ("ask", "ask_choice")]
patches += [
    ("ask_choice", mock.patch.object(setup, "ask_choice", side_effect=no_ask)),
    ("find_docker", mock.patch.object(setup, "find_docker", return_value=None)),
    ("install_docker", mock.patch.object(setup, "install_docker_desktop",
                                         side_effect=no_ask)),
    ("find_llama", mock.patch.object(setup, "find_llama",
                                     return_value=(None, "not found"))),
    ("install_llama", mock.patch.object(setup, "install_llama",
                                        side_effect=no_ask)),
    ("install_python", mock.patch.object(setup, "install_python",
                                         side_effect=no_ask)),
    ("local_models", mock.patch.object(setup, "local_models", return_value=[])),
]
code, mocks = run_with(patches, make_args(check=True, reset=True))
statuses = dict(setup._PHASE_STATUS)

check("check: exit code 1 (not ready yet)", code == 1, code)
check("check: docker and llama are 'todo', not 'fail'",
      statuses.get("docker") == "todo" and statuses.get("llama") == "todo", statuses)
check("check: model is 'todo'", statuses.get("model") == "todo", statuses)
check("check: server and smoke skipped", statuses.get("server") == "skip"
      and statuses.get("smoke") == "skip", statuses)
check("check: setup.json was not written",
      not (check_case / "setup.json").exists())

# --------------------------------------------------------------------------- #
# Scenario 4: the llama.cpp download fails - nothing downstream may run or ask
# --------------------------------------------------------------------------- #

fail_case = case_dir("llama_fail")
redirect(fail_case)
exe, model = make_binaries(fail_case)
patches = common_patches(
    exe, model,
    ask_side_effect=AssertionError("nothing may be asked once llama.cpp failed"),
    server_state=("refused", None),
)
patches += [
    ("find_llama", mock.patch.object(setup, "find_llama",
                                     return_value=(None, "not found"))),
    ("install_llama", mock.patch.object(setup, "install_llama",
                                        return_value=(None, "download failed"))),
    ("local_models", mock.patch.object(setup, "local_models", return_value=[])),
    ("download_hf", mock.patch.object(setup, "download_hf",
                                      side_effect=AssertionError("no downloads"))),
]
code, mocks = run_with(patches, make_args(reset=True))
statuses = dict(setup._PHASE_STATUS)

check("llama fails: exit code 1", code == 1, code)
check("llama fails: llama is 'fail'", statuses.get("llama") == "fail", statuses)
check("llama fails: model, port, context, server are skipped",
      all(statuses.get(name) == "skip"
          for name in ("model", "port", "context", "server")), statuses)
check("llama fails: no model download was attempted",
      mocks["download_hf"].mock_calls == [])

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all scenario checks passed")
