"""
spec-080 — plan-approval card E2E (fake engine, zero SDK).

`e2e:plan` parks a REAL pending plan through the same webapp store the real engine's
gate uses, so this exercises the full stack: bus plan_ready → card render → decide POST
→ Future resolution → chat resumption, plus reload-durability mid-wait.

Locale-independent selectors: the card is the role=alertdialog containing 'Fake plan';
buttons are addressed positionally within it.
"""
import json

import pytest

from .conftest import _login, open_project, send_chat
from .test_limit_question import _project as _project_path

pytestmark = pytest.mark.e2e

CARD = "[role='alertdialog']:has-text('Fake plan')"


def _wait_card(page):
    page.wait_for_selector(CARD, timeout=15_000)
    return page.locator(CARD)


def test_plan_reject_with_feedback_then_approve(logged_in_page):
    page = logged_in_page
    open_project(page, "e2e-plan")

    # Round 1: reject with feedback
    send_chat(page, "e2e:plan")
    card = _wait_card(page)
    card.locator("button").nth(1).click()          # "Reject…" opens the feedback textarea
    card.locator("textarea").fill("needs-changes-xyz")
    card.locator("button").nth(0).click()          # "Send feedback & reject"
    page.wait_for_selector(
        ".chat-msg-assistant:has-text('PLAN_REJECTED_ACK')", timeout=15_000)
    assert "needs-changes-xyz" in page.locator(
        ".chat-msg-assistant:has-text('PLAN_REJECTED_ACK')").inner_text()
    # Card is gone after the decision
    assert page.locator(CARD).count() == 0

    # Round 2: approve
    send_chat(page, "e2e:plan")
    card = _wait_card(page)
    card.locator("button").nth(0).click()          # "Approve & execute"
    page.wait_for_selector(
        ".chat-msg-assistant:has-text('PLAN_EXEC_DONE')", timeout=15_000)
    assert page.locator(CARD).count() == 0


def test_plan_card_survives_reload(logged_in_page):
    page = logged_in_page
    open_project(page, "e2e-plan-reload")
    send_chat(page, "e2e:plan")
    _wait_card(page)

    # Mid-wait reload: the chats.json plan_id pointer + refreshPlanPrompt poll-on-mount
    # must re-pin the card without any bus event.
    page.reload()
    open_project(page, "e2e-plan-reload")
    card = _wait_card(page)

    card.locator("button").nth(0).click()          # approve
    page.wait_for_selector(
        ".chat-msg-assistant:has-text('PLAN_EXEC_DONE')", timeout=15_000)


def _toggle(page):
    """The Plan mode mark on the model button."""
    return page.locator(".composer-modelthink-btn:visible", has_text="\U0001f5fa")


def test_the_plan_toggle_is_the_chats_on_every_device(e2e_server, logged_in_page, browser):
    """A plan asked for at the desk; the phone's toggle stayed off, and a hint typed there went out as a
    normal message (GitHub #40)."""
    desk = logged_in_page
    open_project(desk, "e2e-plan-two-devices")
    context = browser.new_context()
    try:
        phone = context.new_page()
        _login(phone, e2e_server)
        open_project(phone, "e2e-plan-two-devices")
        assert _toggle(phone).count() == 0

        desk.locator(".composer-modelthink-btn:visible").click()
        desk.locator(".chat-think-option.plan-row").first.click()
        _toggle(desk).wait_for(timeout=5_000)
        desk.keyboard.press("Escape")
        assert _toggle(phone).count() == 0, "a toggle that was only moved is nobody else's business"
        send_chat(desk, "e2e:plan")
        _wait_card(desk)
        _toggle(phone).wait_for(timeout=10_000)

        # A device that comes later finds it too, with the list of chats; the approval ends it everywhere.
        phone.evaluate("localStorage.clear(); sessionStorage.clear()")
        asked: list = []
        phone.route("**/chats", lambda route: (asked.append(1), route.continue_() if len(asked) == 1 else route.abort()))
        phone.reload()
        open_project(phone, "e2e-plan-two-devices")
        _toggle(phone).wait_for(timeout=10_000)
        phone.unroute("**/chats")
        phone.reload()
        open_project(phone, "e2e-plan-two-devices")
        phone.locator(".chat-textarea").fill("thanks")          # whoever approves is done planning, draft or not
        _wait_card(phone).locator("button").nth(0).click()      # "Approve & execute"
        for page in (desk, phone):
            _toggle(page).wait_for(state="detached", timeout=10_000)

        # One that was away asks when it is back: the news is not sent twice.
        phone.route("**/activity-stream**", lambda route: route.abort())
        phone.reload()
        open_project(phone, "e2e-plan-two-devices")
        _click_toggle(desk)
        send_chat(desk, "e2e:plan")
        _wait_card(desk)
        phone.wait_for_timeout(700)
        assert _toggle(phone).count() == 0
        phone.evaluate("window.dispatchEvent(new Event('online'))")
        _toggle(phone).wait_for(timeout=10_000)
        _wait_card(desk).locator("button").nth(0).click()
        _toggle(desk).wait_for(state="detached", timeout=10_000)
    finally:
        context.close()


