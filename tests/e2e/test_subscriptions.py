"""The subscriptions window: add, sign in, make default, turn off, sign out and remove, all in the cockpit.

2026-12-27: the operator cancelled the plan behind Claude `main` and bought a second Codex one. The dead slot
could not be removed, a login could not be ended, and Codex and Grok were terminal work.

Claude runs against the real server with the fake CLI (tests/fake_claude_cli.py). Codex answers are
scripted in the browser: the e2e cockpit has no Codex, and the server half has its own tests
(tests/test_subscriptions.py).

Run with:  venv/bin/python -m pytest tests/e2e -m e2e -k subscriptions
"""
import json
import time

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e


@pytest.fixture
def clean_slots(logged_in_page, e2e_server):
    """Whatever a test did, the shared server is left with a signed-in, default `main` and nothing else."""
    creds = e2e_server["home"] / ".claude" / ".credentials.json"
    before = creds.read_text() if creds.exists() else None
    yield
    req, base = logged_in_page.request, f"{e2e_server['base_url']}/api/subscriptions"
    req.post(f"{base}/claude/main/off", data={"off": False})
    req.post(f"{base}/claude/main/default", data={})
    req.post(f"{base}/claude/main/rename", data={"label": "Main"})
    for p in req.get(base).json()["providers"]:
        for s in p["rows"]:
            if p["id"] == "claude" and not s["is_main"]:
                req.post(f"{base}/claude/{s['id']}/remove", data={})
    if before is not None:
        creds.write_text(before)
    else:
        # A fake expiry date must not make the next test's signed-out CLI look signed in.
        creds.unlink(missing_ok=True)


def _menu(page):
    menu = page.locator(".usage-dropdown")
    if not menu.count():
        page.locator(".usage-badge").first.click()
    expect(menu).to_be_visible()
    return menu


def _window(page):
    _menu(page).locator("[data-testid=manage-subscriptions]").click()
    window = page.locator("[data-testid=subscriptions]")
    expect(window).to_be_visible()
    return window


def test_the_limits_menu_opens_on_a_click_and_waits_for_the_operator(logged_in_page):
    """It opened on hover and vanished on the way to the row the operator was about to pick."""
    page, menu = logged_in_page, logged_in_page.locator(".usage-dropdown")
    pill = page.locator(".usage-badge").first
    pill.hover()
    page.wait_for_timeout(300)
    expect(menu).to_have_count(0)
    pill.click()
    page.mouse.move(5, 500)
    page.wait_for_timeout(300)
    expect(menu).to_be_visible()
    page.keyboard.press("Escape")
    expect(menu).to_have_count(0)
    pill.click()
    page.mouse.click(5, 500)
    expect(menu).to_have_count(0)


def test_a_claude_subscription_from_add_to_remove(clean_slots, logged_in_page, e2e_server):
    page = logged_in_page
    window = _window(page)
    claude = window.locator("[data-testid=subscriptions-claude]")
    claude.get_by_role("button", name="+ Add").click()
    claude.get_by_placeholder("Name, e.g. Personal").fill("Office")
    claude.get_by_role("button", name="Log in", exact=True).last.click()

    # The sign-in replaces the window and leads back to it.
    login = page.locator("[data-testid=account-login]")
    expect(login).to_be_visible()
    expect(window).to_have_count(0)
    login.locator("[data-testid=account-login-code]").fill("good-e2e#state")
    login.locator("[data-testid=account-login-submit]").click()
    expect(page.locator("[data-testid=account-login-done]")).to_be_visible(timeout=10_000)
    login.get_by_role("button", name="Close").click()

    office, main = (window.locator(f"[data-testid=subscription-claude-{i}]") for i in ("office", "main"))
    expect(office).to_contain_text("e2e-login@example.com")
    office.get_by_role("button", name="Make default").click()
    expect(office).to_contain_text("Default")
    expect(office.get_by_role("button", name="Remove")).to_have_count(0)

    main.get_by_role("button", name="Turn off").click()
    expect(main).to_contain_text("Not used anywhere")
    page.keyboard.press("Escape")
    expect(window).to_have_count(0)
    expect(_menu(page).locator(".rt-line-name", has_text="Main")).to_have_count(0)
    window = _window(page)
    main.get_by_role("button", name="Turn on").click()
    main.get_by_role("button", name="Make default").click()
    expect(main).to_contain_text("Default")

    office.get_by_role("button", name="Log out").click()
    office.get_by_role("button", name="Cancel").click()
    expect(office).to_contain_text("e2e-login@example.com")
    office.get_by_role("button", name="Log out").click()
    office.get_by_role("button", name="Yes, log out").click()
    expect(office).to_contain_text("Signed out")
    office.get_by_role("button", name="Remove").click()
    office.get_by_role("button", name="Yes, remove").click()
    expect(office).to_have_count(0)


def test_rename_updates_the_limits_menu_and_survives_reopening(clean_slots, logged_in_page):
    page = logged_in_page
    window = _window(page)
    row = window.locator("[data-testid=subscription-claude-main]")
    rename = row.get_by_role("button", name="Rename")
    rename.click()
    name = row.get_by_role("textbox")
    expect(name).to_have_value("Main")
    name.fill("   ")
    save = row.get_by_role("button", name="Save")
    expect(save).to_be_disabled()
    name.fill("Draft")
    row.get_by_role("button", name="Cancel").click()
    expect(row.locator(".subs-name")).to_have_text("Main")
    rename.click()
    name.press("Escape")
    expect(rename).to_be_visible()
    rename.click()
    name.fill("  Personal  ")
    save.click()
    expect(row.locator(".subs-name")).to_have_text("Personal")
    page.keyboard.press("Escape")
    expect(_menu(page)).to_contain_text("Personal")
    _window(page)
    expect(row.locator(".subs-name")).to_have_text("Personal")

    page.set_viewport_size({"width": 360, "height": 720})
    rename.click()
    name.fill("W" * 40)
    name.press("Enter")
    expect(row.locator(".subs-name")).to_have_text("W" * 40)
    assert window.evaluate("el => el.scrollWidth <= el.clientWidth")


