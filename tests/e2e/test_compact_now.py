"""
The reset button of a Claude chat compacts the session in place.

A Claude chat's ↺ button used to offer "New session + handoff": a new session seeded with a
digest a Sonnet call wrote over the dialog text. Measured on five real compaction points
(2026-12-19), the CLI's own `/compact` kept 92% of the facts the next turns needed against 69%
for that digest, so `/compact` (same session) is the first choice of the dialog and the digest
is the second. This drives the whole path in a real browser: a turn that leaves a 612K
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
    compact = page.get_by_role("button", name="Compact this session")
    expect(compact).to_be_visible()
    # One dialog for every engine (spec-102): the handoff is offered again, second.
    expect(page.locator("[data-testid=session-dialog] strong")).to_have_text(
        ["Compact this session", "New session + handoff", "New session (blank)"])
    compact.click()

    # The fake engine writes the transcript only after a silent stretch: anything seen now was
    # painted by the stream. One check, no waiting into the post-turn hydrate.
    page.wait_for_selector(".chat-compact-row", timeout=10_000)
    assert page.locator(".chat-compact-row").count() == 1
    # The stream's divider carries no summary (it arrives with the next history read); a divider
    # WITH one would mean it was painted by the post-turn hydrate, i.e. the live path missed it.
    assert page.locator(".chat-compact-row button", has_text="Show summary").count() == 0
    expect(page.locator(".chat-compact-row")).to_contain_text("612K → 72K · freed 88%")
    expect(page.get_by_text(re.compile(r"(^|\s)72K\s*/\s*1M")).first).to_be_visible(timeout=2_000)
    # A command is never drawn as something the operator said.
    expect(page.locator(".chat-msg-user", has_text="/compact")).to_have_count(0)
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
    expect(row).to_contain_text("612K → 72K · freed 88%")
    # The size is the real one after the compaction, not the CLI's own 14K and not the 612K before it.
    expect(page.get_by_text(re.compile(r"(^|\s)72K\s*/\s*1M")).first).to_be_visible(timeout=5_000)
    expect(page.get_by_text(re.compile(r"612K\s*/\s*1M"))).to_have_count(0)
    row.get_by_role("button", name="Show summary").click()
    expect(page.locator(".chat-session-break-handoff", has_text="E2E_COMPACT_SUMMARY")).to_be_visible()
    # Neither the command nor the CLI's own "Compacted" stdout is an operator bubble.
    expect(page.locator(".chat-msg-user", has_text="/compact")).to_have_count(0)
    expect(page.locator(".chat-msg-user", has_text="Compacted")).to_have_count(0)
