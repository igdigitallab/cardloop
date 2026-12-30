"""A stand-in for OpenAI's Responses API on 127.0.0.1.

It lets the REAL Codex binary (the one the SDK bundles) run turns and compactions with no login, no
network and no model: the binary gets its own temp HOME/CODEX_HOME whose config names this server
as the model provider, and every proxy variable points at a dead port.
"""
from __future__ import annotations

import json
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MODEL = "gpt-6.3-astra"
RAW_WINDOW = 272_000           # the binary reports 95 % of it (258,400) as the usable window
_SMALL = 800                   # total_tokens of a request the test did not script
_HANG_SEC = 20.0


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        model: LoopbackModel = self.server.model
        body = self.rfile.read(int(self.headers.get("content-length", 0)))
        with model.lock:
            model.requests.append(body)
            number = len(model.requests)
            mode = model.modes.popleft() if model.modes else "ok"
            total = model.tokens.popleft() if mode == "ok" and model.tokens else _SMALL
        try:
            if mode in ("hang", "pause"):
                model.hanging.set()
                model.release.wait(_HANG_SEC)
                if mode == "hang":
                    return
            if mode == "fail":
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"fixture says no"}}')
                return
            self._stream(number, total)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _stream(self, number: int, total: int) -> None:
        text = f"OK {number}"
        message = {"id": f"msg_{number}", "type": "message", "role": "assistant", "status": "completed",
                   "phase": "final_answer",
                   "content": [{"type": "output_text", "text": text, "annotations": []}]}
        usage = {"input_tokens": total - 10, "output_tokens": 10, "total_tokens": total,
                 "input_tokens_details": {"cached_tokens": (total - 10) // 2},
                 "output_tokens_details": {"reasoning_tokens": 0}}
        events = [
            {"type": "response.created", "response": {"id": f"r{number}"}},
            {"type": "response.output_item.added", "item": {**message, "content": []}, "output_index": 0},
            {"type": "response.output_text.delta", "item_id": message["id"], "delta": text,
             "output_index": 0, "content_index": 0},
            {"type": "response.output_item.done", "item": message, "output_index": 0},
            {"type": "response.completed", "response": {
                "id": f"r{number}", "status": "completed", "output": [message], "usage": usage}},
        ]
        data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class LoopbackModel:
    """One server plus the Codex home that talks to it.

    ``tokens`` scripts ``total_tokens`` of the next requests, ``modes`` their behaviour
    (``ok`` | ``fail`` = HTTP 500 | ``hang`` = drop on release | ``pause`` = answer on release)."""

    def __init__(self, root: Path, *, window: int = RAW_WINDOW):
        self.lock = threading.Lock()
        self.requests: list[bytes] = []
        self.tokens: deque[int] = deque()
        self.modes: deque[str] = deque()
        self.hanging = threading.Event()
        self.release = threading.Event()
        self.home = Path(root) / "home"
        self.codex_home = self.home / ".codex"
        self.cwd = Path(root) / "project"
        for path in (self.codex_home, self.cwd):
            path.mkdir(parents=True, exist_ok=True)
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._server.model = self
        (self.codex_home / "config.toml").write_text(f"""model = "{MODEL}"
model_provider = "fixture"
model_context_window = {window}
check_for_update_on_startup = false
[model_providers.fixture]
name = "Fixture"
base_url = "http://127.0.0.1:{self._server.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
[analytics]
enabled = false
""", encoding="utf-8")
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def env(self) -> dict[str, str]:
        """What the Codex process needs on top of the inherited environment."""
        dead = "http://127.0.0.1:1"
        return {"HOME": str(self.home), "CODEX_HOME": str(self.codex_home),
                "CODEX_SQLITE_HOME": str(self.codex_home), "NO_PROXY": "localhost,127.0.0.1",
                "no_proxy": "localhost,127.0.0.1", "HTTP_PROXY": dead, "HTTPS_PROXY": dead,
                "ALL_PROXY": dead, "http_proxy": dead, "https_proxy": dead, "all_proxy": dead}

    def close(self) -> None:
        self.release.set()
        self._server.shutdown()
        self._server.server_close()
