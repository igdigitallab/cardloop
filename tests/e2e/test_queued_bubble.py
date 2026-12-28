"""A message queued mid-turn: the rest of the running answer is drawn below its bubble. When it
runs, that bubble (found by the send's id) moves right above its own answer. It is not drawn a
second time (spec-102 review).
"""
import pytest

from .conftest import open_project, send_chat

pytestmark = pytest.mark.e2e

SECOND = "the second one"
ACK = f"e2e fake ack: {SECOND}"

# Every state the feed goes through, not only the last: the post-turn re-read of history repairs a
# wrong order a moment later, so a look at the end would not see it.
RECORD = """() => {
  window.__feeds = []
  const read = () => window.__feeds.push([...document.querySelectorAll('.chat-msg')].map(e => ({
    user: e.classList.contains('chat-msg-user'), text: e.innerText })))
  new MutationObserver(read).observe(document.body, { subtree: true, childList: true, characterData: true })
}"""


def test_a_message_queued_mid_turn_is_drawn_once_above_its_own_answer(logged_in_page):
    page = logged_in_page
    open_project(page, "e2e-queued-bubble")
    send_chat(page, "e2e:slow first")
    page.wait_for_selector(".chat-msg-assistant:has-text('starting slow scenario')", timeout=10_000)
    page.evaluate(RECORD)
    send_chat(page, SECOND)                       # busy: queued, the first answer goes on
    page.wait_for_selector(".chat-queue-panel .chat-queue-text", timeout=5_000)
    page.wait_for_selector(f".chat-msg-assistant .chat-msg-body:has-text('{ACK}')", timeout=20_000)
    page.wait_for_selector(".chat-queue-panel", state="detached", timeout=5_000)

    feeds = page.evaluate("() => window.__feeds")
    mine = lambda row: row["user"] and SECOND in row["text"]
    assert max(sum(map(mine, feed)) for feed in feeds) == 1, "the queued bubble was drawn twice"
    answered = [feed for feed in feeds if any(not r["user"] and ACK in r["text"] for r in feed)]
    assert answered
    for feed in answered:
        at = next(i for i, r in enumerate(feed) if not r["user"] and ACK in r["text"])
        assert mine(feed[at - 1]), [(r["user"], r["text"][:40]) for r in feed]
    # the whole first answer stays above it
    last = feeds[-1]
    first_rows = [i for i, r in enumerate(last) if "long silence" in r["text"] and not r["user"]]
    assert first_rows and max(first_rows) < next(i for i, r in enumerate(last) if mine(r))
