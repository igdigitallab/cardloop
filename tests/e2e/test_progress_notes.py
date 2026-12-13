"""
spec-100 — the notes a model writes between tool calls, in a real browser.

On the current models that text arrives as a thinking block, and the cockpit used to drop it:
the operator saw tool chips and then an answer, with the model's running commentary missing.
The fake engine's `e2e:notes` turn is tool, note, tool, a pause, reply. The note has to render
as a note (`.chat-msg-note`), exactly once, between the two tool calls and never as the reply —
while the turn is running (the stream alone), when it has finished, and again after a reload,
where it comes from the transcript instead of the stream.

Run with:  venv/bin/python -m pytest tests/e2e -m e2e
"""
import pytest
from playwright.sync_api import expect

from .conftest import open_project, send_chat

pytestmark = pytest.mark.e2e

NOTE = "NOTE_between the two commands."
REPLY = "e2e notes scenario done."

# One snapshot of the feed: positions, in document order, of the first command, the note, the
# second command and the reply (-1 = absent), and how many bubbles carry the note's text at all.
_FEED_JS = """([note, reply]) => {
  const all = Array.from(document.querySelectorAll('.chat-tool-cmd, .chat-msg-body'));
  const at = (pred) => all.findIndex(pred);
  const body = (e) => e.classList.contains('chat-msg-body');
  return {
    order: [
      at(e => e.classList.contains('chat-tool-cmd') && e.textContent.includes('echo first')),
      at(e => body(e) && e.classList.contains('chat-msg-note') && e.textContent.includes(note)),
      at(e => e.classList.contains('chat-tool-cmd') && e.textContent.includes('echo second')),
      at(e => body(e) && !e.classList.contains('chat-msg-note') && e.textContent.includes(reply)),
    ],
    bubblesWithNoteText: all.filter(e => body(e) && e.textContent.includes(note)).length,
  };
}"""


def _assert_feed(page, where: str, replied: bool) -> None:
    feed = page.evaluate(_FEED_JS, [NOTE, REPLY])
    order = feed["order"]
    if not replied:
        assert order[3] == -1, f"{where}: the reply is already there — this is not the running turn"
        order = order[:3]
    assert all(i >= 0 for i in order) and order == sorted(order) and len(set(order)) == len(order), (
        f"{where}: expected command, note, command{', reply' if replied else ''} in that order — "
        f"positions {feed['order']} (-1 = absent)")
    assert feed["bubblesWithNoteText"] == 1, (
        f"{where}: the note's text is in {feed['bubblesWithNoteText']} bubbles, expected exactly one")


def test_note_between_tool_calls_live_and_after_reload(logged_in_page):
    page = logged_in_page
    open_project(page, "e2e-notes")
    send_chat(page, "e2e:notes")

    # While the turn is running: nothing but the stream has painted the feed (the fake engine
    # writes its transcript only at the end). One snapshot, no retrying — a retry would wait
    # into the post-turn hydrate, which repaints the feed from the transcript.
    page.wait_for_selector(".chat-tool-cmd:has-text('echo second')", timeout=15_000)
    _assert_feed(page, "running turn", replied=False)

    page.wait_for_selector(f".chat-msg-assistant .chat-msg-body:has-text('{REPLY}')", timeout=20_000)
    expect(page.locator(".chat-msg-body.chat-msg-note", has_text=NOTE)).to_be_visible()
    _assert_feed(page, "finished turn", replied=True)
    # A note looks exactly like the reply: a 12px note under 15px phone text read as a second
    # font, and a muted colour as a second kind of text (operator, 2026-12-13).
    looks = page.evaluate("""([note, reply]) => {
      const look = (sel, text) => {
        const el = Array.from(document.querySelectorAll(sel)).find(e => e.textContent.includes(text));
        if (!el) return null;
        const cs = getComputedStyle(el.querySelector('p') || el);
        return [cs.fontSize, cs.fontFamily, cs.color].join(' | ');
      };
      return [look('.chat-msg-body.chat-msg-note', note),
              look('.chat-msg-assistant .chat-msg-body:not(.chat-msg-note)', reply)];
    }""", [NOTE, REPLY])
    assert looks[0] and looks[0] == looks[1], f"note {looks[0]} vs reply {looks[1]}"

    # The same picture from the transcript: the stream is gone after a reload.
    page.reload()
    page.wait_for_selector(".chat-textarea", timeout=10_000)
    page.wait_for_selector(f".chat-msg-assistant .chat-msg-body:has-text('{REPLY}')", timeout=15_000)
    expect(page.locator(".chat-msg-body.chat-msg-note", has_text=NOTE)).to_have_count(1)
    _assert_feed(page, "after reload", replied=True)
