"""Shared helpers for the offline test suites (stdlib only, no pytest).

Every suite is a plain script:

    from testkit import check, finish, workdir, quiet, chdir, FakeLog, FakeAgent

    check("area: expectation", condition, detail)
    finish("runtime checks")        # prints the summary, exits 1 on failures

Design notes:
  * temporary state lives inside the repository (`.test_tmp_<pid>`), never in
    %TEMP%: on this platform a mkdtemp directory can have a DACL that denies
    writes to the sandboxed process, and sqlite then fails with "unable to open
    database file";
  * everything is stdlib and offline: no Docker, no network, no LLM.
"""
from __future__ import annotations

import atexit
import contextlib
import io
import os
import shutil
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TMP_ROOT = REPO / f".test_tmp_{os.getpid()}"
_sequence = 0


class Checker:
    """Counts checks, prints one line per check and exits non-zero on failure."""

    def __init__(self):
        self.checks = 0
        self.failures: list[str] = []

    def __call__(self, name, condition, detail="") -> bool:
        self.checks += 1
        suffix = f" - {detail}" if detail else ""
        print(f"[{'ok  ' if condition else 'FAIL'}] {name}{suffix}")
        if not condition:
            self.failures.append(name)
        return bool(condition)

    def finish(self, label: str = "checks") -> None:
        print()
        if self.failures:
            print(f"FAILED: {len(self.failures)}/{self.checks} -> {self.failures}")
            raise SystemExit(1)
        print(f"all {label} passed ({self.checks} checks)")


checker = Checker()
check = checker
finish = checker.finish


def workdir(name: str | None = None) -> Path:
    """A fresh directory under `.test_tmp_<pid>` (cleaned up at exit)."""
    global _sequence
    _sequence += 1
    path = TMP_ROOT / (name or f"case{_sequence}")
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextlib.contextmanager
def quiet():
    """Silence stdout/stderr for code that prints (resumption banners etc.)."""
    with contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        yield


@contextlib.contextmanager
def chdir(path):
    """Run a block with the process working directory set to *path*."""
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


def _cleanup():
    shutil.rmtree(TMP_ROOT, ignore_errors=True)


atexit.register(_cleanup)


class FakeLog:
    """Logger stand-in that records calls instead of printing or writing files."""

    def __init__(self):
        self.events: list[tuple] = []

    def round_start(self, n, pool, each, order):
        self.events.append(("round_start", n, pool, each, list(order)))

    def turn_start(self, name, budget):
        self.events.append(("turn_start", name, budget))

    def prompt(self, name, round_n, budget, sections, user):
        self.events.append(("prompt", name, round_n, budget, list(sections), user))

    def action(self, name, index, duration, cut=False):
        self.events.append(("action", name, index, duration, cut))

    def piece(self, name, piece):
        pass

    def reasoning(self, name, text):
        self.events.append(("reasoning", name, text))

    def generation(self, name, stats):
        self.events.append(("generation", name, dict(stats)))

    def tool(self, name, tool, args, result):
        self.events.append(("tool", name, tool, args, dict(result)))

    def gov(self, text):
        self.events.append(("gov", text))

    def turn_end(self, result):
        self.events.append(("turn_end", result))

    def round_end(self, n, wall, pool, results):
        self.events.append(("round_end", n, wall, pool, list(results)))

    def summary(self, reports):
        self.events.append(("summary", list(reports)))


class FakeAgent:
    """Scheduler-contract agent: records its clock and may sleep or fail."""

    def __init__(self, name, kind="llm", fail=None, sleep_s=0.0):
        self.name = name
        self.kind = kind
        self._fail = fail
        self._sleep = sleep_s
        self.clocks = []
        self.rounds = []

    def take_turn(self, clock, round_n, log):
        from core import TurnResult

        self.clocks.append(clock)
        self.rounds.append(round_n)
        if self._sleep:
            time.sleep(self._sleep)
        if self._fail is not None:
            raise self._fail
        return TurnResult(self.name, clock.budget_s, clock.elapsed(), "done", 1)
