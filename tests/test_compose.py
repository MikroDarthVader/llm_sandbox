"""Static checks for the hardened docker-compose.yml (no Docker required).

The sandbox has no reachable Docker daemon here, so the container hardening is
verified structurally: the default capability set must be dropped, only the
audited add-back list may return, no-new-privileges must be on, and no escape
hatches (host network/pid, docker socket, privileged) may sneak back in.

    python tests/test_compose.py
"""
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
COMPOSE_PATH = REPO / "docker-compose.yml"
COMPOSE = COMPOSE_PATH.read_text(encoding="utf-8")
LINES = COMPOSE.splitlines()

failures = []


def check(name, condition, detail=""):
    print(f"[{'ok  ' if condition else 'FAIL'}] {name}"
          f"{(' - ' + str(detail)) if detail else ''}")
    if not condition:
        failures.append(name)


def block(name):
    """Items of the mapping/list called *name* (comments stripped, inline too)."""
    items = []
    inside = False
    base_indent = 0
    for line in LINES:
        stripped = line.strip()
        if not inside:
            head = stripped.split("#")[0].strip()
            if head.startswith(f"{name}:"):
                inside = True
                base_indent = len(line) - len(line.lstrip())
                inline = head[len(name) + 1:].strip()
                if inline:
                    items.append(inline)
            continue
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= base_indent and not stripped.startswith("-"):
            break
        item = stripped.split("#")[0].strip()
        if item:
            items.append(item)
    return items


def values(name):
    return [item.lstrip("-").strip() for item in block(name)]


# --- the service itself --------------------------------------------------
check("compose: file exists", COMPOSE_PATH.is_file())
check("compose: one agent-env service", "agent-env:" in COMPOSE)
check("compose: image defaults to ubuntu:22.04",
      values("image") == ["${CONTAINER_IMAGE:-ubuntu:22.04}"], values("image"))
check("compose: container name comes from the env",
      values("container_name") == ["${CONTAINER_NAME:-agent-env}"],
      values("container_name"))
check("compose: container idles after start",
      "sleep" in " ".join(values("command"))
      and "infinity" in " ".join(values("command")), values("command"))
check("compose: the working directory is /root",
      values("working_dir") == ["/root"], values("working_dir"))
check("compose: the agent files bind mount is preserved",
      values("volumes") == ["./fs:/root"], values("volumes"))

# --- hardening -----------------------------------------------------------
check("security: the default capability set is dropped",
      values("cap_drop") == ["ALL"], values("cap_drop"))
check("security: no-new-privileges is enabled",
      values("security_opt") == ["no-new-privileges:true"],
      values("security_opt"))

EXPECTED_CAPS = {"CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "MKNOD",
                 "NET_RAW", "SETFCAP", "SETGID", "SETUID"}
caps = {item.upper() for item in values("cap_add")}
check("security: only the audited capabilities are added back",
      caps == EXPECTED_CAPS, sorted(caps ^ EXPECTED_CAPS))
check("security: no doubled capability entries",
      len(values("cap_add")) == len(caps), values("cap_add"))

KNOWN_CAPS = {
    "AUDIT_CONTROL", "AUDIT_READ", "AUDIT_WRITE", "BLOCK_SUSPEND", "BPF",
    "CHECKPOINT_RESTORE", "CHOWN", "DAC_OVERRIDE", "DAC_READ_SEARCH", "FOWNER",
    "FSETID", "IPC_LOCK", "IPC_OWNER", "KILL", "LEASE", "LINUX_IMMUTABLE",
    "MAC_ADMIN", "MAC_OVERRIDE", "MKNOD", "NET_ADMIN", "NET_BIND_SERVICE",
    "NET_BROADCAST", "NET_RAW", "PERFMON", "SETFCAP", "SETGID", "SETPCAP",
    "SETUID", "SYS_ADMIN", "SYS_BOOT", "SYS_CHROOT", "SYS_MODULE", "SYS_NICE",
    "SYS_PACCT", "SYS_PTRACE", "SYS_RAWIO", "SYS_RESOURCE", "SYS_TIME",
    "SYS_TTY_CONFIG", "SYSLOG", "WAKE_ALARM",
}
check("security: every added capability is a real Docker capability",
      caps <= KNOWN_CAPS, sorted(caps - KNOWN_CAPS))
check("security: no powerful capabilities were added back",
      not (caps & {"SYS_ADMIN", "SYS_PTRACE", "SYS_MODULE", "SYS_RAWIO",
                   "NET_ADMIN", "DAC_READ_SEARCH", "MAC_ADMIN", "BPF"}),
      sorted(caps & {"SYS_ADMIN", "SYS_PTRACE", "SYS_MODULE", "SYS_RAWIO",
                     "NET_ADMIN", "DAC_READ_SEARCH", "MAC_ADMIN", "BPF"}))

# --- no container-escape hatches ----------------------------------------
for forbidden, pattern in (
        ("privileged", r"^\s*privileged:\s*(true|yes)\s*$"),
        ("host network", r"^\s*network_mode:\s*[\"']?host[\"']?\s*$"),
        ("host pid namespace", r"^\s*pid:\s*[\"']?host[\"']?\s*$"),
        ("host ipc namespace", r"^\s*ipc:\s*[\"']?host[\"']?\s*$"),
        ("host userns", r"^\s*userns_mode:\s*[\"']?host[\"']?\s*$"),
        ("read-only rootfs (breaks apt)", r"^\s*read_only:\s*(true|yes)\s*$"),
        ("docker socket mount", r"docker\.sock"),
        ("host devices", r"^\s*devices:"),
        ("host cgroup namespace", r"^\s*cgroup:\s*[\"']?host[\"']?\s*$"),
):
    check(f"security: {forbidden} is not used",
          re.search(pattern, COMPOSE, re.IGNORECASE | re.MULTILINE) is None)

# --- the file is actually deployed -------------------------------------
manifest = json.loads((REPO / "manifest.json").read_text(encoding="utf-8"))
check("deploy: manifest ships docker-compose.yml",
      "docker-compose.yml" in manifest.get("include", []))
run_py = (REPO / "run.py").read_text(encoding="utf-8")
check("deploy: run.py starts the hardened compose file",
      '"compose", "-f", "docker-compose.yml"' in run_py)

print()
if failures:
    print(f"FAILED: {len(failures)} -> {failures}")
    sys.exit(1)
print("all compose checks passed")
