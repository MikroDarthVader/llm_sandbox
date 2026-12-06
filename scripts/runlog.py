"""Human run log: one self-contained HTML document per world.

`Logger` mirrors every JSONL record here, so `world_state/logs/run.html` tells
the whole story of a run in one scroll: the shared system prompt once, each
agent's personal input at the start of its turn, then its reasoning, its
generations, every tool call with the result and the GOV phase lines. Colours
separate the semantics (agent hues, prompt sections, tools, errors); the page
refreshes itself while the run is going and follows the tail unless scrolled up.

The file is opened for append and never closed with `</body>`: a hard kill must
leave a readable document. Browsers close the markup themselves, and a new run
in the same world continues the same document after a separator.
"""
from __future__ import annotations

import html
import json

HEAD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>llm_sandbox run log</title>
<style>
:root{color-scheme:light}
body{margin:0;background:#f6f7fb;color:#18181b;font:14px/1.5 system-ui,"Segoe UI",sans-serif}
header.top{position:sticky;top:0;z-index:9;background:#111827;color:#e5e7eb;padding:9px 16px;font-weight:600;font-size:13px}
header.top .dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:#22c55e;margin-right:8px;animation:pulse 1.6s infinite}
@keyframes pulse{50%{opacity:.3}}
header.top .hint{font-weight:400;color:#9ca3af;margin-left:12px;font-size:12px}
main{max-width:1100px;margin:0 auto;padding:10px 16px 70px}
h2{margin:26px 0 8px;font-size:17px}
h2.round{border-left:6px solid #334155;padding-left:10px}
h2.run{font-size:15px;color:#334155}
.meta{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:4px 18px;background:#fff;border:1px solid #e5e7eb;border-radius:8px;padding:10px 12px;font-size:13px}
.meta div{overflow-wrap:anywhere}
.meta b{color:#6b7280;font-weight:600}
.turn{margin:18px 0;background:#fff;border:1px solid #e5e7eb;border-left:5px solid var(--agent);border-radius:8px;padding:10px 12px}
.turn h3{margin:0 0 8px;font-size:15px;color:var(--agent)}
.turn h3 .budget{color:#6b7280;font-weight:400;font-size:13px}
details{margin:8px 0;border:1px solid #e5e7eb;border-radius:6px;background:#f9fafb}
details>summary{cursor:pointer;padding:6px 10px;font-size:12px;letter-spacing:.04em;text-transform:uppercase;color:#475569;font-weight:700}
details[open]>summary{border-bottom:1px solid #e5e7eb}
details pre{margin:0;padding:10px;white-space:pre-wrap;overflow-wrap:anywhere;font:12.5px/1.5 ui-monospace,Consolas,monospace}
details.sys{background:#eef2ff;border-color:#c7d2fe}
details.sys>summary{color:#3730a3}
.section{border-left:4px solid #94a3b8}
.section-gov{border-left-color:#0e7490}
.section-memory{border-left-color:#7c3aed}
.section-social{border-left-color:#b45309}
.user{background:#eff6ff;border-left:4px solid #2563eb}
.user>summary{color:#1d4ed8}
.block{margin:8px 0;border:1px solid #e5e7eb;border-radius:6px;padding:8px 10px;background:#fff}
.tag{display:inline-block;font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;padding:2px 7px;border-radius:999px;margin-right:8px}
.gen .tag{background:#e2e8f0;color:#334155}
.gen .stats{color:#6b7280;font-size:12px;float:right}
.reasoning{background:#faf5ff;border-left:4px solid #a855f7;color:#6b21a8}
.reasoning .tag{background:#f3e8ff;color:#6b21a8}
.tool{background:#fff7ed;border-left:4px solid #ea580c}
.tool .tag{background:#ffedd5;color:#9a3412}
pre.args{background:#fff;border:1px dashed #fdba74;border-radius:6px;margin:6px 0 0;padding:8px;white-space:pre-wrap;overflow-wrap:anywhere;font:12.5px/1.5 ui-monospace,Consolas,monospace}
.result{border-left:4px solid #16a34a;background:#ecfdf5}
.result .tag{background:#dcfce7;color:#166534}
.result.error{border-left-color:#dc2626;background:#fef2f2}
.result.error .tag{background:#fee2e2;color:#991b1b}
pre.payload{margin:6px 0 0;padding:8px;background:#fff;border-radius:6px;border:1px solid #d1fae5;white-space:pre-wrap;overflow-wrap:anywhere;font:12.5px/1.5 ui-monospace,Consolas,monospace}
.result.error pre.payload{border-color:#fecaca}
.meta-line{color:#6b7280;font-size:12px;margin-top:6px}
pre.text{margin:6px 0 0;white-space:pre-wrap;overflow-wrap:anywhere;font:13px/1.55 ui-monospace,Consolas,monospace}
.gov{background:#ecfeff;border-left:4px solid #0891b2}
.gov .tag{background:#cffafe;color:#155e75}
.warn{background:#fef2f2;border-left:4px solid #dc2626;color:#991b1b}
.warn .tag{background:#fee2e2;color:#991b1b}
.turnend{margin-top:10px;padding-top:8px;border-top:1px dashed #e5e7eb;color:#475569;font-size:13px}
.turnend.timeout{color:#b45309}
.turnend.error{color:#b91c1c}
.roundend{color:#475569;font-size:13px;margin-top:6px;padding-left:12px}
.summary{margin:26px 0;background:#fff;border:1px solid #e5e7eb;border-radius:8px;padding:12px}
.summary table{border-collapse:collapse;width:100%;font-size:13px}
.summary th,.summary td{text-align:left;padding:4px 8px;border-bottom:1px solid #f1f5f9}
.run-sep{border:0;border-top:2px dashed #cbd5e1;margin:30px 0}
</style>
<script>
(function () {
  function atBottom() {
    return window.innerHeight + window.scrollY >= document.body.scrollHeight - 160;
  }
  setInterval(function () { if (atBottom()) window.scrollTo(0, document.body.scrollHeight); }, 900);
  window.addEventListener('scroll', function () { window.__follow = atBottom(); });
  window.__follow = true;
  setInterval(function () { if (window.__follow) window.scrollTo(0, document.body.scrollHeight); }, 900);
  setTimeout(function () { location.reload(); }, 4000);
})();
</script>
</head>
<body>
<header class="top"><span class="dot"></span>llm_sandbox · run log
<span class="hint">live · refresh 4s · scroll up to stop following</span></header>
<main>
"""


def _e(value) -> str:
    return html.escape(str(value), quote=False)


def _json(value) -> str:
    return _e(json.dumps(value, ensure_ascii=False, indent=1))


def _agent_hue(name: str) -> int:
    return (sum(ord(char) for char in name) * 47) % 360


def _turn_open(record: dict) -> str:
    agent = str(record.get("agent", "?"))
    budget = float(record.get("budget_s") or 0.0)
    return (f'<section class="turn" style="--agent:hsl({_agent_hue(agent)} 62% 38%)">'
            f'<h3>{_e(agent)} · round {_e(record.get("round", "?"))} '
            f'<span class="budget">budget {budget:.1f}s</span></h3>')


def _prompt(record: dict) -> str:
    parts = [_turn_open(record)]
    for section in record.get("sections") or []:
        module = str(section.get("module", ""))
        parts.append(
            f'<details class="section section-{_e(module)}">'
            f'<summary>{_e(module)} · context</summary>'
            f'<pre>{_e(section.get("text", ""))}</pre></details>')
    parts.append('<details class="section user"><summary>user message</summary>'
                 f'<pre>{_e(record.get("user", ""))}</pre></details>')
    return "".join(parts)


def _run_start(record: dict) -> str:
    cfg = record.get("cfg") or {}
    budget = cfg.get("budget") or {}
    llm = cfg.get("llm") or {}
    gov = cfg.get("gov") or {}
    rows = [
        ("world", record.get("world", "")),
        ("started", record.get("started", "")),
        ("resumed after round", record.get("resumed_round", 0)),
        ("seed", cfg.get("seed", "")),
        ("rounds target", cfg.get("rounds", "")),
        ("pool per round", f"{budget.get('total_pool_s', '')} s"),
        ("MROT", f"{budget.get('mrot_s', '')} s"),
        ("proposal window", f"{gov.get('proposal_window_rounds', '')} rounds"),
        ("sampling", f"max_tokens={llm.get('max_tokens')} temp={llm.get('temperature')} "
                     f"top_p={llm.get('top_p')} top_k={llm.get('top_k')}"),
        ("agents", ", ".join(record.get("agents") or [])),
        ("tools", ", ".join(record.get("tools") or [])),
    ]
    meta = "".join(f"<div><b>{_e(name)}</b> {_e(value)}</div>" for name, value in rows)
    return (f'<h2 class="run">run · {_e(record.get("started", ""))}</h2>'
            f'<div class="meta">{meta}</div>'
            '<details class="sys"><summary>system prompt · shared by all agents</summary>'
            f'<pre>{_e(record.get("base_prompt", ""))}</pre></details>')


def _round_start(record: dict) -> str:
    order = record.get("order") or []
    return (f'<h2 class="round">ROUND {_e(record.get("round", "?"))}</h2>'
            f'<div class="roundend">pool {float(record.get("pool_s") or 0):.2f}s · '
            f'{len(order)} agents · budget {float(record.get("each_s") or 0):.2f}s each<br>'
            f'order: {_e(" → ".join(order))}</div>')


def _reasoning(record: dict) -> str:
    return ('<div class="block reasoning"><span class="tag">reasoning</span>'
            f'<pre class="text">{_e(record.get("text", ""))}</pre></div>')


def _generation(record: dict) -> str:
    stats = (f"{record.get('tokens', 0)} chunks · reasoning {record.get('reasoning', 0)}"
             f" · ttft {record.get('ttft_s')}" if record.get("ttft_s") is not None
             else f"{record.get('tokens', 0)} chunks")
    calls = record.get("calls") or 0
    if calls:
        stats += f" · {calls} tool call(s)"
    if record.get("aborted"):
        stats += " · ABORTED"
    if record.get("empty"):
        stats += " · EMPTY (EOS)"
    if record.get("finish"):
        stats += f" · finish={record.get('finish')}"
    text = record.get("text") or "(empty response)"
    return (f'<div class="block gen"><span class="tag">generation</span>'
            f'<span class="stats">{_e(stats)}</span>'
            f'<pre class="text">{_e(text)}</pre></div>')


def _tool(record: dict) -> str:
    result = record.get("res") or {}
    failed = "error" in result
    meta = result.get("_meta") or {}
    timing = (f"elapsed {meta.get('elapsed_s')}s · remaining {meta.get('remaining_budget_s')}s"
              if meta else "")
    payload = result if not result.get("_meta") else {
        key: value for key, value in result.items() if key != "_meta"}
    return (f'<div class="block tool"><span class="tag">tool · {_e(record.get("tool", ""))}</span>'
            f'<pre class="args">{_json(record.get("args") or {})}</pre></div>'
            f'<div class="block result{" error" if failed else ""}">'
            f'<span class="tag">{"error" if failed else "result"}</span>'
            f'<pre class="payload">{_json(payload)}</pre>'
            f'<div class="meta-line">{_e(timing)}</div></div>')


def _gov(record: dict) -> str:
    return ('<div class="block gov"><span class="tag">gov</span>'
            f'<pre class="text">{_e(record.get("text", ""))}</pre></div>')


def _warn(record: dict) -> str:
    return ('<div class="block warn"><span class="tag">warn</span>'
            f'<pre class="text">{_e(record.get("text", ""))}</pre></div>')


def _turn_end(record: dict) -> str:
    ended = str(record.get("ended_by", ""))
    kind = "" if ended == "done" else f" {ended}"
    budget = float(record.get("budget_s") or 0.0)
    elapsed = float(record.get("elapsed_s") or 0.0)
    unused = max(0.0, budget - elapsed)
    note = f" · {_e(record.get('note'))}" if record.get("note") else ""
    return (f'<div class="turnend{kind}">{_e(record.get("agent", ""))}: {_e(ended)} · '
            f'{elapsed:.2f}s used · {unused:.2f}s unused · '
            f'{_e(record.get("actions", 0))} actions{note}</div></section>')


def _round_end(record: dict) -> str:
    pool = float(record.get("pool_s") or 0.0)
    wall = float(record.get("wall_s") or 0.0)
    return (f'<div class="roundend">round {_e(record.get("round", "?"))} end · '
            f'wall {wall:.2f}s of {pool:.2f}s · saved {max(0.0, pool - wall):.2f}s</div>')


def _summary(record: dict) -> str:
    rows = record.get("agents") or {}
    body = "".join(
        f"<tr><td>{_e(name)}</td><td>{_e(totals.get('actions', 0))}</td>"
        f"<td>{float(totals.get('used', 0) or 0):.2f}s</td>"
        f"<td>{float(totals.get('unused', 0) or 0):.2f}s</td>"
        f"<td>{_e(totals.get('timeouts', 0))}</td></tr>"
        for name, totals in rows.items())
    return (f'<div class="summary"><b>summary</b> · {_e(record.get("rounds", 0))} rounds · '
            f'wall {float(record.get("wall_s") or 0):.2f}s of '
            f'{float(record.get("pool_s") or 0):.2f}s'
            '<table><thead><tr><th>agent</th><th>actions</th><th>used</th>'
            f'<th>unused</th><th>timeouts</th></tr></thead><tbody>{body}</tbody></table></div>')


def _simple(record: dict) -> str:
    """Fallback: any record without a dedicated view is shown as JSON."""
    return (f'<div class="block"><span class="tag">{_e(record.get("event", "event"))}</span>'
            f'<pre class="payload">{_json(record)}</pre></div>')


VIEWS = {
    "run_start": _run_start,
    "round_start": _round_start,
    "prompt": _prompt,
    "reasoning": _reasoning,
    "gen": _generation,
    "tool": _tool,
    "gov": _gov,
    "warn": _warn,
    "turn": _turn_end,
    "round_end": _round_end,
    "summary": _summary,
}


class Renderer:
    """Append-only HTML view of the JSONL records the runner writes."""

    def __init__(self, path):
        self.path = path
        self._file = None
        self._open_turn = False

    def add(self, record: dict) -> None:
        event = str(record.get("event", ""))
        view = VIEWS.get(event)
        if view is None:
            return
        block = view(record)
        if event == "prompt":
            self._close_turn()
            self._open_turn = True
        elif event == "turn":
            self._open_turn = False
        elif event in ("run_start", "round_start", "round_end", "summary"):
            self._close_turn()
        self._write(block)

    def close(self) -> None:
        """Flush and close the file; the document needs no footer."""
        self._close_turn()
        if self._file is not None:
            self._file.close()
            self._file = None

    def _close_turn(self) -> None:
        if self._open_turn:
            self._write("</section>")
            self._open_turn = False

    def _write(self, block: str) -> None:
        if self._file is None:
            self._open()
        self._file.write(block)
        self._file.flush()

    def _open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not self.path.exists() or self.path.stat().st_size == 0
        self._file = self.path.open("a", encoding="utf-8")
        self._file.write(HEAD if fresh else '<hr class="run-sep">')
        self._file.flush()
