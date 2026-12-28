"""
The local inference backend in the cockpit (spec-092 P3, spec-099 A2), against a fake ollama.

A local model used to be drawn on the CLOUD window: "N / 1M", yellow at 500K — on a model that
silently drops the start of its prompt at 128K. The row the operator picks, its name, and the
number the meter divides by all come from the endpoint; a cloud chat keeps its own.

Run with:  venv/bin/python -m pytest tests/e2e -m e2e
"""
import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from playwright.sync_api import expect

from .conftest import (_build_app_copy, _claude_cli_env, _cockpit_process, _free_port, _login,
                       _seed_data, open_project, send_chat)

pytestmark = pytest.mark.e2e

MODEL, SMALL = "glimmer-uncensored:30b", "qwen:27b"


class _FakeOllama(BaseHTTPRequestHandler):
    def _json(self, body):
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802 - http.server's name
        self._json({"models": [{"name": SMALL, "digest": "a"}, {"name": MODEL, "digest": "b"}]})

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self._json({"parameters": "num_ctx 262144\ntop_k 64" if body["model"] == MODEL else "top_k 20"})

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def local_server(tmp_path_factory):
    ollama = ThreadingHTTPServer(("127.0.0.1", 0), _FakeOllama)
    threading.Thread(target=ollama.serve_forever, daemon=True).start()
    app_dir = tmp_path_factory.mktemp("e2e-local-app")
    _build_app_copy(app_dir)
    home = tmp_path_factory.mktemp("e2e-local-home")
    _seed_data(app_dir, {"e2e-local": tmp_path_factory.mktemp("e2e-local-proj")})
    port, password = _free_port(), "e2e-" + os.urandom(8).hex()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GROK_", "OLLAMA_", "CONTEXT_", "CODEX_"))}
    env.update({
        "COPS_NO_DOTENV": "1", "WEB_PORT": str(port), "WEB_PASSWORD": password, "E2E_FAKE_ENGINE": "1",
        "CLAUDE_AUTH_MODE": "subscription", "HOME": str(home), "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "1M",
        "OLLAMA_ENABLED": "true", "OLLAMA_BASE_URL": f"http://127.0.0.1:{ollama.server_address[1]}",
        "OLLAMA_DEFAULT_MODEL": MODEL, "OLLAMA_CONTEXT_WINDOW": "131072", "OLLAMA_LABEL": "Glimmer",
        "OLLAMA_MODEL_LABELS": f"{MODEL}=Glimmer 1.5 uncensored; {SMALL}=Qwen 27B",
    })
    env.pop("ANTHROPIC_API_KEY", None)
    _claude_cli_env(env, home, tmp_path_factory.mktemp("e2e-local-claude-bin"))
    yield from _cockpit_process(app_dir, env, port, {
        "base_url": f"http://127.0.0.1:{port}", "password": password, "app_dir": app_dir, "home": home})
    ollama.shutdown()


def _pick_runtime(page, selector: str) -> None:
    if not page.locator(".usage-dropdown").count():      # a click on an open menu closes it
        page.locator(".usage-badge").first.click()
    page.locator(f".usage-dropdown .rt-line{selector}").first.dispatch_event("mousedown")


def test_a_local_chat_is_measured_against_its_own_window(local_server, page):
    page.set_default_timeout(10_000)
    _login(page, local_server)
    open_project(page, "e2e-local")
    send_chat(page, "e2e:bigctx")
    page.wait_for_selector(".chat-msg-assistant .chat-msg-body:has-text('e2e big context reply.')")
    expect(page.get_by_text(re.compile(r"612K\s*/\s*1M")).first).to_be_visible()
    # The control for the "no banner" check below: the same size in the cloud does warn.
    expect(page.locator("[data-testid=context-banner]")).to_have_count(1)

    page.locator(".usage-badge").first.click()
    local = page.locator(".usage-dropdown .rt-line[data-runtime-key='claude::ollama']")
    expect(local).to_contain_text("Glimmer")
    if os.environ.get("E2E_SHOTS"):
        page.screenshot(path=os.path.join(os.environ["E2E_SHOTS"], "local-menu.png"))
    page.wait_for_timeout(1500)     # let the post-turn reconcile settle before switching
    _pick_runtime(page, "[data-runtime-key='claude::ollama']")
    # The switch alone moves the meter: no turn has run on the local model yet.
    expect(page.get_by_text(re.compile(r"612K\s*/\s*262K")).first).to_be_visible()
    expect(page.locator("body")).to_contain_text("Glimmer 1.5 uncensored")
    assert page.get_by_role("button", name="Dismiss context warning").count() == 0, \
        "the re-billing banner has no place in a chat that costs nothing"
    expect(page.locator("[data-testid=context-banner]")).to_have_count(0)
    page.click(".chat-session-reset:visible")
    handoff = page.get_by_role("button", name="New session + handoff", exact=True)
    expect(handoff).to_be_disabled()
    expect(handoff).to_contain_text("Not available for a local chat: the digest would send it to a cloud model.")
    expect(page.get_by_role("button", name="Compact this session", exact=True)).to_be_enabled()
    page.get_by_role("button", name="Cancel", exact=True).click()
    if os.environ.get("E2E_SHOTS"):
        page.screenshot(path=os.path.join(os.environ["E2E_SHOTS"], "local-chat.png"))

    # Back in the cloud the cockpit's own window returns.
    _pick_runtime(page, "[data-provider=claude]:not([data-runtime-key*='ollama'])")
    expect(page.get_by_text(re.compile(r"612K\s*/\s*1M")).first).to_be_visible()
