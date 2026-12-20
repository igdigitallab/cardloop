"""
The reset button of a Claude chat compacts the session in place.

A Claude chat's ↺ button used to offer "New session + handoff": a new session seeded with a
digest a Sonnet call wrote over the dialog text. Measured on five real compaction points
(2026-12-19), the CLI's own `/compact` kept 92% of the facts the next turns needed against 69%
for that digest, so the button now runs `/compact` (same session) and the digest is left to
engine switches. This drives the whole path in a real browser: a turn that leaves a 612K
context, the button, the `/compact` turn — whose divider and meter drop must come from the
stream, before the transcript exists — and the summary behind the divider after a reload.

Run with:  venv/bin/python -m pytest tests/e2e -m e2e
"""
import re

import pytest
from playwright.sync_api import expect

from .conftest import open_project, send_chat

pytestmark = pytest.mark.e2e


def test_compact_this_session_keeps_the_session_and_drops_the_meter(logged_in_page):
    page = logged_in_page
    open_project(page, "e2e-compactnow")
    send_chat(page, "e2e:bigctx")
    page.wait_for_selector(".chat-msg-assistant .chat-msg-body:has-text('e2e big context reply.')",
                           timeout=20_000)
    expect(page.get_by_text(re.compile(r"612K\s*/\s*1M")).first).to_be_visible(timeout=10_000)

    page.click(".chat-session-reset:visible")
    compact = page.get_by_role("button", name=re.compile("Compact this session"))
    expect(compact).to_be_visible()
    # The handoff digest is not offered in a Claude chat any more; a blank start still is.
    expect(page.get_by_role("button", name=re.compile("New session \\+ handoff"))).to_have_count(0)
    expect(page.get_by_role("button", name=re.compile("New session \\(blank\\)"))).to_be_visible()
    compact.click()

    page.wait_for_selector(".chat-msg-user:has-text('/compact')", timeout=10_000)
    # The fake engine writes the transcript only after a silent stretch: anything seen now was
    # painted by the stream. One check, no waiting into the post-turn hydrate.
    page.wait_for_selector(".chat-compact-row", timeout=10_000)
    assert page.locator(".chat-compact-row").count() == 1
    # The stream's divider carries no summary (it arrives with the next history read); a divider
    # WITH one would mean it was painted by the post-turn hydrate, i.e. the live path missed it.
    assert page.locator(".chat-compact-row button", has_text="Show summary").count() == 0
    expect(page.get_by_text(re.compile(r"(^|\s)14K\s*/\s*1M")).first).to_be_visible(timeout=2_000)
    # Same session: the earlier turn is still on screen, no session break was drawn.
    expect(page.locator(".chat-msg-body", has_text="e2e big context reply.")).to_be_visible()
    assert page.locator(".chat-session-break:not(.chat-compact-row)").count() == 0

    # After the turn and a reload the divider comes from the transcript, with the summary.
    page.wait_for_timeout(5_000)
    page.reload()
    page.wait_for_selector(".project-item", timeout=10_000)
    open_project(page, "e2e-compactnow")
    row = page.locator(".chat-compact-row")
    expect(row).to_have_count(1, timeout=10_000)
    # The size comes from the transcript now: the boundary line, not the 612K turn before it.
    expect(page.get_by_text(re.compile(r"(^|\s)14K\s*/\s*1M")).first).to_be_visible(timeout=5_000)
    expect(page.get_by_text(re.compile(r"612K\s*/\s*1M"))).to_have_count(0)
    row.get_by_role("button", name="Show summary").click()
    expect(page.locator(".chat-session-break-handoff", has_text="E2E_COMPACT_SUMMARY")).to_be_visible()
    # The CLI's own "Compacted" stdout is not an operator bubble.
    expect(page.locator(".chat-msg-user", has_text="Compacted")).to_have_count(0)
