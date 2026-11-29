"""Minimal streaming client for llama-server (stdlib only)."""
from __future__ import annotations

import http.client
import json
import socket
import time


class LLMClient:
    def __init__(self, host: str, port: int):
        self.host, self.port = host, port

    def chat(self, messages, clock, max_tokens=400, sampling=None, on_piece=None):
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
        stats = {"tokens": 0, "aborted": False, "ttft_s": None}
        text = []
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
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
                    delta = json.loads(payload)["choices"][0]["delta"]
                except (KeyError, IndexError, json.JSONDecodeError):
                    continue
                piece = delta.get("content") or ""
                if piece:
                    if stats["ttft_s"] is None:
                        stats["ttft_s"] = time.monotonic() - t0
                    stats["tokens"] += 1          # ~1 token per SSE chunk
                    text.append(piece)
                    if on_piece:
                        on_piece(piece)
        finally:
            conn.close()
        return "".join(text), stats