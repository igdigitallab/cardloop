"""Sending on a signed-out subscription, then signing it in from the cockpit.

The bug this pins (2026-11-29): with the chat's subscription signed out, the server refused the
turn (409) — and the chat's "the stream was cut, recover from history" path then replaced the
feed with history, which held neither the message nor the reason. The message simply vanished,
and the composer had already been cleared.

Now: the refusal stays on screen with a "Log in" button, the text is back in the composer, the
login runs the CLI's own flow (tests/fake_claude_cli.py here) in a dialog, and the resend works.

Run with:  venv/bin/python -m pytest tests/e2e -m e2e -k account_login
"""
import pytest
from playwright.sync_api import expect

from .conftest import open_project, send_chat

pytestmark = pytest.mark.e2e

PROMPT = "e2e:text"


def test_signed_out_send_keeps_the_message_and_logs_in(logged_in_page, e2e_server):
    page = logged_in_page
    marker = e2e_server["home"] / ".claude" / ".fake-signed-out"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("")
    try:
        # The cockpit caches `auth status` (~90 s) and the page load already asked; a fresh read
        # is what a real sign-out looks like a minute and a half later.
        r = page.request.get(f"{e2e_server['base_url']}/api/accounts/main/auth-status")
        assert r.ok and r.json()["login_required"] is True, r.text()
        open_project(page, "e2e-acctlogin")
        send_chat(page, PROMPT)

        refusal = page.locator("[data-testid=chat-login-required]")
        expect(refusal).to_be_visible(timeout=10_000)
        expect(refusal).to_contain_text("signed out")
        # The old failure mode was a hydrate a moment AFTER the refusal — give it the time.
        page.wait_for_timeout(2_500)
        expect(refusal).to_be_visible()
        expect(page.locator(".chat-msg-user")).to_have_count(1)
        expect(page.locator(".chat-msg-user")).to_contain_text(PROMPT)
        expect(page.locator(".chat-textarea")).to_have_value(PROMPT)

        # The runtime menu knows too (polled from /api/agent-providers) — not asserted on timing,
        # the in-chat button is the path under test.
        refusal.get_by_role("button", name="Log in").click()
        dialog = page.locator("[data-testid=account-login]")
        expect(dialog).to_be_visible()
        expect(dialog.locator(".acct-login-url")).to_contain_text("https://claude.ai/oauth/authorize")

        # A wrong code: the CLI's own reason, and a fresh link on retry.
        dialog.locator("[data-testid=account-login-code]").fill("bad-code#x")
        dialog.locator("[data-testid=account-login-submit]").click()
        expect(page.locator("[data-testid=account-login-error]")).to_contain_text("wasn't accepted")
        assert marker.exists(), "a refused code must not change the login state"
        page.locator("[data-testid=account-login-retry]").click()

        dialog.locator("[data-testid=account-login-code]").fill("  good-e2e#state  ")
        dialog.locator("[data-testid=account-login-submit]").click()
        done = page.locator("[data-testid=account-login-done]")
        expect(done).to_be_visible(timeout=10_000)
        expect(done).to_contain_text("e2e-login@example.com")
        assert not marker.exists(), "the CLI's login must have run in main's config dir"
        assert (e2e_server["home"] / ".claude" / ".credentials.json").exists()
        dialog.get_by_role("button", name="Close").click()
        expect(dialog).to_have_count(0)

        # The text waiting in the composer now goes through.
        page.locator(".chat-textarea").press("Enter")
        page.wait_for_selector(
            ".chat-msg-assistant .chat-msg-body:has-text('a scripted e2e reply.')", timeout=15_000)
    finally:
        marker.unlink(missing_ok=True)
