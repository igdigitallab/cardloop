"""
spec-102 acceptance checks a person can see: A2, A11, A12, A13, A19, A20, A21, two chats of one
project, and a sub-agent's size. Same three-engine cockpit as test_context_unified.py.

Run with:  venv/bin/python -m pytest tests/e2e/test_context_behaviour.py -m e2e
"""
import re
import time

import pytest
from playwright.sync_api import expect

from . import context_support as cs
from .conftest import send_chat
from .grok_ui import create_chat

pytestmark = pytest.mark.e2e


def _settle(page, seconds: float = 6.0) -> None:
    """Long enough for a queued compaction or the post-turn history read to have happened."""
    cs.wait_idle(page)
    page.wait_for_timeout(int(seconds * 1000))
    cs.wait_idle(page)


def _compact_now(page) -> None:
    cs.open_panel(page).get_by_role("button", name="Compact now").click()


def _big(page, engine) -> None:
    cs.turn(page, "hello")
    cs.turn(page, cs.SPEC[engine]["big"])
    expect(cs.chip_label(page)).to_have_text(cs.SPEC[engine]["before"])


# ── A2 ──────────────────────────────────────────────────────────────────────────────────────────

def test_codex_compacts_typed_and_by_button_without_a_model_message(e2e_context_server, page):
    cs.start(page, e2e_context_server, "ctx-a2-codex")
    cs.watch_compact_bubbles(page)
    cs.turn(page, "hello")
    cs.turn(page, "codex:bigctx")
    seen = len(cs.codex_log(e2e_context_server))

    send_chat(page, "/compact")
    expect(cs.compact_rows(page)).to_have_count(1, timeout=20_000)
    cs.wait_idle(page)
    cs.turn(page, "codex:bigctx")
    _compact_now(page)
    expect(cs.compact_rows(page)).to_have_count(2, timeout=20_000)
    _settle(page, 3)

    log = cs.codex_log(e2e_context_server)[seen:]
    assert [r["kind"] for r in log].count("compact_start") == 2, log
    prompts = [r["prompt"] for r in log if r["kind"] == "turn"]
    assert prompts and not [p for p in prompts if "/compact" in p], prompts
    cs.assert_no_compact_bubble(page)


# ── A11 ─────────────────────────────────────────────────────────────────────────────────────────

CLIMB = {
    "claude": ("ctx:climb", "300K / 1M · 30%", "450K / 1M · 45%"),
    "codex": ("codex:climb", "150K / 258K · 58%", "200K / 258K · 77%"),
    "grok": ("grok:climb", "150K / 256K · 59%", "180K / 256K · 70%"),
}


@pytest.mark.parametrize("engine", cs.ENGINES)
def test_the_meter_moves_while_a_queued_turn_runs(e2e_context_server, page, engine):
    prompt, low, high = CLIMB[engine]
    cs.start(page, e2e_context_server, f"ctx-a11-{engine}")
    cs.turn(page, "hello")

    send_chat(page, prompt)
    expect(cs.chip_label(page)).to_have_text(low)
    send_chat(page, prompt + " again")            # busy: goes to the queue (same text would be deduped)
    queued = page.locator(".chat-queue-row")
    expect(queued).to_have_count(1)
    # The first turn ends at `high`; `low` can only come back from the queued one, while it runs.
    expect(cs.chip_label(page)).to_have_text(high, timeout=20_000)
    expect(queued).to_have_count(0, timeout=30_000)
    expect(cs.chip_label(page)).to_have_text(low, timeout=20_000)
    expect(page.locator(".chat-status-bar:visible")).to_have_count(1)
    expect(cs.chip_label(page)).to_have_text(high, timeout=20_000)
    expect(page.locator(".chat-status-bar:visible")).to_have_count(1)


