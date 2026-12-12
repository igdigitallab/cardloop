"""A completion wake is sent only for completions the model was not already told about.

The synthetic "[auto-continue]" turn was built for a CLI that dropped a task notification
arriving mid-turn. The CLI this cockpit runs now delivers most of them itself: as a turn of its
own when the session is idle (a `type:user` line with `origin.kind == "task-notification"`) or
mid-turn as a `queued_command` attachment. Waking on those repeats what the model just heard,
re-reads the whole context to do it, and spends the per-episode wake budget that a truly
undelivered completion then cannot get.

A line in the transcript is not enough on its own, and each rule below has a test:
  - it must be the COMPLETION (a terminal <status>) — a Monitor's progress events travel the
    same way under the same task id;
  - it must be THIS completion — not older than the monitor flip it would answer;
  - the model must have answered it — an assistant line after it; until then the completion
    stays pending, and after _WAKE_CONFIRM_MAX_SEC it is woken for.

The record shapes are the ones CLI 2.1.332 writes (keys as in real transcripts; every id, path
and summary here is invented). To re-count on a newer CLI: for each `<task-id>` in a
`queue-operation` enqueue row of a cockpit session (`"entrypoint":"sdk-py"`), look for a
delivery line in one of the two shapes; what is left over is what the wake still has to cover.
"""
import json
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import webapp

SID = "11111111-2222-4333-8444-555555555555"


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(epoch)) + ".000Z"


def _notification_xml(task_id: str, tool_use_id: str = "toolu_01AAA", status: "str | None" = "completed") -> str:
    status_line = f"<status>{status}</status>\n" if status else ""
    return (f"<task-notification>\n<task-id>{task_id}</task-id>\n"
            f"<tool-use-id>{tool_use_id}</tool-use-id>\n"
            f"<output-file>/tmp/x/tasks/{task_id}.output</output-file>\n"
            f"{status_line}<summary>Agent \"Review\" finished</summary>\n"
            "</task-notification>")


def _enqueued(task_id, at, **kw):
    """The CLI put the notification in its input queue. Not a delivery."""
    return {"type": "queue-operation", "operation": "enqueue", "timestamp": _iso(at),
            "sessionId": SID, "content": _notification_xml(task_id, **kw)}


def _mid_turn(task_id, at, **kw):
    """Handed to the model at a step boundary of the running turn."""
    return {"parentUuid": "p-1", "isSidechain": False, "type": "attachment",
            "attachment": {"type": "queued_command", "prompt": _notification_xml(task_id, **kw),
                           "commandMode": "task-notification",
                           "origin": {"kind": "task-notification", "producer": "session-task"},
                           "rowSource": "recorded", "timestamp": _iso(at)},
            "rendered": True, "renderedRole": "user", "entrypoint": "sdk-py",
            "sessionId": SID, "timestamp": _iso(at), "uuid": "u-att", "version": "2.1.332"}


def _native_wake(task_id, at, **kw):
    """Opened a turn of its own while the session was idle."""
    return {"parentUuid": "p-2", "isSidechain": False, "type": "user",
            "origin": {"kind": "task-notification", "producer": "session-task", "runId": "r-1"},
            "message": {"role": "user", "content": _notification_xml(task_id, **kw)},
            "promptSource": "queue", "entrypoint": "sdk-py", "sessionId": SID,
            "timestamp": _iso(at), "uuid": "u-user", "version": "2.1.332"}


def _monitor_event(task_id, at):
    """A Monitor's progress event: same channel, same task id, no <status>, no tool-use id."""
    row = _mid_turn(task_id, at)
    row["attachment"]["prompt"] = (f"<task-notification>\n<task-id>{task_id}</task-id>\n"
                                   "<event>build: 3 of 9 targets done</event>\n</task-notification>")
    return row


