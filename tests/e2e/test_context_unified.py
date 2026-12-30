"""
spec-102: one context meter and one compaction, for every engine (acceptance A1).

ONE function holds the assertions and runs for Claude, Codex and Grok. What differs per engine is
data (context_support.SPEC): the sizes and windows, and the two panel rows only Claude has a value
for. Nothing branches on the engine.

Run with:  venv/bin/python -m pytest tests/e2e/test_context_unified.py -m e2e
"""
import re

import pytest
from playwright.sync_api import expect

from . import context_support as cs

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("engine", cs.ENGINES)
def test_one_meter_one_compaction(e2e_context_server, page, engine):
    spec, project = cs.SPEC[engine], f"ctx-a1-{engine}"
    cs.start(page, e2e_context_server, project)
    cs.watch_compact_bubbles(page)

    # No session yet: no chip, on any engine.
    expect(cs.chip(page)).to_have_count(0)
    cs.turn(page, "hello")
    cs.turn(page, spec["big"])

    # The chip.
    expect(cs.chip_label(page)).to_have_text(spec["before"])
    assert cs.LABEL_RE.match(cs.chip_label(page).inner_text())
    expect(cs.chip(page)).to_have_attribute("aria-label", "Context: " + spec["before"])
    expect(cs.chip(page).locator(".ctx-notch")).to_have_count(1)
    cs.shot(page, f"{engine}-1280-chip")

    # The panel.
    panel = cs.open_panel(page)
    expect(panel.locator(".ctx-head-value")).to_have_text(spec["before"])
    rows = cs.rows(page)
    assert list(rows) == spec["rows"], rows
    assert rows["Compacts by itself"] == spec["compacts_at"]
    assert re.fullmatch(r"~[\d.]+K tokens", rows["Until auto-compact"]), rows
    assert re.fullmatch(r"\+\d+K", rows["Since last answer"]), rows
    assert panel.locator(".ctx-act-name").all_inner_texts() == cs.ACTIONS
    expect(panel.get_by_role("button", name="Compact now")).to_be_enabled()
    expect(panel.get_by_role("switch", name="Compact early")).to_have_attribute("aria-checked", "false")
    expect(panel).to_contain_text("Context is only what the model re-reads.")
    cs.shot(page, f"{engine}-1280-panel")

    # Compact now, and the run bar while it runs.
    panel.get_by_role("button", name="Compact now").click()
    expect(cs.runbar(page)).to_have_text(re.compile(r"^Compacting context · \d+K$"))
    expect(page.locator(".chat-status-bar:visible .chat-status-time")).to_have_text(re.compile(r"^\d+:\d\d$"))
    expect(page.locator(".chat-status-silence")).to_have_count(0)
    cs.shot(page, f"{engine}-1280-compacting")

    # The divider and the lower meter.
    row = cs.compact_rows(page)
    expect(row).to_have_count(1, timeout=20_000)
    expect(row).to_contain_text("Context compacted")
    expect(row).to_contain_text(re.compile(spec["change"]))
    expect(row).to_contain_text("same session")
    expect(cs.chip_label(page)).to_have_text(spec["after"])
    cs.wait_idle(page)
    expect(row).to_have_count(1)
    cs.assert_no_compact_bubble(page)
    cs.shot(page, f"{engine}-1280-compacted")
    live_details = re.search(spec["change"], row.inner_text()).group(0)

    # The same numbers after a reload.
    cs.reload(page, project)
    cs.watch_compact_bubbles(page)
    row = cs.compact_rows(page)
    expect(row).to_have_count(1)
    expect(row).to_contain_text(live_details)
    expect(cs.chip_label(page)).to_have_text(spec["after"])
    expect(page.locator(".chat-msg-assistant", has_text=re.compile("reply|answer")).first).to_be_visible()
    cs.assert_no_compact_bubble(page)
    cs.shot(page, f"{engine}-1280-reloaded")
    cs.open_panel(page)
    assert cs.rows(page)["Last compaction"] == "on request · " + live_details.split(" · ")[0]
    cs.shot(page, f"{engine}-1280-result")
    page.keyboard.press("Escape")

    # The same dialog, from the panel and from the reset button.
    for opener in (lambda: cs.open_panel(page).get_by_role("button", name="New session…").click(),
                   lambda: page.locator(".chat-session-reset:visible").click()):
        opener()
        dialog = page.locator("[data-testid=session-dialog]")
        expect(dialog).to_be_visible()
        assert dialog.locator(".ctx-choice strong").all_inner_texts() == cs.CHOICES
        for name in cs.CHOICES:
            expect(dialog.get_by_role("button", name=name, exact=True)).to_be_enabled()
        expect(dialog).to_contain_text(f"{spec['name']} summarizes the earlier messages")
        cs.shot(page, f"{engine}-1280-dialog")
        dialog.get_by_role("button", name="Cancel", exact=True).click()
        expect(dialog).to_have_count(0)