def test_a_login_about_to_end_is_announced(clean_slots, logged_in_page, e2e_server):
    page = logged_in_page
    creds = e2e_server["home"] / ".claude" / ".credentials.json"
    creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "e2e", "subscriptionType": "max",
                                                   "refreshTokenExpiresAt": int((time.time() + 2 * 86400 + 600) * 1000)}}))
    page.request.get(f"{e2e_server['base_url']}/api/accounts/main/auth-status")
    page.reload()
    expect(page.locator(".rt-pill-ending").first).to_be_visible(timeout=15_000)
    expect(_menu(page).locator("[data-testid=account-ending-main]")).to_contain_text("Main login ends in")
    expect(_window(page).locator("[data-testid=subscription-claude-main]")).to_contain_text("Log in again to renew it")


def _slot(**kw):
    return {"id": "main", "label": "Main", "is_main": True, "default": True, "off": False, "signed_in": True,
            "email": "team@example.com", "plan": "team", "login_ends": None, "login_ends_soon": False, "problem": "",
            "twin": "", "pins": None, "stand_in": "", "standing_in": False,
            "limits": {"primary": {"status": "allowed", "utilization": 0.16, "resets_at": None, "label": "Week"}}, **kw}


@pytest.fixture
def scripted_codex(logged_in_page):
    """/api/subscriptions with a team Codex login, and a sign-in the test finishes by hand."""
    page = logged_in_page
    state = {"rows": [_slot()], "login": {"state": "waiting", "error": ""}, "calls": []}

    def answer(route):
        path, method = route.request.url.split("/api/subscriptions", 1)[1], route.request.method
        body = json.loads(route.request.post_data or "{}") if method == "POST" else {}
        state["calls"].append((path, body))
        new = {"id": "pro", "label": "Pro 100", "is_main": False, "default": False, "limits": None}
        if path == "/codex":
            state["rows"] = [_slot(), _slot(**new, signed_in=False, email="", plan="")]
        elif path == "/codex/pro/login":
            state["login"] = {"login_id": "l1", "mode": body["mode"], "url": "https://auth.openai.com/codex/device", "email": "",
                              "user_code": "ABCD-12345" if body["mode"] == "code" else "", "state": "waiting", "error": ""}
            return route.fulfill(json=state["login"])
        elif path.startswith("/login/l1"):
            if state["login"]["state"] == "done":
                state["rows"] = [_slot(), _slot(**new, email="me@example.com", plan="pro")]
            return route.fulfill(json=state["login"])
        return route.fulfill(json={"added": "pro", "providers": [
            {"id": "claude", "enabled": True, "reason": "", "can_add": True, "rows": [_slot(limits=None)]},
            {"id": "codex", "enabled": True, "reason": "", "can_add": True, "rows": state["rows"]},
            {"id": "grok", "enabled": False, "reason": "GROK_ENABLED is not true in .env", "can_add": False, "rows": []}]})
    page.route("**/api/subscriptions**", answer)
    yield state
    page.unroute("**/api/subscriptions**")


def test_a_second_codex_signs_in_with_a_code_or_a_link(scripted_codex, logged_in_page):
    page, state = logged_in_page, scripted_codex
    window = _window(page)
    expect(window.locator("[data-testid=subscriptions-grok]")).to_contain_text("GROK_ENABLED is not true")
    codex = window.locator("[data-testid=subscriptions-codex]")
    codex.get_by_role("button", name="+ Add").click()
    codex.get_by_placeholder("Name, e.g. Personal").fill("Pro 100")
    codex.get_by_role("button", name="Log in", exact=True).click()

    dialog = page.locator("[data-testid=device-login]")
    expect(dialog.locator("[data-testid=device-login-code]")).to_have_text("ABCD-12345")
    dialog.locator("[data-testid=device-login-link]").click()
    box = dialog.locator("[data-testid=device-login-address]")
    box.fill("http://localhost:1455/auth/callback?code=x")
    dialog.get_by_role("button", name="Log in", exact=True).click()
    state["login"] = {**state["login"], "state": "failed", "error": "access denied"}
    expect(dialog.locator("[data-testid=device-login-error]")).to_contain_text("access denied")

    dialog.get_by_role("button", name="Try again").click()
    expect(dialog.locator("[data-testid=device-login-code]")).to_be_visible()
    state["login"] = {**state["login"], "state": "done", "email": "me@example.com"}
    expect(dialog.locator("[data-testid=device-login-done]")).to_contain_text("me@example.com")
    dialog.get_by_role("button", name="Close").click()
    expect(window.locator("[data-testid=subscription-codex-pro]")).to_contain_text("me@example.com")
    assert ("/login/l1/link", {"url": "http://localhost:1455/auth/callback?code=x"}) in state["calls"]

    main = window.locator("[data-testid=subscription-codex-main]")
    main.get_by_role("button", name="Log out").click()
    expect(main).to_contain_text("the codex command and other programs there")
