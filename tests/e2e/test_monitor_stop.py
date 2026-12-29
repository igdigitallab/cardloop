"""
A background task is stopped from the monitors panel.

A running row carries Stop (it used to carry an x that only hid the row, leaving the process
alive), a finished one the x. An agent's work is lost with it, so agents and workflows ask first;
a monitor or a shell stops at once.

The scripted engine starts no background tasks, so the rows and the two answers are served by
page.route: what the server does with a stop is tests/test_spec089_stop_agents.py.

Run with:  venv/bin/python -m pytest tests/e2e -m e2e
"""
import json
from urllib.parse import urlparse

import pytest
from playwright.sync_api import expect

from .conftest import open_project

pytestmark = pytest.mark.e2e

_PROJECT = "e2e-monstop"


def _row(mid: str, kind: str, label: str, status: str = "running") -> dict:
    return {"id": mid, "kind": kind, "label": label, "status": status,
            "started": 0, "ts": 0, "tail": "", "agent": None}


def _serve(page, rows: list, refuse: "tuple[str, ...]" = ()) -> list:
    """Serves `rows` as the project's monitors and returns the log of what the page asked for.
    A stop of a row in `refuse` gets the server's 504."""
    calls: list = []

    def handle(route):
        request = route.request
        path = urlparse(request.url).path.split("/monitors", 1)[1]
        if request.method == "GET" and not path:
            return route.fulfill(json={"monitors": rows})
        calls.append(f"{request.method} {path}")
        if path.strip("/").split("/")[0] in refuse:
            return route.fulfill(status=504, body=json.dumps({"error": "Claude did not confirm the stop"}))
        return route.fulfill(json={"ok": True, "stopped": True, "via": "sdk"})

    page.route("**/api/projects/*/monitors**", handle)
    return calls


def _named(page, label: str):
    return page.locator(".mon-row").filter(has=page.locator(f".mon-label:text-is('{label}')"))


def test_running_rows_stop_and_finished_rows_dismiss(logged_in_page):
    page = logged_in_page
    calls = _serve(page, [
        _row("m1", "monitor", "watch the log"),
        _row("b1", "bash", "npm run dev"),
        _row("a1", "agent", "review the diff"),
        _row("w1", "workflow", "audit", status="stopping"),
        _row("a2", "agent", "old search", status="done"),
    ], refuse=("b1",))
    open_project(page, _PROJECT)
    expect(page.locator(".mon-row")).to_have_count(5)  # an agent at work opens the panel

    for label in ("watch the log", "npm run dev", "review the diff", "audit"):
        row = _named(page, label)
        expect(row.get_by_role("button", name="Stop", exact=True)).to_have_count(1)
        expect(row.get_by_role("button", name="Dismiss monitor")).to_have_count(0)
    finished = _named(page, "old search")
    expect(finished.get_by_role("button", name="Stop", exact=True)).to_have_count(0)
    expect(finished.get_by_role("button", name="Dismiss monitor")).to_have_count(1)
    expect(_named(page, "audit").get_by_role("button", name="Stop", exact=True)).to_be_disabled()

    # A monitor stops at once.
    _named(page, "watch the log").get_by_role("button", name="Stop", exact=True).click()
    expect(page.get_by_role("dialog")).to_have_count(0)
    _wait(page, lambda: calls == ["POST /m1/stop"])

    # A failed stop is said on the row, and the button can be pressed again.
    shell = _named(page, "npm run dev")
    shell.get_by_role("button", name="Stop", exact=True).click()
    expect(shell.get_by_role("alert")).to_have_text("Stop failed: Claude did not confirm the stop")
    expect(shell.get_by_role("button", name="Stop", exact=True)).to_be_enabled()

    # An agent asks first; Cancel stops nothing.
    agent = _named(page, "review the diff")
    agent.get_by_role("button", name="Stop", exact=True).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("In-progress work is interrupted.")
    dialog.get_by_role("button", name="Cancel").click()
    expect(dialog).to_have_count(0)
    assert calls == ["POST /m1/stop", "POST /b1/stop"]
    agent.get_by_role("button", name="Stop", exact=True).click()
    dialog.get_by_role("button", name="Stop", exact=True).click()
    _wait(page, lambda: calls == ["POST /m1/stop", "POST /b1/stop", "POST /a1/stop"])

    finished.get_by_role("button", name="Dismiss monitor").click()
    expect(page.locator(".mon-row")).to_have_count(4)
    _wait(page, lambda: calls[-1] == "DELETE /a2")


def test_stop_agents_covers_a_monitor(logged_in_page):
    page = logged_in_page
    _serve(page, [_row("m1", "monitor", "watch the log")])
    open_project(page, _PROJECT)
    page.locator(".mon-panel-head").click()  # no agent: the panel starts closed
    page.get_by_role("button", name="stop agents").click()
    expect(page.get_by_role("dialog")).to_contain_text(
        "Stop every running sub-agent, Workflow task and monitor for this project? "
        "In-progress work is interrupted.")


def test_shells_alone_offer_no_stop_agents(logged_in_page):
    page = logged_in_page
    _serve(page, [_row("b1", "bash", "npm run dev")])
    open_project(page, _PROJECT)
    expect(page.locator(".mon-panel-head")).to_be_visible()
    expect(page.get_by_role("button", name="stop agents")).to_have_count(0)


def test_stop_is_as_easy_to_tap_as_dismiss_on_a_phone(logged_in_page, e2e_server, browser):
    context = browser.new_context(viewport={"width": 360, "height": 740}, has_touch=True, is_mobile=True,
                                  storage_state=logged_in_page.context.storage_state())
    try:
        page = context.new_page()
        (e2e_server["app_dir"] / "data" / "ui_state.json").unlink(missing_ok=True)
        _serve(page, [
            _row("a1", "agent", "a very long description of what this agent was asked to do " * 3),
            _row("a2", "agent", "old search", status="done"),
        ])
        page.goto(e2e_server["base_url"])
        open_project(page, _PROJECT)
        stop = page.get_by_role("button", name="Stop", exact=True).bounding_box()
        dismiss = page.get_by_role("button", name="Dismiss monitor").bounding_box()
        assert stop["width"] >= dismiss["width"] >= 36 and stop["height"] >= 32, (stop, dismiss)
        row = page.locator(".mon-head-row").first.bounding_box()
        assert stop["x"] + stop["width"] <= row["x"] + row["width"] <= 360, (stop, row)
        assert page.locator(".mon-head-row").first.evaluate("e => e.scrollWidth <= e.clientWidth")
        page.screenshot(path=str(e2e_server["scratch"] / "monitor-stop-360.png"))
    finally:
        context.close()


def _wait(page, condition, timeout_ms: int = 5_000) -> None:
    """Waits for the page's requests to reach the route handler."""
    for _ in range(timeout_ms // 50):
        if condition():
            return
        page.wait_for_timeout(50)
    assert condition()