def test_the_meter_moves_while_a_background_run_works(e2e_context_server, page):
    cs.start(page, e2e_context_server, "ctx-a11bg-claude")
    cs.turn(page, "ctx:bgclimb")
    expect(cs.chip_label(page)).to_have_text("300K / 1M · 30%", timeout=15_000)
    expect(page.locator(".chat-status-bar:visible")).to_have_count(1)
    expect(cs.chip_label(page)).to_have_text("450K / 1M · 45%", timeout=15_000)
    expect(page.locator(".chat-status-bar:visible")).to_have_count(1)
    _settle(page, 3)
    expect(cs.chip_label(page)).to_have_text("450K / 1M · 45%")


# ── A21 ─────────────────────────────────────────────────────────────────────────────────────────

def test_a_compaction_between_turns_shows_and_a_message_waits_for_its_own_turn(e2e_context_server, page):
    cs.start(page, e2e_context_server, "ctx-a21-claude")
    cs.watch_compact_bubbles(page)
    cs.turn(page, "hello")
    cs.turn(page, "ctx:bgcompact")
    expect(cs.runbar(page)).to_have_text("Compacting context · 612K", timeout=15_000)

    send_chat(page, "meanwhile")
    expect(page.locator(".chat-queue-row")).to_have_count(1)
    expect(page.locator(".chat-msg-assistant", has_text="e2e fake ack: meanwhile")).to_have_count(0)

    expect(cs.compact_rows(page)).to_have_count(1, timeout=20_000)
    expect(page.locator(".chat-msg-assistant", has_text="e2e fake ack: meanwhile")).to_have_count(1, timeout=20_000)
    _settle(page)
    order = page.locator("[data-testid=compact-row], .chat-msg-user, .chat-msg-assistant .chat-msg-body").all_inner_texts()
    compacted = next(i for i, t in enumerate(order) if "Context compacted" in t)
    asked = next(i for i, t in enumerate(order) if "meanwhile" in t and "ack" not in t)
    answered = next(i for i, t in enumerate(order) if "ack: meanwhile" in t)
    assert compacted < asked < answered, order
    cs.assert_no_compact_bubble(page)


# ── A12 ─────────────────────────────────────────────────────────────────────────────────────────

# A turn past each engine's early point (750K, 207K, 174K).
PAST_EARLY = {"claude": "ctx:huge", "codex": "codex:bigctx", "grok": "grok:bigctx"}


@pytest.mark.parametrize("engine", cs.ENGINES)
def test_early_compaction_is_off_by_default_then_runs_once(e2e_context_server, page, browser, engine):
    project = f"ctx-a12-{engine}"
    cs.start(page, e2e_context_server, project)
    cs.turn(page, "hello")
    cs.turn(page, PAST_EARLY[engine])
    _settle(page)
    expect(cs.compact_rows(page)).to_have_count(0)

    switch = cs.open_panel(page).get_by_role("switch", name="Compact early")
    expect(switch).to_have_attribute("aria-checked", "false")
    switch.click()
    expect(switch).to_have_attribute("aria-checked", "true")
    cs.shot(page, f"{engine}-1280-panel-early-on")

    cs.reload(page, project)
    expect(cs.open_panel(page).get_by_role("switch", name="Compact early")).to_have_attribute("aria-checked", "true")
    cs.close_panel(page)

    other_context = browser.new_context()
    try:
        other = other_context.new_page()
        cs.start(other, e2e_context_server, project)
        expect(cs.open_panel(other).get_by_role("switch", name="Compact early")).to_have_attribute(
            "aria-checked", "true")
        cs.close_panel(other)

        # Both browsers stay open: two watchers must not mean two compactions.
        cs.watch_compact_bubbles(page)
        send_chat(page, PAST_EARLY[engine])
        expect(cs.compact_rows(page)).to_have_count(1, timeout=40_000)
        expect(cs.compact_rows(page)).to_contain_text("early")
        _settle(page)
        expect(cs.compact_rows(page)).to_have_count(1)
        cs.turn(page, "and on")
        _settle(page)
        expect(cs.compact_rows(page)).to_have_count(1)
        cs.assert_no_compact_bubble(page)

        cs.reload(page, project)
        expect(cs.compact_rows(page)).to_have_count(1)
        expect(cs.compact_rows(page)).to_contain_text("early")
        cs.reload(other, project)
        expect(cs.compact_rows(other)).to_have_count(1)
    finally:
        other_context.close()


