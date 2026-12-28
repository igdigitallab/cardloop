"""Codex readings in a private cockpit. No login or model call."""
import json
import os

import pytest
from playwright.sync_api import expect

from .conftest import (
    _build_app_copy, _claude_cli_env, _cockpit_process, _free_port, _login, _seed_data, open_project, send_chat,
)

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def context_server(tmp_path_factory):
    root = tmp_path_factory.mktemp("context")
    app, home, cwd = root / "app", root / "home", root / "demo"
    home.mkdir()
    cwd.mkdir()
    _build_app_copy(app)
    _seed_data(app, {"demo": cwd})
    (app / "data" / "chats.json").write_text(json.dumps({"demo": {"active": "aaaaaa", "chats": [
        {"id": "aaaaaa", "provider": "codex", "name": "Main", "model": "gpt-test", "codex_thread_id": "test-thread"},
    ]}}))
    with (app / "codex_engine.py").open("a") as f:
        f.write("""
async def provider_info(**kwargs):
    return {"provider": "codex", "enabled": True, "available": True, "authenticated": True,
            "models": [{"value": "gpt-test", "label": "GPT Test"}], "capabilities": {"chat": True, "compact": True, "early_compact": True}}
import time
def refresh_rate_limits(*a, **kw):
    pass
async def list_threads(**kw):
    return [{"id": "test-thread", "preview": "Test thread"}]
async def read_thread(tid):
    return {"thread": {"id": tid, "turns": [{"items": items}]}}
items = [{"type": "userMessage", "content": [{"type": "text", "text": "Check the tests."}]},
         {"type": "agentMessage", "text": "The tests passed."}]
async def run_codex_engine(**kw):
    yield {"type": "context", **context_fields(240000, 258400)}
    await asyncio.sleep(2)
    yield {"type": "context", **context_fields(24218, 258400)}
    yield {"type": "compact_start", "trigger": "auto", "pre_tokens": 240000, "started_at": time.time()}
    yield {"type": "compact", "trigger": "auto", "post_tokens": 24218, "pre_tokens": 240000,
           "post_approx": False, "duration_ms": 1000, "item_id": "compaction-1"}
    await asyncio.sleep(2)
    items.extend([{"type": "contextCompaction", "id": "compaction-1", "startedAtMs": 1000, "completedAtMs": 2000},
                  {"type": "agentMessage", "text": "Finished."}])
    _append_usage(kw["ctx"]["DATA"], thread_id="test-thread", model="gpt-test", project_name="demo",
                  entrypoint="chat", session_key="demo", duration_ms=4000,
                  usage={"total_tokens": 24218, "context_window": 258400})
    yield {"type": "text", "text": "Finished."}
    yield {"type": "result", "thread_id": "test-thread", **context_fields(24218, 258400)}
""")
    (app / "data" / "codex_usage.jsonl").write_text(json.dumps({
        "thread_id": "test-thread", "total_tokens": 221473, "context_window": 258400,
    }) + "\n")
    port, password = _free_port(), os.urandom(16).hex()
    env = dict(PATH=os.environ["PATH"], HOME=str(home), COPS_NO_DOTENV="1", WEB_PORT=str(port),
               WEB_PASSWORD=password, E2E_FAKE_ENGINE="1", CODEX_ENABLED="true", SDK_UPDATE_CHECK="0")
    _claude_cli_env(env, home, root)
    yield from _cockpit_process(app, env, port, {
        "base_url": f"http://127.0.0.1:{port}", "password": password, "app_dir": app, "home": home})


def test_codex_meter_survives_reload_and_drops_mid_turn(context_server, page):
    page.set_default_timeout(10000)
    _login(page, context_server)
    open_project(page, "demo")
    meter = page.locator("[data-testid=context-meter]:visible")
    expect(meter).to_contain_text("221K / 258K · 86%")
    assert meter.evaluate("e => e.getBoundingClientRect().right <= innerWidth")
    meter.click()
    panel = page.locator("[data-testid=context-panel]")
    expect(panel.locator(".ctx-row", has_text="Free")).to_contain_text("37K")          # 258,400 - 221,473
    page.keyboard.press("Escape")
    expect(page.get_by_text("86% of context used", exact=False)).to_be_visible()
    if os.environ.get("E2E_SHOTS"):
        page.locator(".chat-session-bar").screenshot(path=os.path.join(os.environ["E2E_SHOTS"], "codex-meter.png"))
    page.click(".session-selector-btn")
    expect(page.locator(".session-dropdown-item.active")).to_contain_text("221K")
    page.keyboard.press("Escape")
    page.click(".chat-session-reset:visible")
    expect(page.get_by_text("Codex summarizes the earlier messages", exact=False)).to_be_visible()
    page.get_by_role("button", name="Cancel", exact=True).click()

    page.set_viewport_size({"width": 360, "height": 740})
    expect(meter).to_contain_text("86%")
    meter.click()
    expect(panel).to_contain_text("221K / 258K · 86%")
    box = page.locator(".ctx-pop").bounding_box()
    assert box and box["x"] >= 0 and box["x"] + box["width"] <= 360
    if os.environ.get("E2E_SHOTS"):
        page.screenshot(path=os.path.join(os.environ["E2E_SHOTS"], "codex-mobile.png"))
    page.keyboard.press("Escape")

    page.set_viewport_size({"width": 1280, "height": 800})
    expect(meter).to_contain_text("221K / 258K · 86%")
    send_chat(page, "Continue.")
    expect(meter).to_contain_text("240K / 258K · 93%")
    expect(meter).to_contain_text("24K / 258K · 9%")
    expect(page.locator(".chat-compact-row")).to_have_count(1)
    expect(page.locator(".chat-compact-row")).to_contain_text("240K → 24K · freed 90%")
    expect(page.get_by_text("of context used", exact=False)).to_have_count(0)
    expect(page.locator(".chat-msg-body", has_text="Finished.")).to_be_visible()
    page.reload()
    open_project(page, "demo")
    expect(meter).to_contain_text("24K / 258K · 9%")
    expect(page.locator(".chat-compact-row")).to_have_count(1)

    # A real reset in the private cockpit. Scroll-back still contains the previous session
    # but its tokens must no longer light the meter or the warning.
    page.click(".chat-session-reset:visible")
    page.get_by_role("button", name="New session + handoff").click()
    expect(page.locator(".chat-session-break:not(.chat-compact-row)")).to_contain_text("handoff summary carried over")
    expect(meter).to_have_count(0)
    expect(page.get_by_text("of context used", exact=False)).to_have_count(0)
