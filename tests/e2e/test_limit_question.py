"""A turn the usage limit cut off: the chat asks whether to go on after the reset (spec-051). The
question belongs to that chat, outlives a reload with its time, and goes once the chat has gone on or
somebody has answered in another window."""
import re

import pytest
from playwright.sync_api import expect

from .conftest import open_project, send_chat

pytestmark = pytest.mark.e2e

QUESTION = "[role=alertdialog][aria-label='Continue after rate limit']"
TIME = re.compile(r"resets ~(\w+ )?\d\d:\d\d")


def _api(page, server, method, path, body=None):
    r = page.request.fetch(f"{server['base_url']}{path}", method=method, data=body)
    assert r.ok, (path, r.status, r.text())
    return r.json()


def _project(page, server, name):
    """Its id is the folder's name, which pytest numbers."""
    found = _api(page, server, "GET", "/api/projects")
    rows = found if isinstance(found, list) else found["projects"]
    return f"/api/projects/{next(p['id'] for p in rows if p['name'] == name)}"


def test_the_question_stays_with_the_chat_that_was_cut_off(logged_in_page, e2e_server):
    page = logged_in_page
    project = _project(page, e2e_server, "e2e-limit")
    open_project(page, "e2e-limit")
    question = page.locator(QUESTION)
    send_chat(page, "e2e:limit go")
    expect(question).to_contain_text(TIME)

    first = _api(page, e2e_server, "GET", f"{project}/chats")["active"]
    _api(page, e2e_server, "POST", f"{project}/chats", {"name": "second"})
    page.reload()
    page.locator(".chat-named-tab", has_text="second").click()
    page.wait_for_selector(".chat-named-tab.active:has-text('second')")
    page.wait_for_timeout(600)
    expect(question).to_have_count(0)
    page.locator(".chat-named-tab:not(.active):not(.chat-named-tab-new)").first.click()
    expect(question).to_contain_text(TIME)

    # answered on the phone
    (rec,) = _api(page, e2e_server, "GET", "/api/deferred?status=awaiting_confirmation")
    assert rec["chat_id"] == first
    _api(page, e2e_server, "POST", f"/api/deferred/{rec['id']}/confirm", {"decision": "yes"})
    expect(question).to_have_count(0)


def test_a_sleeping_phone_finds_the_question_when_it_wakes(logged_in_page, e2e_server):
    """The question is announced once; a page whose stream was cut has missed it."""
    page = logged_in_page
    page.route("**/activity-stream*", lambda route: route.abort())
    page.reload()
    open_project(page, "e2e-limit-asleep")
    page.wait_for_timeout(500)
    chat = f"{e2e_server['base_url']}{_project(page, e2e_server, 'e2e-limit-asleep')}/chat"
    assert page.request.post(chat, data={"prompt": "e2e:limit go"}).ok
    question = page.locator(QUESTION)
    expect(question).to_have_count(0)
    wakes = "() => document.dispatchEvent(new Event('visibilitychange'))"
    page.evaluate(wakes)
    expect(question).to_contain_text(TIME)

    # and so it is with the answer: it went on showing a question that "No" no longer answered
    (rec,) = [r for r in _api(page, e2e_server, "GET", "/api/deferred?status=awaiting_confirmation")
              if r["project"] == "e2e-limit-asleep"]
    _api(page, e2e_server, "POST", f"/api/deferred/{rec['id']}/confirm", {"decision": "no"})
    page.evaluate(wakes)
    expect(question).to_have_count(0)

    # asked again, and the chat goes on without an answer
    page.unroute("**/activity-stream*")
    page.reload()
    send_chat(page, "e2e:limit again")
    expect(question).to_be_visible()
    send_chat(page, "e2e:text go on")
    expect(question).to_have_count(0, timeout=15_000)