# ── A20 ─────────────────────────────────────────────────────────────────────────────────────────

def test_early_compaction_does_not_repeat_on_a_window_full_of_fixed_part(e2e_context_server, page):
    """A 200K window, 120K of it instructions: the size after a compaction (162K) is already past the
    early point (160K). Without the growth guard every later answer would compact again."""
    cs.start(page, e2e_context_server, "ctx-a20-claude")
    cs.turn(page, "hello")
    cs.open_panel(page).get_by_role("switch", name="Compact early").click()
    cs.close_panel(page)
    send_chat(page, "ctx:tightfill")
    expect(cs.compact_rows(page)).to_have_count(1, timeout=30_000)
    _settle(page)
    for text in ("one more", "and another"):
        cs.turn(page, text)
        _settle(page)
        expect(cs.compact_rows(page)).to_have_count(1)
    expect(cs.chip_label(page)).to_have_text("165K / 200K · 83%")


# ── A13 ─────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("engine", cs.ENGINES)
def test_a_reload_in_the_middle_shows_the_compaction_running(e2e_context_server, page, engine):
    project = f"ctx-a13-{engine}"
    cs.start(page, e2e_context_server, project)
    _big(page, engine)
    _compact_now(page)
    expect(cs.runbar(page)).to_have_text(re.compile("^Compacting context"))
    began = time.monotonic()
    page.wait_for_timeout(2500)

    cs.reload(page, project)
    cs.watch_compact_bubbles(page)
    expect(cs.runbar(page)).to_have_text(re.compile(r"^Compacting context · \d+K$"))
    minutes, seconds = page.locator(".chat-status-bar:visible .chat-status-time").inner_text().split(":")
    shown, passed = int(minutes) * 60 + int(seconds), time.monotonic() - began
    assert 2 <= shown <= passed + 2, f"bar says {shown}s, {passed:.1f}s have passed"
    cs.shot(page, f"{engine}-1280-reload-mid-compaction")

    expect(cs.compact_rows(page)).to_have_count(1, timeout=20_000)
    expect(cs.chip_label(page)).to_have_text(cs.SPEC[engine]["after"])
    _settle(page)
    expect(cs.compact_rows(page)).to_have_count(1)
    cs.assert_no_compact_bubble(page)


# ── A19 ─────────────────────────────────────────────────────────────────────────────────────────

FAIL = {"claude": ("/compact e2e:compactfail", {}), "codex": ("/compact", {"compact": "fail"}),
        "grok": ("/compact fail", {})}


def _assert_nothing_changed(page, engine, project, text):
    row = cs.compact_rows(page)
    expect(row).to_have_count(1, timeout=20_000)
    expect(row).to_contain_text(text)
    expect(row).to_contain_text("Nothing was changed.")
    _settle(page)                                   # the post-turn history read has run
    expect(row).to_have_count(1)
    expect(cs.chip_label(page)).to_have_text(cs.SPEC[engine]["before"])
    expect(page.locator(".chat-msg-error, .chat-error-banner")).to_have_count(0)
    cs.assert_no_compact_bubble(page)
    said = ["hello", cs.SPEC[engine]["big"]]        # each operator message once, live and reloaded
    assert _user_bubbles(page) == said
    cs.reload(page, project)
    expect(cs.compact_rows(page)).to_have_count(1)
    expect(cs.compact_rows(page)).to_contain_text(text)
    expect(cs.chip_label(page)).to_have_text(cs.SPEC[engine]["before"])
    assert _user_bubbles(page) == said


def _user_bubbles(page) -> list[str]:
    return [t.split("\n")[0] for t in page.locator(".chat-msg-user").all_inner_texts()]


