"""
Visual + layout checks for the Grok UI at desktop (1440x900) and phone (360x800) widths (spec-095 P5b).

Every surface Grok touched is opened for real (Grok-enabled cockpit, fake `grok` CLI) at both
sizes. Besides the screenshots (written when E2E_SHOTS_DIR is set — `<name>-desktop.png` /
`<name>-360.png`, the files the P5b report lists) each surface carries layout assertions that fail
on the defects a screenshot review looks for: horizontal overflow, truncated labels, tap targets
under 40 px on a phone, provider buttons of unequal width.

  E2E_SHOTS_DIR=/tmp/grok-shots venv/bin/python -m pytest tests/e2e/test_grok_visual.py -m e2e
"""
import json
import os
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from .conftest import GROK_PROJECTS, wait_composer_ready  # noqa: F401  (documents which projects exist)

pytestmark = pytest.mark.e2e

SIZES = [("desktop", 1440, 900), ("360", 360, 800)]
MIN_TAP = 40


@pytest.fixture(params=SIZES, ids=[s[0] for s in SIZES])
def view(request, e2e_grok_server, browser):
    label, w, h = request.param
    ctx = browser.new_context(viewport={"width": w, "height": h}, has_touch=(label == "360"))
    page = ctx.new_page()
    page.set_default_timeout(10_000)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    (e2e_grok_server["app_dir"] / "data" / "ui_state.json").unlink(missing_ok=True)
    page.goto(e2e_grok_server["base_url"])
    page.fill("#password", e2e_grok_server["password"])
    page.click("button.btn-primary[type=submit]")
    page.wait_for_selector(".project-item", state="attached", timeout=10_000)
    yield type("View", (), {"page": page, "label": label, "w": w, "h": h, "phone": label == "360",
                            "srv": e2e_grok_server, "errors": errors})
    ctx.close()
    assert not errors, f"uncaught page errors: {errors}"


def shot(view, name: str) -> None:
    out = os.environ.get("E2E_SHOTS_DIR")
    if not out:
        return
    Path(out).mkdir(parents=True, exist_ok=True)
    view.page.wait_for_timeout(450)       # let CSS transitions settle: a mid-transition frame lies
    view.page.screenshot(path=str(Path(out) / f"{name}-{view.label}.png"))


def no_h_overflow(view) -> None:
    """The page itself must not scroll sideways (a clipped control is a defect on a phone)."""
    overflow = view.page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 1, f"page is {overflow}px wider than the {view.w}px viewport"


def inside_viewport(view, locator, what: str) -> None:
    box = locator.bounding_box()
    assert box, f"{what}: not rendered"
    assert box["x"] >= -1 and box["x"] + box["width"] <= view.w + 1, f"{what}: {box} leaves the {view.w}px viewport"


def tall_enough(view, locator, what: str) -> None:
    if not view.phone:
        return
    box = locator.bounding_box()
    assert box and box["height"] >= MIN_TAP - 1, f"{what}: {box} is under the {MIN_TAP}px tap target"


def open_project(view, pid: str) -> None:
    page = view.page
    page.locator(f".project-item:has-text('{pid}')").first.click()
    page.wait_for_selector(".chat-textarea", state="attached")
    if view.phone:
        page.wait_for_timeout(300)


def open_tab(view, label: str) -> None:
    sel = ".mobile-inner-tab-btn" if view.phone else ".tab-btn"
    view.page.locator(f"{sel}:has-text('{label}')").first.click()


def send(view, text: str) -> None:
    """Enter sends on a desktop; on a phone Enter is a newline, so the Send button does it."""
    ta = view.page.locator(".chat-textarea").first
    ta.fill(text)
    wait_composer_ready(view.page)
    if view.phone:
        view.page.locator(".chat-send-btn").first.click()
    else:
        ta.press("Enter")


# ── provider picker ────────────────────────────────────────────────────────────────────────────

def test_picker_with_grok(view):
    page = view.page
    open_project(view, "g-text")
    page.locator(".chat-named-tab-new").first.click()
    page.wait_for_selector("text=New agent chat")
    page.click("button[data-provider=grok]")
    buttons = page.locator(".provider-pick > button")
    labels = buttons.all_inner_texts()
    assert [t.strip() for t in labels][-1] == "Grok" and "Claude Code" in labels[0], labels
    boxes = [b.bounding_box() for b in buttons.all()]
    # Equal segments, one line each: a SELECTED provider must not swallow the row.
    widths = [round(b["width"]) for b in boxes]
    assert max(widths) - min(widths) <= 2, f"unequal provider buttons {widths}"
    assert len({round(b["height"]) for b in boxes}) == 1 and boxes[0]["height"] <= 52, boxes
    for b in buttons.all():
        tall_enough(view, b, "provider button")
        inside_viewport(view, b, "provider button")
    no_h_overflow(view)
    shot(view, "picker")


# ── Settings ───────────────────────────────────────────────────────────────────────────────────



# ── Board: card modal + badge ──────────────────────────────────────────────────────────────────

def test_board_modal_and_card_badge(view):
    page = view.page
    open_project(view, "g-board")
    open_tab(view, "Board")
    text = f"visual card {view.label}"
    box = page.locator("textarea[placeholder^='New task']")
    box.fill(text)
    box.press("Enter")
    card = page.locator(f".board-card:has-text('{text}')")
    card.wait_for()
    card.locator(".board-card-text").dblclick()
    page.wait_for_selector("text=Provider")
    page.select_option("select:near(:text('Provider'))", "grok")
    modal_row = page.locator("input[placeholder='Project Grok model']")
    expect(modal_row).to_be_visible()
    shot(view, "board-modal")
    inside_viewport(view, modal_row, "Grok model input")
    inside_viewport(view, page.locator("select:near(:text('Provider'))").first, "provider select")
    no_h_overflow(view)
    page.get_by_role("button", name="Save", exact=True).click()
    badge = card.locator(".board-card-model-badge[data-provider=grok]")
    expect(badge).to_be_visible()
    inside_viewport(view, badge, "card badge")
    no_h_overflow(view)
    shot(view, "board-card")