def _assistant(at, sidechain=False):
    """The model said or did something at `at`."""
    return {"parentUuid": "p-3", "isSidechain": sidechain, "type": "assistant",
            "message": {"role": "assistant", "model": "claude-opus-5-5",
                        "content": [{"type": "text", "text": "ok"}]},
            "entrypoint": "sdk-py", "sessionId": SID, "timestamp": _iso(at), "uuid": "u-asst"}


def _write(path: Path, rows) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows), encoding="utf-8")
    return path


T0 = 1_800_000_000.0


# ─────────────────────────── reading the transcript ───────────────────────────

def test_mid_turn_attachment_and_native_wake_are_deliveries(tmp_path):
    p = _write(tmp_path / "s.jsonl", [
        _mid_turn("agent-mid", T0 + 5, tool_use_id="toolu_01MID"),
        _native_wake("shell-idle", T0 + 9, tool_use_id="toolu_01IDLE"),
        _assistant(T0 + 12),
    ])
    delivered, last_assistant = webapp._delivered_task_notifications(p)
    assert delivered == {"agent-mid": T0 + 5, "toolu_01MID": T0 + 5,
                         "shell-idle": T0 + 9, "toolu_01IDLE": T0 + 9}
    assert last_assistant == T0 + 12


def test_enqueued_only_is_not_a_delivery(tmp_path):
    p = _write(tmp_path / "s.jsonl", [_enqueued("lost1", T0)])
    assert webapp._delivered_task_notifications(p) == ({}, 0.0)


def test_a_monitor_progress_event_is_not_a_completion(tmp_path):
    """A Monitor streams events under its own task id through the same channel. If its final
    notification is lost, the last event must not pass for it — the wake is the only thing
    that would tell the model the monitor is over."""
    p = _write(tmp_path / "s.jsonl", [_monitor_event("mon-1", T0), _assistant(T0 + 1)])
    delivered, _ = webapp._delivered_task_notifications(p)
    assert delivered == {}
    rec = {"id": "mon-1", "kind": "monitor", "status": "done", "ts": T0 + 8}
    assert webapp._wake_rec_delivery(rec, delivered, T0 + 1) == ("no", 0.0)


@pytest.mark.parametrize("status", ["completed", "failed", "stopped", "killed"])
def test_every_terminal_status_is_a_completion(tmp_path, status):
    p = _write(tmp_path / "s.jsonl", [_mid_turn("t1", T0, status=status)])
    assert "t1" in webapp._delivered_task_notifications(p)[0]


def test_text_that_merely_quotes_a_notification_is_not_a_delivery(tmp_path):
    xml = _notification_xml("quoted1")
    p = _write(tmp_path / "s.jsonl", [
        # a tool result that printed a transcript line
        {"type": "user", "timestamp": _iso(T0),
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t",
                                                  "content": xml}]}},
        # the operator pasting one
        {"type": "user", "timestamp": _iso(T0), "message": {"role": "user", "content": xml}},
        # a recorded API request that carries the whole conversation
        {"type": "api-request-blob", "timestamp": _iso(T0), "body": {"messages": [xml]},
         "note": "task-notification queued_command"},
        # an attachment of another kind
        {"type": "attachment", "timestamp": _iso(T0),
         "attachment": {"type": "nested_memory", "prompt": xml}},
    ])
    assert webapp._delivered_task_notifications(p)[0] == {}


def test_latest_delivery_wins_and_untimed_lines_are_ignored(tmp_path):
    untimed = _mid_turn("again1", T0)
    untimed.pop("timestamp")
    p = _write(tmp_path / "s.jsonl", [
        _native_wake("again1", T0 + 10), _mid_turn("again1", T0 + 900), untimed])
    assert webapp._delivered_task_notifications(p)[0]["again1"] == T0 + 900


def test_a_sub_agents_own_assistant_lines_do_not_count_as_an_answer(tmp_path):
    p = _write(tmp_path / "s.jsonl", [_mid_turn("t1", T0), _assistant(T0 + 5, sidechain=True)])
    assert webapp._delivered_task_notifications(p)[1] == 0.0


