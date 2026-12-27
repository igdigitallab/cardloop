"""A multi-subscription menu, isolated CLI homes and no model calls."""
import json
import os
import time

import pytest
from playwright.sync_api import expect

from .conftest import _build_app_copy, _claude_cli_env, _cockpit_process, _free_port, _login, _seed_data, open_project

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def menu_server(tmp_path_factory):
    root = tmp_path_factory.mktemp("menu")
    app, home, cwd = root / "app", root / "home", root / "demo"
    home.mkdir()
    cwd.mkdir()
    _build_app_copy(app)
    _seed_data(app, {"demo": cwd})
    data = app / "data"
    (data / "codex_accounts.json").write_text(json.dumps({"active": "pro", "accounts": {"pro": {"label": "Pro 100"}}}))
    for directory in (home / ".codex", home / ".codex-accounts" / "pro"):
        directory.mkdir(parents=True)
        (directory / "auth.json").write_text(json.dumps({"tokens": {"refresh_token": "fake"}}))
    (data / "chats.json").write_text(json.dumps({"demo": {"active": "aaaaaa", "chats": [
        {"id": "aaaaaa", "provider": "codex", "name": "Main", "model": "gpt-test", "codex_thread_id": "11111111-1111-1111-1111-111111111111"},
        {"id": "bbbbbb", "provider": "codex", "name": "Other", "model": "gpt-test"},
    ]}}))
    with (app / "codex_engine.py").open("a") as f:
        f.write("""
async def provider_info(**kwargs):
    return {"provider": "codex", "enabled": True, "available": True, "authenticated": True,
            "models": [{"value": "gpt-test", "label": "GPT Test"}], "capabilities": {"chat": True}}
def refresh_rate_limits(*a, **kw):
    pass
async def read_thread(*a, **kw):
    return {"thread": {"id": "11111111-1111-1111-1111-111111111111", "turns": []}}
""")
    port, password = _free_port(), os.urandom(16).hex()
    env = dict(PATH=os.environ["PATH"], HOME=str(home), COPS_NO_DOTENV="1", WEB_PORT=str(port), WEB_PASSWORD=password,
               E2E_FAKE_ENGINE="1", CLAUDE_AUTH_MODE="subscription", CODEX_ENABLED="true", SDK_UPDATE_CHECK="0")
    _claude_cli_env(env, home, root)
    yield from _cockpit_process(app, env, port, {
        "base_url": f"http://127.0.0.1:{port}", "password": password, "app_dir": app, "home": home})


def _usage():
    now = time.time()

    def window(label, percent, hours):
        return {"status": "allowed", "utilization": percent / 100, "resets_at": now + hours * 3600, "label": label}

    return {"now": now, "account": "main", "limits": {
        "five_hour": window("5 hours", 32, 2.3), "seven_day": window("Week", 26, 86),
        "seven_day_fable": window("Fable", 11, 86)},
        "codex_accounts": [
            {"id": "pro", "label": "Pro 100", "active": True, "plan_type": "prolite", "ts": now,
             "limits": {"primary": window("Week", 1, 150)}},
            {"id": "main", "label": "Main", "active": False, "plan_type": "team", "ts": now,
             "limits": {"primary": window("5-hour window", 0, 3.8), "secondary": window("Week", 16, 55)}}]}