def _click_toggle(page):
    page.locator(".composer-modelthink-btn:visible").click()
    page.locator(".chat-think-option.plan-row").first.click()
    page.keyboard.press("Escape")


def _project(page, server, name):
    return f"{server['base_url']}{_project_path(page, server, name)}"


def _start(page, api, chat, prompt, **toggles):
    """A message from another device, or a turn the cockpit starts itself; not waited for."""
    page.evaluate("""([url, body]) => { void fetch(url, {method: 'POST',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)}) }""",
                  [f"{api}/chat", {"prompt": prompt, "chat_id": chat, **toggles}])


def _when(page, condition):
    """`wait_for_function` takes the promise of an async condition for a yes."""
    for _ in range(150):
        found = condition()
        if found:
            return found
        page.wait_for_timeout(100)
    raise AssertionError("it never happened")


def _waiting(page, api):
    return page.request.get(f"{api}/chat/queue").json()["items"]


def _idle(page, api):
    _when(page, lambda: not _waiting(page, api) and not page.request.get(f"{api}/live").json()["running"])


def _plan(page, api, chat):
    """`chat` was asked for a plan elsewhere and the first one was sent back: the planning stays open."""
    _start(page, api, chat, "e2e:plan", plan_mode=True)
    plan = _when(page, lambda: next(c for c in page.request.get(f"{api}/chats").json()["chats"] if c["id"] == chat).get("plan_id"))
    assert page.request.post(f"{api}/plan/{plan}/decide", data={"decision": "reject", "feedback": "more"}).ok
    _idle(page, api)


def _ends_elsewhere(page, api, chat):
    """The planning is over: a message sent with Plan mode off, from another device."""
    assert page.request.post(f"{api}/chat", data={"prompt": "just do it", "chat_id": chat, "plan_mode": False}).ok
    page.wait_for_timeout(500)


def test_a_late_answer_does_not_move_the_plan_toggle(logged_in_page, e2e_server):
    """A phone that comes back asks how its chats are. The answer came after the operator had gone to
    another chat, and moved the toggle there: the next hint for the plan went out as a normal message,
    with every right."""
    page = logged_in_page
    open_project(page, "e2e-plan-two-chats")
    api = _project(page, e2e_server, "e2e-plan-two-chats")
    first = page.request.get(f"{api}/chats").json()["chats"][0]["id"]
    planner = page.request.post(f"{api}/chats", data={"name": "Planner"}).json()["id"]
    page.reload()
    open_project(page, "e2e-plan-two-chats")
    planner_tab = page.locator(".chat-named-tab", has_text="Planner")
    first_tab = page.locator(".chat-named-tab", has_not_text="Planner").first
    held: list = []
    slow = [False]
    page.route("**/chats", lambda route: held.append(route) if slow[0] else route.continue_())

    def comes_back():
        slow[0] = True
        page.evaluate("window.dispatchEvent(new Event('online'))")
        page.wait_for_timeout(500)
        slow[0] = False
        return held.pop()

    # Asked before the plan was, answered after it.
    planner_tab.click()
    page.wait_for_timeout(700)
    question = comes_back()
    answer = question.fetch()
    _plan(page, api, planner)
    _toggle(page).wait_for()
    question.fulfill(response=answer)
    page.wait_for_timeout(700)
    assert _toggle(page).count() == 1

    # Asked about the chat that was in view then; the planning there has ended since.
    first_tab.click()
    _toggle(page).wait_for(state="detached")
    _plan(page, api, first)
    _toggle(page).wait_for()
    question = comes_back()
    planner_tab.click()
    page.wait_for_timeout(700)
    _ends_elsewhere(page, api, first)
    question.fulfill(response=question.fetch())
    page.wait_for_timeout(700)
    assert _toggle(page).count() == 1
    first_tab.click()
    _toggle(page).wait_for(state="detached")

    # A plan is ready there. An answer older than that took the card away, and nothing could be approved.
    page.wait_for_timeout(700)
    question = comes_back()
    answer = question.fetch()
    _start(page, api, first, "e2e:plan", plan_mode=True)
    card = _wait_card(page)
    question.fulfill(response=answer)
    page.wait_for_timeout(700)
    assert card.count() == 1
    _toggle(page).wait_for()

    # It is approved, and the operator is here again before the server has answered.
    answers: list = []
    page.route("**/decide", answers.append)
    card.locator("button").nth(0).click()       # "Approve & execute"
    page.wait_for_timeout(300)
    planner_tab.click()
    page.wait_for_timeout(500)
    answers.pop().continue_()
    _idle(page, api)
    page.wait_for_timeout(700)
    assert _toggle(page).count() == 1
    first_tab.click()
    _toggle(page).wait_for(state="detached")

    # Two messages wait there, one to be carried out and one to be planned; the first starts meanwhile.
    planner_tab.click()
    _toggle(page).wait_for()
    _start(page, api, planner, "e2e:slow")
    page.locator(".chat-msg-assistant", has_text="starting slow scenario").wait_for()
    _click_toggle(page)
    send_chat(page, "carry this out e2e:slow")
    _click_toggle(page)
    send_chat(page, "and plan that")
    first_tab.click()
    _when(page, lambda: [i["text"] for i in _waiting(page, api)] == ["and plan that"])
    page.wait_for_timeout(700)
    planner_tab.click()
    page.wait_for_timeout(700)
    assert _toggle(page).count() == 1
    _idle(page, api)

    # Switched off here and not sent yet: a look at the other chat does not switch it on again.
    _click_toggle(page)
    _toggle(page).wait_for(state="detached")
    first_tab.click()
    page.wait_for_timeout(700)
    with page.expect_response("**/chats"):
        planner_tab.click()
    page.wait_for_timeout(700)
    assert _toggle(page).count() == 0

    # A plan was asked for in the chat that is opened next, and the line is too bad to ask how it is.
    _plan(page, api, first)
    page.route("**/chats", lambda route: route.abort())
    first_tab.click()
    _toggle(page).wait_for()


