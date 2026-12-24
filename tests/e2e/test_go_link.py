"""
Links into the cockpit (web/src/lib/goLink.ts): `/?go=<project>&session=<id>`.

What a tap on an alert must do, proved in a real browser against a real cockpit:
  - signed out, the link survives the sign-in and lands on a chat holding that very session;
  - the address is spent: a reload stays put, and tapping again does not add a second chat;
  - the Android app hands the link to an already open cockpit as a `cops:intent` event - it
    switches there without reloading the page, on a phone-sized screen too;
  - a link to a project that does not exist changes nothing.

Run with:  venv/bin/python -m pytest tests/e2e -m e2e
"""
import json
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e


def _seed(server, project: str, sid: str, text: str) -> str:
    """Writes a finished session of `project`; returns the project's id in the cockpit."""
    cwd = json.loads((server["app_dir"] / "data" / "topics.json").read_text())[project]["cwd"]
    path = Path(server["home"]) / ".claude" / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", cwd) / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = "2026-10-01T00:00:00+00:00"
    path.write_text("\n".join(json.dumps(x) for x in (
        {"type": "user", "uuid": "u-1", "timestamp": ts, "message": {"role": "user", "content": f"why is {text} red"}},
        {"type": "assistant", "timestamp": ts, "message": {"role": "assistant", "content": [{"type": "text", "text": f"{text}: found the cause"}]}},
    )) + "\n", encoding="utf-8")
    return Path(cwd).name


def _chats(page, pid: str) -> dict:
    return page.evaluate("(id) => fetch(`/api/projects/${id}/chats`).then(r => r.json())", pid)


def _pid(server, project: str) -> str:
    return Path(json.loads((server["app_dir"] / "data" / "topics.json").read_text())[project]["cwd"]).name


def _layout(server, active: str) -> None:
    """The layout another device left behind: one project open and active."""
    (server["app_dir"] / "data" / "ui_state.json").write_text(json.dumps({"default": {"open": [active], "active": active}}))


def _sign_in(page, server) -> None:
    page.fill("#password", server["password"])
    page.click("button.btn-primary[type=submit]")


TAP = "(url) => window.dispatchEvent(new CustomEvent('cops:intent', {detail: {kind: 'link', value: url}}))"


def _tap(page, query: str) -> None:
    """What the Android app does with a link when the cockpit is already on screen."""
    page.evaluate(TAP, f"https://cockpit.example/?{query}")


@pytest.fixture
def desk(e2e_server, browser):
    """Opens a signed-in cockpit whose saved layout shows some OTHER project."""
    opened = []

    def open_(width=1440, storage=None):
        _layout(e2e_server, _pid(e2e_server, "e2e-golink-other"))
        ctx = browser.new_context(viewport={"width": width, "height": 860})
        opened.append(ctx)
        page = ctx.new_page()
        page.set_default_timeout(10_000)
        page.goto(e2e_server["base_url"])
        for k, v in (storage or {}).items():
            page.evaluate("([k, v]) => localStorage.setItem(k, v)", [k, v])
        _sign_in(page, e2e_server)
        page.wait_for_function("(id) => localStorage.getItem('cops.activeProject') === id",
                               arg=_pid(e2e_server, "e2e-golink-other"))
        page.wait_for_selector(".chat-textarea", state="attached")      # a phone starts on the project list
        return page
    yield open_
    for ctx in opened:
        ctx.close()


def test_link_survives_sign_in_and_is_spent_once(e2e_server, page):
    """The saved layout names another project and arrives LATE: the link must still win."""
    sid = "e2e-golink-0000-4000-8000-000000000001"
    pid = _seed(e2e_server, "e2e-golink", sid, "nightly-backup")
    _layout(e2e_server, _pid(e2e_server, "e2e-golink-other"))
    page.route("**/api/ui-state*", lambda r: (page.wait_for_timeout(1200), r.continue_()) if r.request.method == "GET" else r.continue_())
    link = f"{e2e_server['base_url']}/?go={pid}&session={sid[:18]}"
    page.goto(link)
    _sign_in(page, e2e_server)
    expect(page.get_by_text("nightly-backup: found the cause")).to_be_visible(timeout=15_000)
    page.wait_for_timeout(1500)                                  # nothing that arrives later takes it back
    expect(page.get_by_text("nightly-backup: found the cause")).to_be_visible()
    assert page.evaluate("location.search") == ""
    chats = _chats(page, pid)
    mine = [c for c in chats["chats"] if c["session_id"] == sid]
    assert len(mine) == 1 and chats["active"] == mine[0]["id"]

    page.unroute_all(behavior="ignoreErrors")
    page.goto(link)                                              # the same alert, tapped again
    expect(page.get_by_text("nightly-backup: found the cause")).to_be_visible(timeout=15_000)
    assert [c["session_id"] for c in _chats(page, pid)["chats"]].count(sid) == 1


