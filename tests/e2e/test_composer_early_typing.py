"""
Text typed before the chat list has loaded must survive the list arriving.

A project tab mounts its composer at once, but which chat it belongs to is only known when
GET /chats answers. The chat-switch effect then restores THAT chat's saved draft, and used to
overwrite whatever the operator had typed in the meantime with it (an empty string, for a
chat with no draft): the text vanished and Send stayed greyed out. On a slow link the window
is seconds wide. In CI it was the most frequent red e2e run (Dec 2026): the test helper typed
into the composer inside that window, and the send button never enabled.

The window is made deterministic here by holding the /chats response back in the page.

Run with:  venv/bin/python -m pytest tests/e2e -m e2e   (needs web/dist: cd web && npm run build)
"""
import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e

_PROJECT = "e2e-draft-early"
_TEXT = "typed before the chat list arrived"

_HOLD_CHATS = """
(([pattern, holdMs]) => {
  const re = new RegExp(pattern);
  window.__chatsReleased = false;
  const origFetch = window.fetch.bind(window);
  window.fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input.url;
    const res = await origFetch(input, init);
    if (!re.test(url)) return res;
    await new Promise(r => setTimeout(r, holdMs));
    window.__chatsReleased = true;
    return res;
  };
})(%s);
"""


def _open_with_chats_held(page) -> None:
    """Reloads with the project's /chats response held back 2 s, then opens the project."""
    page.add_init_script(_HOLD_CHATS % '["/api/projects/[^/]*draft-early[^/]*/chats$", 2000]')
    page.reload()
    page.wait_for_selector(".project-item", timeout=10_000)
    page.click(f".project-item:has-text('{_PROJECT}')")
    page.locator(".chat-textarea").wait_for(timeout=10_000)


def _wait_chats_released(page) -> None:
    page.wait_for_function("window.__chatsReleased === true", timeout=10_000)
    page.wait_for_timeout(500)  # past the chat-switch effect and the draft save


def test_text_typed_while_the_chat_list_loads_is_kept(logged_in_page):
    page = logged_in_page
    _open_with_chats_held(page)
    ta = page.locator(".chat-textarea")
    ta.fill(_TEXT)
    assert page.evaluate("window.__chatsReleased") is False, \
        "the /chats response was not held back, so the race was not exercised"

    _wait_chats_released(page)
    expect(ta).to_have_value(_TEXT)
    expect(page.locator(".chat-send-btn.btn-primary")).to_be_enabled()


def test_a_draft_lost_on_an_earlier_visit_does_not_overwrite_the_chats_own_draft(logged_in_page):
    # Text lost to the old bug stayed under the per-project fallback key, which the composer
    # restores while no chat is known. Carrying THAT into the chat would overwrite the chat's
    # own saved draft: only what the operator typed is carried, and the fallback key goes.
    page = logged_in_page
    pid, chat_id = page.evaluate("""async name => {
      const ps = (await (await fetch('/api/projects')).json()).projects;
      const id = ps.find(p => p.name === name).id;
      const chats = await (await fetch(`/api/projects/${id}/chats`)).json();
      return [id, chats.active];
    }""", _PROJECT)
    assert chat_id, "the project has no active chat, so there is no chat id to resolve to"
    page.evaluate("""([pid, cid]) => {
      localStorage.setItem(`cops.chat.draft.${pid}`, 'lost on an earlier visit');
      localStorage.setItem(`cops.chat.draft.${pid}:${cid}`, 'the chat own draft');
    }""", [pid, chat_id])

    _open_with_chats_held(page)
    _wait_chats_released(page)
    expect(page.locator(".chat-textarea")).to_have_value("the chat own draft")
    assert page.evaluate("pid => localStorage.getItem(`cops.chat.draft.${pid}`)", pid) is None
