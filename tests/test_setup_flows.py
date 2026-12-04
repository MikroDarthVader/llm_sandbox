"""Behavioural checks for setup.py: branches that need no Docker, GPU or network.

This covers what tests/test_setup.py (pure functions) does not: dialogues,
flags, server reuse, failure paths and phase order.

    python tests/test_setup_flows.py
"""
import importlib.util
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import REPO, check, finish, workdir  # noqa: E402  (import path set above)

SETUP = REPO / "setup.py"
spec = importlib.util.spec_from_file_location("setup_flows_mod", SETUP)
setup = importlib.util.module_from_spec(spec)
sys.modules["setup_flows_mod"] = setup
spec.loader.exec_module(setup)
setup._init_console()

# All logs go to a temporary directory so the tests do not write logs/setup.log.
TEST_LOGS = workdir() / "logs"
TEST_LOGS.mkdir()
setup.LOGS_DIR = TEST_LOGS
setup.SETUP_LOG = TEST_LOGS / "setup.log"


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
        mock.patch.object(setup, "_ensure_server_key", return_value=""), \
        mock.patch.object(setup, "ask",
                          side_effect=AssertionError("must not ask")):
    status = setup.phase_port(cache, mock.Mock(port=None, check=False))
check("port: first run reuses a live server",
      status == "fixed" and cache.get("port") == 8090)

