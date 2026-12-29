"""
The open session list stays inside the viewport.

It is portaled to <body> and anchored to its button by JS. Two ways it ran past the edge: on a
short viewport the 320px list ended below the screen, out of reach of its own scroll; and the
position was computed after the first paint, so for a frame the list sat where it had been at the
previous viewport size.

Run with:  venv/bin/python -m pytest tests/e2e -m e2e
"""
import json
import re

import pytest
from playwright.sync_api import expect

from .conftest import open_project

pytestmark = pytest.mark.e2e

_PROJECT = "e2e-sesslist"
_ROWS = 30  # the server's cap: several times taller than the list


def _seed_sessions(server: dict) -> None:
    topics = json.loads((server["app_dir"] / "data" / "topics.json").read_text())
    cwd = topics[_PROJECT]["cwd"]
    folder = server["home"] / ".claude" / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", cwd)
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(_ROWS):
        line = {"type": "user", "message": {"content": "a long first message " * 20}}
        (folder / f"e2e-sess-{i:04d}-aaaaaaaa.jsonl").write_text(json.dumps(line) + "\n")


# Keeps the list's rect in the first frame it is painted in.
_WATCH_FIRST_FRAME = """() => {
  window.__firstFrame = null
  const seen = new WeakSet()
  new MutationObserver(() => {
    const list = document.querySelector('.session-dropdown')
    if (!list || seen.has(list)) return
    seen.add(list)
    requestAnimationFrame(() => { window.__firstFrame = list.getBoundingClientRect().toJSON() })
  }).observe(document.body, { childList: true })
}"""


def _assert_inside(rect: dict, width: int, height: int, when: str) -> None:
    assert rect["left"] >= 0 and rect["top"] >= 0, f"{when} at {width}x{height}: {rect}"
    assert rect["right"] <= width and rect["bottom"] <= height, f"{when} at {width}x{height}: {rect}"


def test_session_list_stays_inside_the_viewport(logged_in_page, e2e_server):
    page = logged_in_page
    _seed_sessions(e2e_server)
    open_project(page, _PROJECT)
    page.evaluate(_WATCH_FIRST_FRAME)

    for width, height in [(1440, 900), (800, 900), (360, 740), (800, 360), (360, 360), (1440, 360)]:
        page.set_viewport_size({"width": width, "height": height})
        button = page.locator(".session-selector-btn:visible")
        expect(button).to_have_count(1)
        page.evaluate("window.__firstFrame = null")
        button.click()
        rows = page.locator(".session-dropdown-row")
        expect(rows).to_have_count(_ROWS)
        page.wait_for_function("window.__firstFrame !== null")
        _assert_inside(page.evaluate("window.__firstFrame"), width, height, "first frame")

        listbox = page.locator(".session-dropdown")
        _assert_inside(listbox.evaluate("e => e.getBoundingClientRect().toJSON()"), width, height, "settled")
        # The list scrolls inside itself down to its last row.
        rows.last.scroll_into_view_if_needed()
        last = rows.last.bounding_box()
        _assert_inside({"left": last["x"], "top": last["y"], "right": last["x"] + last["width"],
                        "bottom": last["y"] + last["height"]}, width, height, "last row")
        page.keyboard.press("Escape")
        expect(listbox).to_have_count(0)