def test_unreadable_or_garbled_transcript_yields_nothing(tmp_path):
    assert webapp._delivered_task_notifications(tmp_path / "missing.jsonl") == ({}, 0.0)
    p = tmp_path / "bad.jsonl"
    p.write_text('{"type":"attachment","attachment":{"type":"queued_command","prompt":"<task-id>x</task-id>'
                 "\nnot json <task-id>y</task-id> \"queued_command\"\n", encoding="utf-8")
    assert webapp._delivered_task_notifications(p) == ({}, 0.0)


def test_only_the_tail_is_read(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "_WAKE_DELIVERY_TAIL_BYTES", 2000)
    filler = [{"type": "progress", "timestamp": _iso(T0), "pad": "x" * 400} for _ in range(12)]
    p = _write(tmp_path / "s.jsonl", [_mid_turn("old1", T0)] + filler + [_mid_turn("new1", T0 + 5)])
    delivered, _ = webapp._delivered_task_notifications(p)
    assert "new1" in delivered and "old1" not in delivered


# ─────────────────────────── judging one completion ───────────────────────────

FLIP = T0 + 500


def test_delivered_and_answered_needs_no_wake():
    rec = {"id": "t1", "status": "done", "ts": FLIP}
    assert webapp._wake_rec_delivery(rec, {"t1": FLIP + 40}, FLIP + 60) == ("yes", FLIP + 40)   # mid-turn, a step later
    assert webapp._wake_rec_delivery(rec, {"t1": FLIP - 3}, FLIP + 9)[0] == "yes"               # native wake stamped just before
    assert webapp._wake_rec_delivery(rec, {}, FLIP + 60) == ("no", 0.0)
    assert webapp._wake_rec_delivery(rec, {"other": FLIP}, FLIP + 60) == ("no", 0.0)


def test_handed_over_but_not_answered_is_unconfirmed():
    rec = {"id": "t1", "status": "done", "ts": FLIP}
    assert webapp._wake_rec_delivery(rec, {"t1": FLIP + 2}, FLIP - 30) == ("unconfirmed", FLIP + 2)
    assert webapp._wake_rec_delivery(rec, {"t1": FLIP + 2}, FLIP + 2)[0] == "unconfirmed"   # the same instant is not "after"


def test_a_delivery_from_an_earlier_stop_of_the_same_task_does_not_count():
    """A resumed agent notifies again under the same id; the first notification is old news."""
    rec = {"id": "t1", "status": "done", "ts": FLIP}
    assert webapp._wake_rec_delivery(rec, {"t1": FLIP - 60}, FLIP)[0] == "no"
    assert webapp._wake_rec_delivery(rec, {"t1": FLIP - 1800}, FLIP)[0] == "no"


def test_the_tool_use_id_matches_when_the_task_id_differs():
    rec = {"id": "wf-public-id", "tool_use_id": "toolu_018R3g", "status": "done", "ts": FLIP}
    assert webapp._wake_rec_delivery(rec, {"toolu_018R3g": FLIP + 1}, FLIP + 5)[0] == "yes"


def test_a_status_the_cockpit_derived_itself_always_wakes():
    delivered = {"t1": FLIP + 1}
    for rec in ({"id": "t1", "status": "stopped", "ts": FLIP, "crash_recovery": True},
                {"id": "t1", "status": "stopped", "ts": FLIP, "stale": True},
                {"id": "t1", "status": "done"}):                      # no flip time
        assert webapp._wake_rec_delivery(rec, delivered, FLIP + 60) == ("no", 0.0)


# ─────────────────────────── the wake itself ───────────────────────────

@pytest.fixture(autouse=True)
def _clean_wake_state():
    stores = (webapp._CHAT_QUEUE, webapp._bg_continue_count, webapp._completion_wake_pending,
              webapp._last_turn_options, webapp._completion_wake_deferred_since)
    for d in stores:
        d.clear()
    webapp._WEBAPP_CTX = None
    yield
    for d in stores:
        d.clear()
    webapp._WEBAPP_CTX = None


