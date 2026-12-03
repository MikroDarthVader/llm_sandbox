"""Minimal streaming client for llama-server (stdlib only)."""
from __future__ import annotations

import http.client
import json
import socket
import time


def server_ok(host: str, port: int, timeout: float = 3.0) -> bool:
    """Is a llama-server answering /health? Used by run.py and the runner preflight."""
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request("GET", "/health")
            response = conn.getresponse()
            response.read()
            return response.status == 200
        finally:
            conn.close()
    except (OSError, http.client.HTTPException):
        return False


class LLMClient:
    def __init__(self, host: str, port: int):
        self.host, self.port = host, port

    def chat(self, messages, clock, max_tokens=400, sampling=None,
             on_piece=None, tools=None):
        """Stream one completion. Aborts by closing the socket when the
        turn clock expires -- llama-server cancels the task on disconnect."""
        body = {
            "messages": messages,
            "max_tokens": max_tokens,
            "stream": True,
            "cache_prompt": True,
            "chat_template_kwargs": {"enable_thinking": False},
            **(sampling or {}),
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"

        stats = {"tokens": 0, "reasoning": 0, "aborted": False, "ttft_s": None,
                 "tool_calls": [], "finish": None}
        text = []
        tcalls = []
        # The handshake must respect the turn budget too, not only the stream.
        timeout = max(0.05, clock.clamp(10.0))
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            conn.request("POST", "/v1/chat/completions",
                         body=json.dumps(body),
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}: {resp.read()[:200]!r}")
            t0 = time.monotonic()
            while True:
                left = clock.remaining()
                if left <= 0:
                    stats["aborted"] = True
                    break
                conn.sock.settimeout(min(1.0, left))
                try:
                    line = resp.readline()
                except socket.timeout:
                    continue                      # re-check the clock
                if not line:
                    break
                line = line.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    choice = json.loads(payload)["choices"][0]
                except (KeyError, IndexError, json.JSONDecodeError):
                    continue
                if choice.get("finish_reason"):
                    stats["finish"] = choice["finish_reason"]
                delta = choice.get("delta") or {}
                piece = delta.get("content") or ""
                rpiece = delta.get("reasoning_content") or ""
                if (piece or rpiece or delta.get("tool_calls")) and stats["ttft_s"] is None:
                    stats["ttft_s"] = time.monotonic() - t0
                if rpiece:
                    stats["reasoning"] += 1
                if piece:
                    stats["tokens"] += 1          # ~1 token per SSE chunk
                    text.append(piece)
                    if on_piece:
                        on_piece(piece)
                for frag in delta.get("tool_calls") or []:
                    i = frag.get("index", 0)
                    while len(tcalls) <= i:
                        tcalls.append({"id": "", "type": "function",
                                       "function": {"name": "", "arguments": ""}})
                    tc = tcalls[i]
                    if frag.get("id"):
                        tc["id"] = frag["id"]
                    fn = frag.get("function") or {}
                    tc["function"]["name"] += fn.get("name") or ""
                    tc["function"]["arguments"] += fn.get("arguments") or ""
                    if fn.get("name") or fn.get("arguments"):
                        stats["tokens"] += 1
        except (ConnectionError, http.client.HTTPException, socket.timeout) as exc:
            raise RuntimeError(f"llama-server connection failed: {exc}") from exc
        finally:
            conn.close()

        for i, tc in enumerate(tcalls):
            if not tc["id"]:
                tc["id"] = f"call_{i}"
        stats["tool_calls"] = [tc for tc in tcalls if tc["function"]["name"]]
        return "".join(text), stats