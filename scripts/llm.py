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


def api_status(host: str, port: int, api_key: str = "", timeout: float = 3.0) -> int:
    """HTTP status of an authenticated GET /v1/models, or 0 when unreachable.

    The status carries the whole verdict a launcher needs: 200 means the server
    is up and the token is accepted, 401/403 means it is keyed but our token is
    missing or stale, and 0 means nothing listens on the port.
    """
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request("GET", "/v1/models", headers=headers)
            response = conn.getresponse()
            response.read()
            return response.status
        finally:
            conn.close()
    except (OSError, http.client.HTTPException):
        return 0


class LLMClient:
    def __init__(self, host: str, port: int, api_key: str = ""):
        self.host, self.port = host, port
        self.api_key = api_key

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
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        stats = {"tokens": 0, "reasoning": 0, "reasoning_text": "", "aborted": False,
                 "ttft_s": None, "tool_calls": [], "finish": None}
        text: list[str] = []
        reason: list[str] = []
        calls: list[dict] = []
        # Handshake and stream are bounded only by the turn budget: there is no
        # separate per-read cap. A socket timeout therefore means the turn clock
        # expired, not that the server is slow; the caller does not retry it.
        conn = http.client.HTTPConnection(self.host, self.port,
                                          timeout=max(0.05, clock.remaining()))
        try:
            conn.request("POST", "/v1/chat/completions",
                         body=json.dumps(body), headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                detail = response.read()[:200]
                hint = (" - the world predates api-key auth: re-deploy it so its "
                        "setup.json carries the llama-server token"
                        if response.status in (401, 403) else "")
                raise RuntimeError(f"HTTP {response.status}: {detail!r}{hint}")
            started = time.monotonic()
            while True:
                left = clock.remaining()
                if left <= 0:
                    stats["aborted"] = True
                    break
                if conn.sock is not None:
                    conn.sock.settimeout(max(0.05, left))
                try:
                    line = response.readline()
                except socket.timeout:
                    stats["aborted"] = True
                    break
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
                reason_piece = delta.get("reasoning_content") or ""
                if (piece or reason_piece or delta.get("tool_calls")) \
                        and stats["ttft_s"] is None:
                    stats["ttft_s"] = time.monotonic() - started
                if reason_piece:
                    stats["reasoning"] += 1
                    reason.append(reason_piece)
                if piece:
                    stats["tokens"] += 1          # ~1 token per SSE chunk
                    text.append(piece)
                    if on_piece:
                        on_piece(piece)
                for fragment in delta.get("tool_calls") or []:
                    index = fragment.get("index", 0)
                    while len(calls) <= index:
                        calls.append({"id": "", "type": "function",
                                      "function": {"name": "", "arguments": ""}})
                    call = calls[index]
                    if fragment.get("id"):
                        call["id"] = fragment["id"]
                    function = fragment.get("function") or {}
                    call["function"]["name"] += function.get("name") or ""
                    call["function"]["arguments"] += function.get("arguments") or ""
                    if function.get("name") or function.get("arguments"):
                        stats["tokens"] += 1
        except (ConnectionError, http.client.HTTPException, OSError) as exc:
            raise RuntimeError(f"llama-server connection failed: {exc}") from exc
        finally:
            conn.close()

        for index, call in enumerate(calls):
            if not call["id"]:
                call["id"] = f"call_{index}"
        stats["tool_calls"] = [call for call in calls if call["function"]["name"]]
        stats["reasoning_text"] = "".join(reason)
        return "".join(text), stats