def test_codex_steers_in_the_current_turn_before_and_after_reload(e2e_context_server, page):
    project = "ctx-steer-codex"
    cs.start(page, e2e_context_server, project)
    cs.turn(page, "same detail")
    send_chat(page, "codex:steer")
    expect(page.locator(".chat-feed")).to_contain_text("Checking the diff.")
    composer = page.locator(".chat-textarea")
    expect(composer).to_have_attribute("placeholder", "Add a detail to the current turn…")
    composer.fill("/compact")
    expect(page.locator(".chat-send-btn.btn-primary")).to_have_text("Queue")
    composer.fill("same detail")
    cs.shot(page, "codex-steer", page.locator(".chat-composer:visible"))
    with page.expect_response(lambda r: r.url.endswith("/chat/steer")) as ack:
        page.get_by_role("button", name="Steer", exact=True).click()
    assert ack.value.json() == {"steered": True}
    said = ["same detail", "codex:steer", "same detail"]
    expect(page.locator(".chat-msg-user")).to_have_count(3)
    assert _user_bubbles(page) == said
    expect(page.locator(".chat-msg-queued")).to_have_count(0)
    cs.reload(page, project)
    expect(cs.runbar(page)).to_be_visible()
    expect(page.locator(".chat-msg-user")).to_have_count(3)
    assert _user_bubbles(page) == said
    expect(page.locator(".chat-msg-body", has_text="Checking the diff.")).to_have_count(1)
    send_chat(page, "finish now")
    expect(page.locator(".chat-feed")).to_contain_text("Fake Codex answer 2.", timeout=15_000)
    cs.wait_idle(page)
    cs.reload(page, project)
    expect(page.locator(".chat-msg-user")).to_have_count(4)
    assert _user_bubbles(page) == said + ["finish now"]
    steers = [r for r in cs.codex_log(e2e_context_server) if r["kind"] == "steer"]
    assert [r["text"] for r in steers] == ["same detail", "finish now"]
    assert steers[0]["turn"] == steers[1]["turn"]


@pytest.mark.parametrize("engine", cs.ENGINES)
def test_a_failed_manual_compaction_keeps_the_size_and_says_so(e2e_context_server, page, engine):
    project, (command, control) = f"ctx-fail-{engine}", FAIL[engine]
    cs.start(page, e2e_context_server, project)
    cs.watch_compact_bubbles(page)
    _big(page, engine)
    cs.codex_control(e2e_context_server, **control)
    try:
        send_chat(page, command)
        expect(cs.compact_rows(page)).to_have_count(1, timeout=20_000)
        cs.shot(page, f"{engine}-1280-failed")
        _assert_nothing_changed(page, engine, project, "Compaction failed")
    finally:
        cs.codex_control(e2e_context_server)


@pytest.mark.parametrize("engine", cs.ENGINES)
def test_a_stopped_manual_compaction_keeps_the_size_and_says_so(e2e_context_server, page, engine):
    project = f"ctx-stop-{engine}"
    cs.start(page, e2e_context_server, project)
    cs.watch_compact_bubbles(page)
    _big(page, engine)
    _compact_now(page)
    expect(cs.runbar(page)).to_have_text(re.compile("^Compacting context"))
    page.wait_for_timeout(1000)
    page.locator("button:visible", has_text="Stop").last.click()
    expect(cs.compact_rows(page)).to_have_count(1, timeout=20_000)
    cs.shot(page, f"{engine}-1280-stopped")
    _assert_nothing_changed(page, engine, project, "Compaction stopped.")


# ── two chats of one project ────────────────────────────────────────────────────────────────────

# Where the meter rests after a climbing turn (the fake Grok's last request is one turn's growth on top).
AFTER_CLIMB = {"claude": "450K / 1M · 45%", "codex": "200K / 258K · 77%", "grok": "183K / 256K · 71%"}

