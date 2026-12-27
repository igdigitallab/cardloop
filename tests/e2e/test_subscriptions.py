"""The subscriptions manager: a login about to end is announced in the menu, and a cancelled
subscription can be turned off for good.

2026-12-27: the operator cancelled the plan behind `main`. Its slot could not be removed, still looked
healthy, and every chat pinned to it died on its next message.

Run with:  venv/bin/python -m pytest tests/e2e -m e2e -k subscriptions
"""
import json
import time

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e


@pytest.fixture
def work_slot(logged_in_page, e2e_server):
    """A second subscription, the default one, whose login ends in two days."""
    req, base = logged_in_page.request, e2e_server["base_url"]

    def post(path, body):
        r = req.post(f"{base}{path}", data=body)
        assert r.ok, r.text()
        return r.json()

    cdir = post("/api/accounts", {"id": "work"})["account"]["config_dir"]
    assert cdir.startswith(str(e2e_server["home"])), "never the operator's own accounts"
    with open(f"{cdir}/.credentials.json", "w") as f:
        json.dump({"claudeAiOauth": {"accessToken": "e2e", "subscriptionType": "team",
                                     "refreshTokenExpiresAt": int((time.time() + 2 * 86400 + 600) * 1000)}}, f)
    post("/api/accounts/active", {"id": "work"})
    yield
    post("/api/accounts/off", {"id": "main", "off": False})
    post("/api/accounts/active", {"id": "main"})
    post("/api/accounts/remove", {"id": "work"})


def _menu(page):
    page.mouse.move(5, 500)
    page.locator(".usage-badge-wrap").first.hover()
    menu = page.locator(".usage-dropdown")
    expect(menu).to_be_visible()
    return menu


def test_turn_a_cancelled_subscription_off_and_on(work_slot, logged_in_page, e2e_server):
    page = logged_in_page
    page.reload()
    expect(page.locator(".rt-pill-ending").first).to_be_visible(timeout=15_000)
    menu = _menu(page)
    expect(menu.locator("[data-testid=account-ending-work]")).to_contain_text("work login ends in 2 days")
    expect(menu.locator(".rt-line-name", has_text="Main")).to_have_count(1)

    menu.locator("[data-testid=manage-subscriptions]").click()
    window = page.locator("[data-testid=subscriptions]")
    work, main = (window.locator(f"[data-testid=subscription-{i}]") for i in ("work", "main"))
    expect(work).to_contain_text("Default")
    expect(work).to_contain_text("ends in 2 days")
    expect(work.get_by_role("button", name="Turn off")).to_have_count(0)

    main.get_by_role("button", name="Turn off").click()
    expect(main).to_contain_text("Not used anywhere")
    expect(window.locator(".subs-msg")).to_contain_text("Main is off")
    page.keyboard.press("Escape")
    expect(window).to_have_count(0)
    expect(_menu(page).locator(".rt-line-name", has_text="Main")).to_have_count(0)

    page.locator("[data-testid=manage-subscriptions]").click()
    main.get_by_role("button", name="Turn on").click()
    expect(window.locator(".subs-msg")).to_contain_text("Main is on again")

    # The sign-in opens in place of this window, not underneath or on top of it.
    work.get_by_role("button", name="Log in again").click()
    expect(page.locator("[data-testid=account-login]")).to_be_visible()
    expect(window).to_have_count(0)
    page.keyboard.press("Escape")
    expect(page.locator("[data-testid=account-login]")).to_have_count(0)