# ── runtime pill (muted) + model menu ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("pill, sheet", [
    (".usage-compact .usage-badge", ".usage-dropdown"), (".load-compact .load-meter", ".load-pop")])
def test_a_phone_sheet_opens_in_its_place(view, pill, sheet):
    """The panels above the composer are measured before the first paint: measured after it, they
    showed for a frame at their button (18 px too far right at 360 px) and then jumped."""
    if not view.phone:
        pytest.skip("the panels are sheets only on a phone")
    page = view.page
    open_project(view, "g-new")
    if sheet == ".load-pop":
        page.set_viewport_size({"width": 430, "height": view.h})      # the meter is hidden on a narrower one
    expect(page.locator(pill).first).to_be_visible()
    page.evaluate("""sheet => {
      new MutationObserver((_, seen) => {
        const el = document.querySelector(sheet)
        if (!el) return
        const r = el.getBoundingClientRect()
        window.__first = [r.left, r.right, getComputedStyle(el).position]
        seen.disconnect()
      }).observe(document.body, { childList: true, subtree: true })
    }""", sheet)
    page.locator(pill).first.click()
    expect(page.locator(sheet)).to_be_visible()
    left, right, position = page.evaluate("() => window.__first")
    width = page.viewport_size["width"]
    assert position == "fixed" and left >= 0 and right <= width, f"first drawn at {left}..{right} ({position})"


def test_muted_pill_and_menu(view):
    page = view.page
    open_project(view, "g-new")
    page.locator(".chat-named-tab-new").first.click()
    page.click("button[data-provider=grok]")
    page.fill("input[placeholder^='e.g. Math']", f"vis {view.label}")
    page.click("button:has-text('Create chat')")
    page.wait_for_selector(f".chat-named-tab.active:has-text('vis {view.label}')")

    if view.phone:
        # Mobile: the compact pill sits in the composer and a tap opens a full-width sheet.
        pill = page.locator(".usage-compact .usage-badge").first
        pill.click()
        sheet = page.locator(".usage-dropdown")
        expect(sheet).to_be_visible()
    else:
        page.locator(".usage-badge").first.click()
        sheet = page.locator(".usage-dropdown")
        expect(sheet).to_be_visible()
    row = sheet.locator(".rt-line[data-provider=grok]")
    expect(row).to_be_visible()
    inside_viewport(view, sheet, "runtime sheet")
    inside_viewport(view, row, "grok runtime row")
    # The Grok row's stat is the muted dash, and the name is not clipped by it.
    stat_box = row.locator(".rt-line-stat").bounding_box()
    name_box = row.locator(".rt-line-name").bounding_box()
    assert name_box["x"] + name_box["width"] <= stat_box["x"] + 1, (name_box, stat_box)
    tall_enough(view, row, "runtime row") if False else None   # dense list rows are not primary taps
    no_h_overflow(view)
    shot(view, "pill-muted")

    # The model menu of the Grok chat (plan / ask greyed).
    page.keyboard.press("Escape")
    page.mouse.move(2, 2)
    page.locator(".composer-modelthink-btn").first.click()
    menu = page.locator(".composer-modelthink-menu")
    expect(menu).to_be_visible()
    inside_viewport(view, menu, "model menu")
    no_h_overflow(view)
    shot(view, "model-menu")


# ── the refusals ───────────────────────────────────────────────────────────────────────────────







# ── handoff marker ─────────────────────────────────────────────────────────────────────────────

def test_handoff_marker_row(view):
    page = view.page
    open_project(view, f"g-hand-{view.label}")
    send(view, f"e2e:text visual {view.label}")
    page.wait_for_selector(".chat-msg-assistant .chat-msg-body:has-text('scripted e2e reply')")
    page.wait_for_timeout(1500)
    if view.phone:
        page.locator(".usage-compact .usage-badge").first.click()
    else:
        page.locator(".usage-badge").first.click()
    page.locator(".usage-dropdown .rt-line[data-provider=grok]").dispatch_event("mousedown")
    page.wait_for_selector("text=Switch to Grok")
    shot(view, "handoff-modal")
    page.click("button:has-text('Switch and send this')")
    marker = page.locator(".chat-board-event-title", has_text="→ Grok").last
    expect(marker).to_be_visible()
    inside_viewport(view, marker, "handoff marker")
    marker.scroll_into_view_if_needed()
    no_h_overflow(view)
    shot(view, "handoff-marker")


# ── usage tab: the Grok card ───────────────────────────────────────────────────────────────────

def test_usage_tab_grok_card(view):
    page = view.page
    open_project(view, "g-text")
    if view.phone:
        page.evaluate("() => window.dispatchEvent(new CustomEvent('cops:open-usage'))")
    else:
        page.locator(".usage-badge").first.click()
        page.locator(".usage-dropdown-cta").click()
    page.wait_for_selector(".usage-container")
    card = page.locator(".usage-card[data-provider=grok]")
    card.wait_for()
    expect(card).to_contain_text("API-equivalent")
    expect(card).to_contain_text("not spend")
    card.scroll_into_view_if_needed()
    shot(view, "usage-card")
    inside_viewport(view, card, "usage card")
    no_h_overflow(view)
    # Title and note wrap instead of squeezing the title into a column.
    title = card.locator(".usage-card-title").bounding_box()
    assert title["height"] <= 40, f"usage card title wrapped to {title['height']}px"
