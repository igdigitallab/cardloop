"""
spec-102 A17: the meter, its panel, the banner, the dialog and the compaction row on a desktop, a
narrow desktop split (900 and 800 px) and a 360 px phone, dark and light, for all three engines.

Run with:  venv/bin/python -m pytest tests/e2e/test_context_layout.py -m e2e
Pictures:  E2E_SHOTS=<dir> (one per engine, theme, width and state).
"""
import pytest
from playwright.sync_api import expect

from . import context_support as cs

pytestmark = pytest.mark.e2e

SIZES = {1280: 800, 900: 700, 800: 700, 360: 740}

_INSIDE_VIEWPORT = """el => { const r = el.getBoundingClientRect()
    return r.left >= 0 && r.top >= 0 && r.right <= innerWidth + 0.5 && r.bottom <= innerHeight + 0.5 }"""

# Every visible descendant stays inside the box, and no text in it is cut off sideways.
_NOTHING_SPILLS = """el => { const box = el.getBoundingClientRect(), bad = []
    for (const e of [el, ...el.querySelectorAll('*')]) {
        const r = e.getBoundingClientRect()
        if (!r.width || !r.height) continue
        const name = e.tagName.toLowerCase() + '.' + e.className
        if (r.left < box.left - 1 || r.right > box.right + 1) bad.push(name + ' sticks out')
        if (e.scrollWidth > e.clientWidth + 1 && getComputedStyle(e).overflowX !== 'visible') bad.push(name + ' is cut')
    }
    return bad }"""

# Nothing paints over the panel: sample points of its visible box hit the panel itself.
_ON_TOP = """el => { const r = el.getBoundingClientRect(), pop = el.closest('.ctx-pop').getBoundingClientRect()
    const top = Math.max(r.top, pop.top), bottom = Math.min(r.bottom, pop.bottom), covered = []
    for (const fx of [0.03, 0.25, 0.5, 0.75, 0.97]) for (const fy of [0.03, 0.3, 0.6, 0.97]) {
        const x = r.left + r.width * fx, y = top + (bottom - top) * fy
        const hit = document.elementFromPoint(x, y)
        if (!hit || !hit.closest('.ctx-pop')) covered.push([Math.round(x), Math.round(y), hit && hit.className])
    }
    return covered }"""


def _no_page_overflow(page):
    assert page.evaluate("() => document.documentElement.scrollWidth - innerWidth") <= 0


def _inside_chat(page, locator):
    wrap = page.locator(".chat-wrap:visible").bounding_box()
    box = locator.bounding_box()
    assert box and box["x"] >= wrap["x"] - 0.5 and box["x"] + box["width"] <= wrap["x"] + wrap["width"] + 0.5, (box, wrap)


@pytest.mark.parametrize("engine", cs.ENGINES)
def test_nothing_overflows_at_any_width_or_theme(e2e_context_server, page, engine):
    project = f"ctx-a17-{engine}"
    cs.start(page, e2e_context_server, project)
    cs.turn(page, "hello")
    cs.turn(page, cs.SPEC[engine]["big"])

    def look(theme, width, state):
        page.set_viewport_size({"width": width, "height": SIZES[width]})
        page.wait_for_timeout(300)
        tag = f"{engine}-{width}-{theme}-{state}"
        _no_page_overflow(page)
        chip = cs.chip(page)
        expect(chip).to_have_count(1)
        _inside_chat(page, chip)
        assert chip.evaluate(_NOTHING_SPILLS) == [], tag
        return tag, chip

    for theme in ("dark", "light"):
        page.set_viewport_size({"width": 1280, "height": 800})
        page.evaluate("t => localStorage.setItem('cops.theme', t)", theme)
        cs.reload(page, project)
        assert page.evaluate("document.documentElement.getAttribute('data-theme')") == theme
        for width in SIZES:
            tag, chip = look(theme, width, "closed")
            expect(chip.locator(".ctx-label")).to_have_text(
                cs.SPEC[engine]["before"].split("· ")[1] if width == 360 else cs.SPEC[engine]["before"])
            banner = page.locator("[data-testid=context-banner]:visible")
            expect(banner).to_have_count(1)
            _inside_chat(page, banner)
            assert banner.evaluate(_NOTHING_SPILLS) == [], tag
            cs.shot(page, tag)

            panel = cs.open_panel(page)
            assert panel.evaluate(_NOTHING_SPILLS) == [], tag
            pop = page.locator(".ctx-pop")
            assert pop.evaluate(_INSIDE_VIEWPORT), (tag, pop.bounding_box())
            assert panel.evaluate(_ON_TOP) == [], tag
            cs.shot(page, f"{engine}-{width}-{theme}-panel")
            last = panel.get_by_role("button", name="New session…")
            last.scroll_into_view_if_needed()
            assert last.evaluate(_INSIDE_VIEWPORT), tag

            last.click()
            dialog = page.locator("[data-testid=session-dialog]")
            expect(dialog).to_be_visible()
            page.wait_for_timeout(300)                  # the sheet slides in on a phone
            assert dialog.evaluate(_NOTHING_SPILLS) == [], tag
            for choice in cs.CHOICES:
                button = dialog.get_by_role("button", name=choice, exact=True)
                button.scroll_into_view_if_needed()
                assert button.evaluate(_INSIDE_VIEWPORT), (tag, choice)
            cs.shot(page, f"{engine}-{width}-{theme}-dialog")
            dialog.get_by_role("button", name="Cancel", exact=True).click()

    # The compaction row, on the narrowest split and on the phone, in both themes.
    page.set_viewport_size({"width": 1280, "height": 800})
    cs.open_panel(page).get_by_role("button", name="Compact now").click()
    row = cs.compact_rows(page)
    page.set_viewport_size({"width": 360, "height": 740})
    running = page.locator(".chat-status-bar:visible")
    expect(running).to_contain_text("Compacting context")
    _no_page_overflow(page)
    cs.shot(page, f"{engine}-360-light-compacting")
    expect(row).to_have_count(1, timeout=20_000)
    cs.wait_idle(page)
    for theme in ("light", "dark"):
        page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)
        for width in SIZES:
            tag, _ = look(theme, width, "compacted")
            _inside_chat(page, row)
            assert row.evaluate(_NOTHING_SPILLS) == [], tag
            cs.shot(page, tag)


@pytest.mark.parametrize("engine", cs.ENGINES)
def test_every_control_of_the_session_bar_stays_in_view_on_a_narrow_split(e2e_context_server, page, engine):
    """The meter shares its row with the model pill and the two chat buttons: none may be pushed
    past the edge of the chat pane (where only an unmarked sideways scroll would reach it)."""
    cs.start(page, e2e_context_server, f"ctx-a17-{engine}")
    cs.turn(page, cs.SPEC[engine]["big"])
    for width in (900, 800):
        page.set_viewport_size({"width": width, "height": 700})
        page.wait_for_timeout(300)
        wrap = page.locator(".chat-wrap:visible").bounding_box()
        for control in page.locator(".chat-session-right button:visible").all():
            box = control.bounding_box()
            assert box["x"] + box["width"] <= wrap["x"] + wrap["width"] + 0.5, (
                width, control.get_attribute("aria-label"), box, wrap)