@pytest.mark.parametrize("width", [390, 1440], ids=["phone", "desktop"])
def test_app_event_shows_the_chat_wherever_the_operator_was(e2e_server, desk, width):
    """The target project sits on its Board tab (phone) or with the chat pane folded (desktop)."""
    sid = f"e2e-golink-0000-4000-8000-00000000{width:04d}"
    word = f"layout-check-{width}"
    pid = _seed(e2e_server, "e2e-golink-app", sid, word)
    page = desk(width, {f"cops.mtab.{pid}": "board", "cops.chatCollapsed": "true"})
    page.evaluate("window.__sameDocument = true")
    _tap(page, f"go={pid}&session={sid}")
    expect(page.get_by_text(f"{word}: found the cause").first).to_be_visible(timeout=15_000)
    if width == 1440:
        assert page.locator(".project-chat-pane:visible").first.evaluate("e => e.getBoundingClientRect().width") > 200
    assert page.evaluate("window.__sameDocument") is True        # switched, not reloaded
    _tap(page, "go=no-such-project")
    expect(page.get_by_text("points to a project that is not here").first).to_be_visible()
    expect(page.get_by_text(f"{word}: found the cause").first).to_be_visible()


def test_sign_in_that_ran_out_does_not_eat_the_link(e2e_server, desk):
    sid = "e2e-golink-0000-4000-8000-000000000003"
    pid = _seed(e2e_server, "e2e-golink", sid, "expired-login")
    page = desk()
    page.context.clear_cookies()
    _tap(page, f"go={pid}&session={sid}")
    page.wait_for_selector("#password")
    _sign_in(page, e2e_server)
    expect(page.get_by_text("expired-login: found the cause")).to_be_visible(timeout=15_000)


def test_first_request_lost_is_sent_again_and_a_refusal_is_said(e2e_server, desk):
    sid = "e2e-golink-0000-4000-8000-000000000004"
    pid = _seed(e2e_server, "e2e-golink", sid, "waking-network")
    page = desk()
    lost = []
    page.route(f"**/api/projects/{pid}/chats", lambda r: (lost.append(1), r.abort())
               if r.request.method == "POST" and not lost else r.continue_())
    _tap(page, f"go={pid}&session={sid}")
    expect(page.get_by_text("waking-network: found the cause")).to_be_visible(timeout=15_000)
    assert lost == [1]
    _tap(page, f"go={pid}&session=deleted-long-ago")
    expect(page.get_by_text("Could not open the conversation from the link").first).to_be_visible()


def test_phone_that_wakes_before_its_network_keeps_the_link_and_the_session(e2e_server, desk):
    """Coming back to the app asks /api/me at the same moment the link sends its request; both are lost."""
    sid = "e2e-golink-0000-4000-8000-000000000005"
    pid = _seed(e2e_server, "e2e-golink", sid, "woke-offline")
    page = desk()
    lost = {"me": 0, "chats": 0}

    def drop(kind, method):
        def handler(route):
            if route.request.method == method and not lost[kind]:
                lost[kind] += 1
                return route.abort()
            return route.continue_()
        return handler
    page.route("**/api/me", drop("me", "GET"))
    page.route(f"**/api/projects/{pid}/chats", drop("chats", "POST"))
    page.evaluate("document.dispatchEvent(new Event('visibilitychange')); window.dispatchEvent(new Event('focus'))")
    _tap(page, f"go={pid}&session={sid}")
    expect(page.get_by_text("woke-offline: found the cause")).to_be_visible(timeout=15_000)
    assert lost["chats"] == 1 and page.locator("#password").count() == 0


def test_second_link_wins_on_the_server_too(e2e_server, desk):
    first, second = (f"e2e-golink-0000-4000-8000-00000000000{n}" for n in (6, 7))
    pid = _seed(e2e_server, "e2e-golink", first, "first-alert")
    _seed(e2e_server, "e2e-golink", second, "second-alert")
    page = desk()
    lost = []
    page.route(f"**/api/projects/{pid}/chats", lambda r: (lost.append(1), r.abort())
               if r.request.method == "POST" and not lost else r.continue_())
    _tap(page, f"go={pid}&session={first}")
    page.wait_for_timeout(150)
    _tap(page, f"go={pid}&session={second}")
    expect(page.get_by_text("second-alert: found the cause")).to_be_visible(timeout=15_000)
    page.wait_for_timeout(3500)                                  # the first link's retries have had their time
    chats = _chats(page, pid)
    assert next(c for c in chats["chats"] if c["id"] == chats["active"])["session_id"] == second