cache = fresh_cache()
asked = {}
with mock.patch.object(setup, "port_state", return_value=(True, "free")), \
        mock.patch.object(setup, "ask", side_effect=lambda prompt, default=None: (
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
check("model: path accepted", status == "fixed" and cache.get("model_path") == str(model))

# --- context: confirmation and reuse ------------------------------------
cache = fresh_cache(model_path=str(model))
asked = {}
with mock.patch.object(setup, "gguf_meta", return_value={}), \
        mock.patch.object(setup, "gpu_free_mib", return_value=7900), \
        mock.patch.object(setup, "gpu_total_mib", return_value=8188), \
        mock.patch.object(setup, "ask", side_effect=lambda prompt, default=None: (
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

# --- server authentication and container isolation -----------------------
with mock.patch.object(setup, "_http_json", return_value=(200, {}, "")):
    check("auth: a server without a token is open",
          setup.server_auth_state(9000) == ("open", "HTTP 200 without a token"))
with mock.patch.object(setup, "_http_json",
                       side_effect=[(401, None, ""), (200, {}, "")]):
    check("auth: keyed server detected",
          setup.server_auth_state(9000)[0] == "keyed")
with mock.patch.object(setup, "_http_json",
                       side_effect=[(401, None, ""), (401, None, "")]):
    check("auth: wrong stored key detected",
          setup.server_auth_state(9000)[0] == "wrong-key")
with mock.patch.object(setup, "_http_json", return_value=(0, None, "refused")):
    check("auth: unreachable server -> unknown",
          setup.server_auth_state(9000)[0] == "unknown")

probe = mock.MagicMock()
probe.getresponse.return_value = mock.MagicMock(status=200)
probe.getresponse.return_value.read.return_value = b"{}"
with mock.patch("http.client.HTTPConnection", return_value=probe), \
        mock.patch.object(setup, "_API_KEY", "tok"):
    setup._http_json(9000, "/v1/models")
    check("http: bearer token sent with every call",
          probe.request.call_args[1]["headers"].get("Authorization")
          == "Bearer tok", probe.request.call_args[1])
with mock.patch("http.client.HTTPConnection", return_value=probe), \
        mock.patch.object(setup, "_API_KEY", "tok"):
    probe.request.reset_mock()
    setup._http_json(9000, "/v1/models", auth=False)
    check("http: auth=False sends no token (isolation probe)",
          "Authorization" not in probe.request.call_args[1]["headers"])

with mock.patch.object(setup, "run",
                       return_value=(0, "HTTP/1.1 200 OK")):
    check("probe: 2xx from the container -> reachable",
          setup.probe_container_llm("docker", "c", 8090)[0] == "reachable")
with mock.patch.object(setup, "run",
                       return_value=(0, "HTTP/1.1 401 Unauthorized")):
    check("probe: 401 -> blocked",
          setup.probe_container_llm("docker", "c", 8090)[0] == "blocked")
with mock.patch.object(setup, "run",
                       return_value=(0, "HTTP/1.1 403 Forbidden")):
    check("probe: 403 -> blocked",
          setup.probe_container_llm("docker", "c", 8090)[0] == "blocked")
with mock.patch.object(setup, "run", return_value=(3, "")):
    check("probe: container cannot connect -> blocked",
          setup.probe_container_llm("docker", "c", 8090)[0] == "blocked")
with mock.patch.object(setup, "run", return_value=(0, "weird")):
    check("probe: unknown answer -> unknown",
          setup.probe_container_llm("docker", "c", 8090)[0] == "unknown")
# Fail closed: a connected-but-silent probe or a failed docker exec must never
# be reported as "isolation holds".
with mock.patch.object(setup, "run", return_value=(4, "")):
    check("probe: connected but no HTTP line -> unknown, not blocked",
          setup.probe_container_llm("docker", "c", 8090)[0] == "unknown")
with mock.patch.object(setup, "run", return_value=(125, "daemon error")):
    check("probe: failed docker exec -> unknown, not blocked",
          setup.probe_container_llm("docker", "c", 8090)[0] == "unknown")
with mock.patch.object(setup, "run", return_value=(1, "container is gone")):
    check("probe: missing container -> unknown, not blocked",
          setup.probe_container_llm("docker", "c", 8090)[0] == "unknown")

# A live keyed server keeps its token in its command line; losing setup.json
# must reuse it instead of starting a second server.
cache = fresh_cache()
with mock.patch.object(setup, "_http_json", return_value=(401, None, "")), \
        mock.patch.object(setup, "recover_api_key",
                          return_value="cafebabe") as recover:
    check("port: a keyed server's token is recovered",
          setup._recover_keyed_server(cache, 8090) == "cafebabe"
          and recover.called)
with mock.patch.object(setup, "_http_json", return_value=(200, {}, "")):
    check("port: an open server is not treated as keyed",
          setup._recover_keyed_server(cache, 8090) == "")
with mock.patch.object(setup, "pid_on_port", return_value=4242), \
        mock.patch.object(setup, "proc_cmdline",
                          return_value="llama.exe serve --api-key abc123 -c 8"):
    check("port: token parsed from the server command line",
          setup.recover_api_key(cache, 8090) == "abc123"
          and cache.get("api_key") == "abc123")

cache = fresh_cache(server_pid=1)
with mock.patch.object(setup, "is_our_llama", return_value=False), \
        mock.patch.object(setup, "kill_pid",
                          side_effect=AssertionError("must not kill")):
    check("server: a foreign pid is never killed",
          setup._stop_our_server(cache, 8090) is False)
with mock.patch.object(setup, "is_our_llama", return_value=True), \
        mock.patch.object(setup, "pid_on_port", return_value=999), \
        mock.patch.object(setup, "kill_pid",
                          side_effect=AssertionError("must not kill")):
    check("server: a pid that does not hold the port is not killed",
          setup._stop_our_server(cache, 8090) is False)

# Reusing a live server is only allowed when it enforces the token.
cache = fresh_cache(port=8090, model_path=str(model), ctx=8192, api_key="k",
                    llama_flags=["--jinja", "--api-key"])
with mock.patch.object(setup, "server_health", return_value=("ok", {})), \
        mock.patch.object(setup, "server_model_matches", return_value=True), \
        mock.patch.object(setup, "server_auth_state", return_value=("keyed", "")), \
        mock.patch.object(setup, "launch_server",
                          side_effect=AssertionError("must not restart")):
    status = setup.phase_server(cache, mock.Mock(no_start=False, check=False))
check("server: keyed server with the right model is reused", status == "ok")

cache = fresh_cache(port=8090, model_path=str(model), ctx=8192,
                    llama_flags=["--jinja", "--api-key"], server_pid=123)
with mock.patch.object(setup, "server_health", return_value=("ok", {})), \
        mock.patch.object(setup, "server_model_matches", return_value=True), \
        mock.patch.object(setup, "_recover_keyed_server", return_value=""), \
        mock.patch.object(setup, "server_auth_state",
                          side_effect=[("open", "HTTP 200"), ("keyed", "")]), \
        mock.patch.object(setup, "_stop_our_server", return_value=True) as stop, \
        mock.patch.object(setup, "launch_server", return_value=True), \
        mock.patch.object(setup, "probe_chat",
                          return_value=(True, "ok", {"reasoning": 0})), \
        mock.patch.object(setup, "probe_tools", return_value=(True, "ping")), \
        mock.patch.object(setup, "http_get_json", return_value={}), \
        mock.patch.object(setup, "build_server_cmd", return_value=["llama.exe"]), \
        mock.patch.object(Path, "exists", return_value=True):
    status = setup.phase_server(cache, mock.Mock(no_start=False, check=False))
check("server: keyless server is restarted with a generated key",
      status == "fixed" and stop.called and cache.get("api_key"), status)

# A running keyed server with a lost setup.json: the token must be recovered,
# never regenerated (a second token would break every existing world and force
# a restart that drops the loaded model).
cache = fresh_cache(port=8090, model_path=str(model), ctx=8192,
                    llama_flags=["--jinja", "--api-key"])
with mock.patch.object(setup, "_recover_keyed_server", return_value="livekey"), \
        mock.patch.object(setup, "server_health", return_value=("ok", {})), \
        mock.patch.object(setup, "server_model_matches", return_value=True), \
        mock.patch.object(setup, "server_auth_state", return_value=("keyed", "")), \
        mock.patch.object(setup, "launch_server",
                          side_effect=AssertionError("must not restart")):
    status = setup.phase_server(cache, mock.Mock(no_start=False, check=False))
check("server: token recovered from a running keyed server",
      status == "ok" and cache.get("api_key") == "livekey", cache.get("api_key"))


# Stochastic model answers must not fail the phase on the first silent try.
with mock.patch.object(setup, "_http_json", side_effect=[
        (200, {"choices": [{"message": {"content": ""}}]}, ""),
        (200, {"choices": [{"message": {"content": "ok"}}]}, "")]):
    ok, detail, stats = setup.probe_chat(9000)
check("chat probe: retries a stochastic empty answer",
      ok and detail == "ok", (ok, detail))
with mock.patch.object(setup, "_http_json", return_value=(
        200, {"choices": [{"message": {"content": ""}}]}, "")):
    ok, _, _ = setup.probe_chat(9000)
check("chat probe: gives up after the attempts", not ok)
with mock.patch.object(setup, "_http_json", side_effect=[
        (200, {"choices": [{"message": {"content": "no tool"}}]}, ""),
        (200, {"choices": [{"message": {"tool_calls": [
            {"function": {"name": "ping"}}]}}]}, "")]):
    ok, detail = setup.probe_tools(9000)
check("tools probe: retries a stochastic miss", ok and detail == "ping",
      (ok, detail))
with mock.patch.object(setup, "_http_json", return_value=(
        200, {"choices": [{"message": {"content": "no tool"}}]}, "")):
    ok, _ = setup.probe_tools(9000)
check("tools probe: gives up after the attempts", not ok)

# The cached server pid must match an exact port token, not a substring.
with mock.patch.object(setup, "proc_image", return_value="llama.exe"), \
        mock.patch.object(setup, "proc_cmdline",
                          return_value="llama.exe serve --port 18090"):
    check("process: port 8090 does not match 18090 in a command line",
          not setup.is_our_llama(1234, 8090))
with mock.patch.object(setup, "proc_image", return_value="llama.exe"), \
        mock.patch.object(setup, "proc_cmdline",
                          return_value="llama.exe serve --port 8090"):
    check("process: an exact port match still identifies our server",
          setup.is_our_llama(1234, 8090))

# --- world interpreter ---------------------------------------------------
check("world python: usable venv", setup.world_python(fresh_cache(venv="v")) == "v")
check("world python: Low venv -> system python",
      setup.world_python(fresh_cache(venv="v", venv_unusable="low")) == sys.executable)

# A venv that can write worlds but cannot open the Docker pipe is unusable too:
# the worlds directory inherits the workspace's Low label, so the write probe
# alone passes for a Low venv and the Docker probe is decisive.
cache = fresh_cache(docker="dock.exe")
with mock.patch.object(setup, "_probe_writable", return_value=""), \
        mock.patch.object(Path, "exists", return_value=True), \
        mock.patch.object(setup, "run", return_value=(
                1, "permission denied while trying to connect to the docker API")):
    problem = setup._venv_worlds_problem(Path("v"), cache)
check("venv: no Docker access -> worlds problem", "Docker" in problem, problem)
with mock.patch.object(setup, "_probe_writable", return_value=""), \
        mock.patch.object(Path, "exists", return_value=True), \
        mock.patch.object(setup, "run", return_value=(1, "error during connect")):
    problem = setup._venv_worlds_problem(Path("v"), cache)
check("venv: a stopped daemon is not the venv's fault", problem == "", problem)
with mock.patch.object(setup, "_probe_writable", return_value="WinError 5"):
    problem = setup._venv_worlds_problem(Path("v"), cache)
check("venv: write problem reported first", "cannot write" in problem, problem)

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

bom_path = workdir() / "setup.json"
bom_path.write_bytes(b'\xef\xbb\xbf{"_version": 3, "port": 8090}')
bom_cache = setup.Cache(bom_path)
check("cache: a UTF-8 BOM does not wipe the machine cache",
      bom_cache.get("port") == 8090, bom_cache.data)


# --- phase order and exit codes ------------------------------------------
def run_main(statuses, check_mode=False, warnings_after=0):
    setup._PHASE_STATUS.clear()
    setup._WARNINGS.clear()
    order = list(statuses) + ["report"]
    phases = {name: (lambda c, a, s=st: s) for name, st in statuses.items()}
    phases["report"] = lambda c, a: "ok"
    tmp = workdir()
    with mock.patch.object(setup, "PHASE_ORDER", order), \
            mock.patch.object(setup, "PHASES", phases), \
            mock.patch.object(setup, "SETUP_JSON", tmp / "setup.json"), \
            mock.patch.object(setup, "LOGS_DIR", tmp), \
            mock.patch.object(setup, "SETUP_LOG", tmp / "setup.log"), \
            mock.patch.object(sys, "argv", ["setup.py"] +
                              (["--check"] if check_mode else [])):
        for _ in range(warnings_after):
            setup._WARNINGS.append("test")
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

# The token must be in memory before the first phase runs: phase_port and
# phase_context probe a live server, and a tokenless probe sees 401 ("foreign").
setup._PHASE_STATUS.clear()
setup._WARNINGS.clear()
setup._API_KEY = ""
keyed_dir = workdir()
(keyed_dir / "setup.json").write_text(
    '{"_version": 3, "port": 8090, "api_key": "cafebabe"}', encoding="utf-8")
fake_phases = {name: (lambda c, a, s="ok": s) for name in setup.PHASE_ORDER}
with mock.patch.object(setup, "PHASES", fake_phases), \
        mock.patch.object(setup, "SETUP_JSON", keyed_dir / "setup.json"), \
        mock.patch.object(setup, "LOGS_DIR", keyed_dir), \
        mock.patch.object(setup, "SETUP_LOG", keyed_dir / "setup.log"), \
        mock.patch.object(sys, "argv", ["setup.py"]):
    setup.main()
check("main: server token loaded from setup.json before the phases",
      setup._API_KEY == "cafebabe", setup._API_KEY)

finish("setup flow checks")