@pytest.fixture
def wake_env(monkeypatch, tmp_path):
    """A project "p1" on session key "s" whose active session transcript is tmp/sdk/<SID>.jsonl.
    A re-armed wake is recorded in `rearmed` instead of running (it would sleep the debounce)."""
    monkeypatch.setattr(webapp, "_AUTO_CONTINUE_ON", True)
    monkeypatch.setattr(webapp, "_AUTO_CONTINUE_DEBOUNCE_SEC", 0.0)
    monkeypatch.setattr(webapp, "_chat_queue_drain_one", AsyncMock())
    monkeypatch.setattr(webapp, "_collect_projects",
                        lambda ctx: [{"id": "p1", "session_key": "s", "cwd": "/proj"}])
    monkeypatch.setattr(webapp, "_sdk_sessions_dir", lambda cwd: tmp_path / "sdk")
    monkeypatch.setattr(webapp, "_active_chat_session_id", lambda ctx, pid: SID)
    rearmed = []

    def _no_spawn(coro):
        rearmed.append(coro)
        coro.close()

    monkeypatch.setattr(webapp, "_spawn_bg", _no_spawn)
    return tmp_path / "sdk" / f"{SID}.jsonl", rearmed


def _ctx():
    return {"running": {}, "topics": {}, "REGISTRY": {}, "sessions": {}}


def _rec(task_id, flip, label="review", **extra):
    return {"id": task_id, "kind": "agent", "status": "done", "label": label, "ts": flip, **extra}


@pytest.mark.asyncio
async def test_no_wake_when_every_completion_was_delivered_and_answered(wake_env, capsys):
    path, rearmed = wake_env
    flip = time.time() - 30
    _write(path, [_mid_turn("agentA", flip + 2), _native_wake("agentB", flip + 1), _assistant(flip + 10)])
    webapp._completion_wake_pending["s"] = [_rec("agentA", flip), _rec("agentB", flip, "tests")]
    await webapp._completion_wake_fire(_ctx(), "s")
    assert webapp._CHAT_QUEUE.get("s", []) == []
    assert webapp._bg_continue_count.get("s", 0) == 0, "a skipped wake must not spend the budget"
    assert rearmed == [] and "s" not in webapp._completion_wake_pending
    assert "2 already reached the model" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_wake_names_only_the_completion_that_was_not_delivered(wake_env):
    path, _ = wake_env
    flip = time.time() - 30
    _write(path, [_mid_turn("agentA", flip + 2), _enqueued("agentB", flip + 1), _assistant(flip + 10)])
    webapp._completion_wake_pending["s"] = [_rec("agentA", flip, "delivered review"),
                                            _rec("agentB", flip, "lost tests")]
    await webapp._completion_wake_fire(_ctx(), "s")
    q = webapp._CHAT_QUEUE.get("s", [])
    assert len(q) == 1
    assert "lost tests" in q[0]["text"] and "delivered review" not in q[0]["text"]
    assert webapp._bg_continue_count["s"] == 1


@pytest.mark.asyncio
async def test_handed_over_but_unanswered_stays_pending_and_is_checked_again(wake_env):
    """A native wake that is still thinking: no wake yet, but the completion is not dropped."""
    path, rearmed = wake_env
    flip = time.time() - 5
    _write(path, [_native_wake("agentA", flip + 1)])              # no assistant line after it yet
    webapp._completion_wake_pending["s"] = [_rec("agentA", flip)]
    await webapp._completion_wake_fire(_ctx(), "s")
    assert webapp._CHAT_QUEUE.get("s", []) == []
    assert [r["id"] for r in webapp._completion_wake_pending["s"]] == ["agentA"]
    assert len(rearmed) == 1, "exactly one re-check is scheduled"
    assert webapp._bg_continue_count.get("s", 0) == 0

    # the model answers → the next look drops it without a wake
    _write(path, [_native_wake("agentA", flip + 1), _assistant(flip + 3)])
    await webapp._completion_wake_fire(_ctx(), "s")
    assert webapp._CHAT_QUEUE.get("s", []) == [] and "s" not in webapp._completion_wake_pending