def test_menu_and_chat_pick(menu_server, page):
    def providers(route):
        data = route.fetch().json()
        claude = data["providers"][0]
        claude["accounts"][0].update(label="Work", plan="team")
        claude["backends"].append({"id": "ollama", "label": "Glimmer (local)", "models": [], "available": True})
        data["providers"].append({"provider": "grok", "available": True, "enabled": True, "models": [], "capabilities": {}})
        route.fulfill(json=data)

    page.route("**/api/agent-providers", providers)
    page.route("**/api/usage", lambda r: r.fulfill(json=_usage()))
    page.emulate_media(color_scheme="dark")
    _login(page, menu_server)
    open_project(page, "demo")
    menu = page.locator(".usage-dropdown")
    for width, height in [(1280, 800), (360, 640), (320, 540), (1280, 800)]:
        page.set_viewport_size({"width": width, "height": height})
        badge = page.locator(".usage-badge:visible").first
        expect(badge).to_contain_text("1%")
        badge.click()
        expect(menu).to_be_visible()
        expect(menu.locator(".rt-line")).to_have_count(5)
        expect(menu.locator(".rt-line.selected")).to_contain_text("Codex · Pro 100")
        expect(menu.locator(".rt-line.selected .rt-window")).to_have_count(1)
        expect(menu.locator(".rt-line.selected .rt-window")).to_contain_text("Weekly")
        main = menu.locator('[data-runtime-key="codex:main:"]')
        expect(main.locator(".rt-used")).to_have_text(["0%", "16%"])
        expect(menu.locator('[data-runtime-key="claude:main:"] .rt-used')).to_have_text(["32%", "26%", "11%"])
        expect(menu.locator('[data-provider="grok"]')).to_contain_text("limits not reported")
        expect(menu.locator("[data-testid=manage-subscriptions]")).to_be_in_viewport()
        assert menu.evaluate("""e => {
            const r = e.getBoundingClientRect()
            return r.top >= 0 && r.bottom <= innerHeight && r.left >= 0 && r.right <= innerWidth &&
                   [...e.querySelectorAll('.rt-list, .rt-line')].every(el => el.scrollWidth <= el.clientWidth)
        }""")
        if os.environ.get("E2E_SHOTS"):
            menu.screenshot(path=os.path.join(os.environ["E2E_SHOTS"], f"menu-{width}.png"))
        page.keyboard.press("Escape")

    badge.click()
    main.click()
    expect(page.get_by_text("Switch to Codex · Main")).to_be_visible()
    page.get_by_role("button", name="Switch without it").click()
    expect(badge).to_contain_text("0%")
    page.reload()
    expect(badge).to_contain_text("0%")
    badge.click()
    expect(main).to_have_attribute("aria-selected", "true")
    menu.locator("[data-testid=manage-subscriptions]").click()
    slot = page.locator("[data-testid=subscription-codex-main]")
    slot.get_by_role("button", name="Rename").click()
    slot.locator("input").fill("Personal")
    if os.environ.get("E2E_SHOTS"):
        slot.screenshot(path=os.path.join(os.environ["E2E_SHOTS"], "rename.png"))
    slot.get_by_role("button", name="Save").click()
    expect(slot.locator(".subs-name")).to_have_text("Personal")
    page.keyboard.press("Escape")
    badge.click()
    expect(main).to_contain_text("Codex · Personal")
    expect(main.locator(".rt-used")).to_have_text(["0%", "16%"])
    data = menu_server["app_dir"] / "data"
    first, other = json.loads((data / "chats.json").read_text())["demo"]["chats"]
    assert first["codex_account"] == "main" and first["rotated_from"]["session_id"] == "11111111-1111-1111-1111-111111111111"
    assert not first.get("codex_thread_id") and not other.get("codex_account")
    assert json.loads((data / "codex_accounts.json").read_text())["active"] == "pro"


def test_many_accounts_and_long_names_stay_inside_a_phone(menu_server, page):
    extra = [{"id": f"extra-{n}", "label": f"{n}" + "X" * 39, "available": True, "active": False, "plan": "team"}
             for n in range(12)]

    def providers(route):
        data = route.fetch().json()
        codex = next(p for p in data["providers"] if p["provider"] == "codex")
        codex["accounts"].extend(extra)
        route.fulfill(json=data)

    page.route("**/api/agent-providers", providers)
    page.route("**/api/usage", lambda r: r.fulfill(json=_usage()))
    _login(page, menu_server)
    open_project(page, "demo")
    page.set_viewport_size({"width": 360, "height": 640})
    page.locator(".usage-badge:visible").first.click()
    menu = page.locator(".usage-dropdown")
    rows = menu.locator(".rt-line[data-provider=codex]")
    expect(rows).to_have_count(14)
    rows.last.scroll_into_view_if_needed()
    expect(rows.last).to_be_in_viewport()
    assert menu.locator(".rt-list").evaluate("el => el.scrollTop > 0 && el.clientWidth >= el.scrollWidth")
    expect(menu.locator("[data-testid=manage-subscriptions]")).to_be_in_viewport()
    extra.clear()
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(rows).to_have_count(2)
    expect(menu.locator(".rt-line.selected")).to_be_in_viewport()