@pytest.mark.parametrize("engine", cs.ENGINES)
def test_another_chats_turn_does_not_move_the_meter_on_screen(e2e_context_server, page, engine):
    cs.start(page, e2e_context_server, f"ctx-two-{engine}")
    _big(page, engine)
    main_label = cs.SPEC[engine]["before"]
    create_chat(page, engine, "Second")
    expect(cs.chip(page)).to_have_count(0)
    prompt, low, high = CLIMB[engine]
    cs.turn(page, "hello")

    def watch_main(seconds):
        page.click(".chat-named-tab:has-text('Main')")
        expect(cs.chip_label(page)).to_have_text(main_label)
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            assert cs.chip_label(page).inner_text() == main_label
            assert not page.locator(".chat-status-text:visible", has_text="Compacting").count()
            assert not cs.compact_rows(page).count()
            page.wait_for_timeout(400)

    send_chat(page, prompt)
    expect(cs.chip_label(page)).to_have_text(low)
    watch_main(12)
    page.click(".chat-named-tab:has-text('Second')")
    expect(cs.chip_label(page)).to_have_text(AFTER_CLIMB[engine])
    cs.wait_idle(page)

    _compact_now(page)
    expect(cs.runbar(page)).to_have_text(re.compile("^Compacting context"))
    watch_main(10)
    page.click(".chat-named-tab:has-text('Second')")
    expect(cs.compact_rows(page)).to_have_count(1)
    expect(cs.chip_label(page)).not_to_have_text(AFTER_CLIMB[engine])


# ── sub-agents ──────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("engine,prompt", [("claude", "ctx:subagent"), ("codex", "codex:subagent")])
def test_the_run_bar_shows_a_sub_agents_size_as_it_grows(e2e_context_server, page, engine, prompt):
    project = f"ctx-sub-{engine}"
    cs.start(page, e2e_context_server, project)
    cs.turn(page, "hello")
    send_chat(page, prompt)
    agents = page.locator(".chat-runbar-chip:visible", has_text="⚙")
    agents.click()
    size = page.locator(".chat-runbar-agent-size")
    if engine == "codex":
        expect(page.locator(".chat-runbar-agent-desc")).to_have_text("review_diff")
        expect(size).to_have_count(0)
    expect(size).to_have_text("· 45K")
    if engine == "codex":
        cs.reload(page, project)
        agents.click()
        expect(agents).to_contain_text("1/1")
        expect(page.locator(".chat-msg-user", has_text=prompt)).to_have_count(1)
        expect(page.locator(".chat-msg-body", has_text="Checking the diff.")).to_have_count(1)
    cs.shot(page, f"{engine}-1280-subagent")
    expect(size).to_have_text("· 90K", timeout=15_000)
    expect(cs.chip_label(page)).not_to_contain_text("90K")     # never the parent's meter
    if engine == "codex":
        for status, count in [("completed", "0/1"), ("running", "1/1"), ("stopped", "0/1")]:
            expect(page.locator(f".chat-runbar-agent-row [aria-label={status}]")).to_be_visible(timeout=10_000)
            expect(agents).to_contain_text(count)


# ── A7: the feed after two compactions ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("engine", cs.ENGINES)
def test_two_compactions_keep_every_message_and_both_dividers(e2e_context_server, page, engine):
    """The real Grok CLI rewrites its history file on a compaction: the feed must not lose what was said."""
    project, big = f"ctx-a7-{engine}", cs.SPEC[engine]["big"]
    cs.start(page, e2e_context_server, project)
    said = ["first thing", big, "second thing", big + " again", "third thing"]
    for index, text in enumerate(said):
        cs.turn(page, text)
        if index in (1, 3):
            done = cs.compact_rows(page).count()
            _compact_now(page)
            expect(cs.compact_rows(page)).to_have_count(done + 1, timeout=20_000)
            cs.wait_idle(page)
    _settle(page, 3)

    cs.reload(page, project)
    expect(cs.compact_rows(page)).to_have_count(2)
    assert _user_bubbles(page) == said
    order = page.locator("[data-testid=compact-row], .chat-msg-user").all_inner_texts()
    assert [("|" if "Context compacted" in t else t.split("\n")[0]) for t in order] == [
        said[0], said[1], "|", said[2], said[3], "|", said[4]]
    expect(page.locator(".chat-feed")).not_to_contain_text("unverified")