def test_the_plan_toggle_is_not_switched_off_under_the_operator(logged_in_page, e2e_server):
    """What ended a planning elsewhere, or a message of one's own that had to wait, switched the toggle off
    while the next plan was being asked for: it would have been carried out instead."""
    page = logged_in_page
    open_project(page, "e2e-plan-choice")
    api = _project(page, e2e_server, "e2e-plan-choice")
    chat = page.request.get(f"{api}/chats").json()["chats"][0]["id"]
    sent: list = []
    page.on("request", lambda r: sent.append(json.loads(r.post_data)) if "msg_id" in (r.post_data or "") else None)

    # Nothing here counts on it: it follows.
    _plan(page, api, chat)
    _toggle(page).wait_for()
    _ends_elsewhere(page, api, chat)
    _toggle(page).wait_for(state="detached")

    # Switched on here, and nothing sent yet.
    _plan(page, api, chat)
    _toggle(page).wait_for()
    _click_toggle(page)
    _click_toggle(page)
    page.reload()
    open_project(page, "e2e-plan-choice")
    _toggle(page).wait_for()
    page.wait_for_timeout(700)
    _ends_elsewhere(page, api, chat)
    assert _toggle(page).count() == 1
    send_chat(page, "a plan for this")
    page.wait_for_selector(".chat-msg-assistant:has-text('ack: a plan for this')")
    assert sent[-1]["plan_mode"] is True
    _idle(page, api)
    _ends_elsewhere(page, api, chat)        # that choice was sent, so the news counts again
    _toggle(page).wait_for(state="detached")

    # A message is being written, the phone drops the page, and brings the draft back later.
    _plan(page, api, chat)
    _toggle(page).wait_for()
    page.locator(".chat-textarea").fill("a hint for the plan")
    page.wait_for_timeout(300)
    page.goto("about:blank")
    _ends_elsewhere(page, api, chat)
    page.goto(e2e_server["base_url"])
    open_project(page, "e2e-plan-choice")
    page.wait_for_timeout(700)
    assert page.locator(".chat-textarea").input_value() == "a hint for the plan"
    assert _toggle(page).count() == 1
    page.locator(".chat-textarea").fill("")

    # Two messages wait, one to be carried out and one to be planned; the first of them starts.
    _plan(page, api, chat)
    _start(page, api, chat, "e2e:slow")
    slow = page.locator(".chat-msg-assistant", has_text="starting slow scenario")
    slow.first.wait_for()
    _click_toggle(page)
    send_chat(page, "carry this out e2e:slow")
    page.evaluate("window.dispatchEvent(new Event('online'))")      # asks the server, whose plan is still open
    page.wait_for_timeout(700)
    assert _toggle(page).count() == 0
    _click_toggle(page)
    send_chat(page, "and plan that")
    assert [body["plan_mode"] for body in sent[-2:]] == [False, True]
    slow.nth(1).wait_for()
    page.wait_for_timeout(500)
    assert _toggle(page).count() == 1
    page.wait_for_selector(".chat-msg-assistant:has-text('ack: and plan that')")
    assert _toggle(page).count() == 1