@pytest.mark.asyncio
async def test_a_hand_over_nobody_answered_is_woken_for_after_the_wait(wake_env, monkeypatch):
    """The process died right after the CLI handed the notification over: the line is in the
    transcript, the model never acted. Restored after a restart, the completion must wake."""
    path, rearmed = wake_env
    flip = time.time() - 2 * webapp._WAKE_CONFIRM_MAX_SEC
    _write(path, [_assistant(flip - 5), _mid_turn("agentA", flip + 1)])
    webapp._completion_wake_pending["s"] = [_rec("agentA", flip, "orphaned review")]
    await webapp._completion_wake_fire(_ctx(), "s")
    q = webapp._CHAT_QUEUE.get("s", [])
    assert len(q) == 1 and "orphaned review" in q[0]["text"]
    assert rearmed == []


@pytest.mark.asyncio
async def test_spent_budget_is_not_reported_for_a_delivered_completion(wake_env, monkeypatch):
    """With the budget spent, a delivered completion is silence, not a "send any message" toast."""
    path, _ = wake_env
    toasts = []
    monkeypatch.setattr(webapp, "_notify_wake_suppressed", lambda *a, **k: toasts.append(a))
    flip = time.time() - 30
    _write(path, [_native_wake("agentA", flip + 1), _assistant(flip + 4)])
    webapp._bg_continue_count["s"] = webapp._AUTO_CONTINUE_MAX
    webapp._completion_wake_pending["s"] = [_rec("agentA", flip)]
    await webapp._completion_wake_fire(_ctx(), "s")
    assert toasts == [] and webapp._CHAT_QUEUE.get("s", []) == []


@pytest.mark.asyncio
async def test_wake_as_before_when_the_transcript_cannot_answer(wake_env, monkeypatch):
    flip = time.time() - 30
    # no transcript file at all
    webapp._completion_wake_pending["s"] = [_rec("agentA", flip)]
    await webapp._completion_wake_fire(_ctx(), "s")
    assert len(webapp._CHAT_QUEUE.get("s", [])) == 1
    # no session id known for the project
    webapp._CHAT_QUEUE.clear()
    monkeypatch.setattr(webapp, "_active_chat_session_id", lambda ctx, pid: None)
    webapp._completion_wake_pending["s"] = [_rec("agentA", flip)]
    await webapp._completion_wake_fire(_ctx(), "s")
    assert len(webapp._CHAT_QUEUE.get("s", [])) == 1


@pytest.mark.asyncio
async def test_crash_recovery_completion_wakes_even_if_a_delivery_exists(wake_env):
    path, _ = wake_env
    flip = time.time() - 30
    _write(path, [_mid_turn("agentA", flip + 2), _assistant(flip + 5)])
    webapp._completion_wake_pending["s"] = [_rec("agentA", flip, status="stopped", crash_recovery=True)]
    await webapp._completion_wake_fire(_ctx(), "s")
    q = webapp._CHAT_QUEUE.get("s", [])
    assert len(q) == 1 and "service restarted" in q[0]["text"]


@pytest.mark.asyncio
async def test_wake_wording_asks_for_the_work_not_for_silence(wake_env):
    """The old text closed every wake with "say so in one line and stop"; a one-line reply is
    now the whole answer only when nothing can move."""
    webapp._completion_wake_pending["s"] = [_rec("agentA", time.time())]
    await webapp._completion_wake_fire(_ctx(), "s")
    text = webapp._CHAT_QUEUE["s"][0]["text"]
    assert text.startswith(webapp._BG_CONTINUE_PREFIX)
    assert "Pick the work up from here." in text
    assert "say so in one line and stop" not in text
    assert "If nothing can move until other background tasks finish" in text
