"""A completion wake is sent only for completions the model was not already told about.

The synthetic "[auto-continue]" turn was built for a CLI that dropped a task notification
arriving mid-turn. The CLI this cockpit runs now delivers most of them itself: as a turn of its
own when the session is idle (a `type:user` line with `origin.kind == "task-notification"`) or
mid-turn as a `queued_command` attachment. Waking on those repeats what the model just heard,
re-reads the whole context to do it, and spends the per-episode wake budget that a truly
undelivered completion then cannot get.

The record shapes below are copied (ids and paths replaced) from transcripts written by
CLI 2.1.332 — the keys the parser reads are exactly the keys those lines carry.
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

SID = "6d5e2c4f-4d4b-455b-a849-5cc8838e5be4"


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(epoch)) + ".000Z"


def _notification_xml(task_id: str, tool_use_id: str = "toolu_01AAA", status: str = "completed") -> str:
    return (f"<task-notification>\n<task-id>{task_id}</task-id>\n"
            f"<tool-use-id>{tool_use_id}</tool-use-id>\n"
            f"<output-file>/tmp/claude-1000/x/tasks/{task_id}.output</output-file>\n"
            f"<status>{status}</status>\n<summary>Agent \"Review\" finished</summary>\n"
            "</task-notification>")


def _enqueued(task_id, at, **kw):
    """The CLI put the notification in its input queue. Not a delivery."""
    return {"type": "queue-operation", "operation": "enqueue", "timestamp": _iso(at),
            "sessionId": SID, "content": _notification_xml(task_id, **kw)}


def _mid_turn(task_id, at, **kw):
    """Handed to the model at a step boundary of the running turn."""
    return {"parentUuid": "13218719", "isSidechain": False, "type": "attachment",
            "attachment": {"type": "queued_command", "prompt": _notification_xml(task_id, **kw),
                           "commandMode": "task-notification",
                           "origin": {"kind": "task-notification", "producer": "session-task"},
                           "rowSource": "recorded", "timestamp": _iso(at)},
            "rendered": True, "renderedRole": "user", "entrypoint": "sdk-py",
            "sessionId": SID, "timestamp": _iso(at), "uuid": "u-att", "version": "2.1.332"}


def _native_wake(task_id, at, **kw):
    """Opened a turn of its own while the session was idle."""
    return {"parentUuid": "7a83b29c", "isSidechain": False, "type": "user",
            "origin": {"kind": "task-notification", "producer": "session-task", "runId": "0mx"},
            "message": {"role": "user", "content": _notification_xml(task_id, **kw)},
            "promptSource": "queue", "entrypoint": "sdk-py", "sessionId": SID,
            "timestamp": _iso(at), "uuid": "u-user", "version": "2.1.332"}


def _write(path: Path, rows) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


# ─────────────────────────── reading the transcript ───────────────────────────

def test_mid_turn_attachment_and_native_wake_are_deliveries(tmp_path):
    t0 = 1_800_000_000.0
    p = _write(tmp_path / "s.jsonl", [
        _mid_turn("a8b07ff43b15b7a60", t0 + 5, tool_use_id="toolu_01MID"),
        _native_wake("be8ko4zxz", t0 + 9, tool_use_id="toolu_01IDLE"),
    ])
    got = webapp._delivered_task_notifications(p)
    assert got == {"a8b07ff43b15b7a60": t0 + 5, "toolu_01MID": t0 + 5,
                   "be8ko4zxz": t0 + 9, "toolu_01IDLE": t0 + 9}


def test_enqueued_only_is_not_a_delivery(tmp_path):
    p = _write(tmp_path / "s.jsonl", [_enqueued("lost1", 1_800_000_000.0)])
    assert webapp._delivered_task_notifications(p) == {}


def test_text_that_merely_quotes_a_notification_is_not_a_delivery(tmp_path):
    at = 1_800_000_000.0
    xml = _notification_xml("quoted1")
    p = _write(tmp_path / "s.jsonl", [
        # a tool result that printed a transcript line
        {"type": "user", "timestamp": _iso(at),
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t",
                                                  "content": xml}]}},
        # the operator pasting one
        {"type": "user", "timestamp": _iso(at), "message": {"role": "user", "content": xml}},
        # a recorded API request that carries the whole conversation
        {"type": "api-request-blob", "timestamp": _iso(at), "body": {"messages": [xml]},
         "note": "task-notification queued_command"},
        # an attachment of another kind
        {"type": "attachment", "timestamp": _iso(at),
         "attachment": {"type": "nested_memory", "prompt": xml}},
    ])
    assert webapp._delivered_task_notifications(p) == {}


def test_latest_delivery_wins_and_untimed_lines_are_ignored(tmp_path):
    t0 = 1_800_000_000.0
    untimed = _mid_turn("again1", t0)
    untimed.pop("timestamp")
    p = _write(tmp_path / "s.jsonl", [
        _native_wake("again1", t0 + 10), _mid_turn("again1", t0 + 900), untimed])
    assert webapp._delivered_task_notifications(p)["again1"] == t0 + 900


def test_unreadable_or_garbled_transcript_yields_nothing(tmp_path):
    assert webapp._delivered_task_notifications(tmp_path / "missing.jsonl") == {}
    p = tmp_path / "bad.jsonl"
    p.write_text('{"type":"attachment","attachment":{"type":"queued_command","prompt":"<task-id>x</task-id>'
                 "\nnot json <task-id>y</task-id> \"queued_command\"\n", encoding="utf-8")
    assert webapp._delivered_task_notifications(p) == {}


def test_only_the_tail_is_read(tmp_path, monkeypatch):
    t0 = 1_800_000_000.0
    monkeypatch.setattr(webapp, "_WAKE_DELIVERY_TAIL_BYTES", 2000)
    filler = [{"type": "assistant", "timestamp": _iso(t0), "pad": "x" * 400} for _ in range(12)]
    p = _write(tmp_path / "s.jsonl", [_mid_turn("old1", t0)] + filler + [_mid_turn("new1", t0 + 5)])
    got = webapp._delivered_task_notifications(p)
    assert "new1" in got and "old1" not in got


# ─────────────────────────── judging one completion ───────────────────────────

def test_a_completion_delivered_around_its_flip_needs_no_wake():
    flip = 1_800_000_500.0
    rec = {"id": "t1", "status": "done", "ts": flip}
    assert webapp._wake_rec_delivered(rec, {"t1": flip + 40})       # mid-turn, a step later
    assert webapp._wake_rec_delivered(rec, {"t1": flip - 3})        # native wake stamped just before
    assert not webapp._wake_rec_delivered(rec, {})
    assert not webapp._wake_rec_delivered(rec, {"other": flip})


def test_a_delivery_from_an_earlier_stop_of_the_same_task_does_not_count():
    """A resumed agent notifies again under the same id; the first notification is old news."""
    flip = 1_800_000_500.0
    rec = {"id": "t1", "status": "done", "ts": flip}
    assert not webapp._wake_rec_delivered(rec, {"t1": flip - 1800})


def test_the_tool_use_id_matches_when_the_task_id_differs():
    flip = 1_800_000_500.0
    rec = {"id": "wku3778xm", "tool_use_id": "toolu_018R3g", "status": "done", "ts": flip}
    assert webapp._wake_rec_delivered(rec, {"toolu_018R3g": flip + 1})


def test_a_status_the_cockpit_derived_itself_always_wakes():
    flip = 1_800_000_500.0
    delivered = {"t1": flip + 1}
    assert not webapp._wake_rec_delivered(
        {"id": "t1", "status": "stopped", "ts": flip, "crash_recovery": True}, delivered)
    assert not webapp._wake_rec_delivered(
        {"id": "t1", "status": "stopped", "ts": flip, "stale": True}, delivered)
    assert not webapp._wake_rec_delivered({"id": "t1", "status": "done"}, delivered)  # no flip time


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
    """A project "p1" on session key "s" whose active session transcript is tmp/sdk/<SID>.jsonl."""
    monkeypatch.setattr(webapp, "_AUTO_CONTINUE_ON", True)
    monkeypatch.setattr(webapp, "_AUTO_CONTINUE_DEBOUNCE_SEC", 0.0)
    monkeypatch.setattr(webapp, "_chat_queue_drain_one", AsyncMock())
    monkeypatch.setattr(webapp, "_collect_projects",
                        lambda ctx: [{"id": "p1", "session_key": "s", "cwd": "/proj"}])
    monkeypatch.setattr(webapp, "_sdk_sessions_dir", lambda cwd: tmp_path / "sdk")
    monkeypatch.setattr(webapp, "_active_chat_session_id", lambda ctx, pid: SID)
    return tmp_path / "sdk" / f"{SID}.jsonl"


def _ctx():
    return {"running": {}, "topics": {}, "REGISTRY": {}, "sessions": {}}


@pytest.mark.asyncio
async def test_no_wake_when_every_completion_reached_the_model(wake_env, capsys):
    flip = time.time()
    _write(wake_env, [_mid_turn("agentA", flip + 2), _native_wake("agentB", flip + 1)])
    webapp._completion_wake_pending["s"] = [
        {"id": "agentA", "kind": "agent", "status": "done", "label": "review", "ts": flip},
        {"id": "agentB", "kind": "agent", "status": "done", "label": "tests", "ts": flip},
    ]
    await webapp._completion_wake_fire(_ctx(), "s")
    assert webapp._CHAT_QUEUE.get("s", []) == []
    assert webapp._bg_continue_count.get("s", 0) == 0, "a skipped wake must not spend the budget"
    assert "2 of 2 completion(s) already reached the model" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_wake_names_only_the_completion_that_was_not_delivered(wake_env):
    flip = time.time()
    _write(wake_env, [_mid_turn("agentA", flip + 2), _enqueued("agentB", flip + 1)])
    webapp._completion_wake_pending["s"] = [
        {"id": "agentA", "kind": "agent", "status": "done", "label": "delivered review", "ts": flip},
        {"id": "agentB", "kind": "agent", "status": "done", "label": "lost tests", "ts": flip},
    ]
    await webapp._completion_wake_fire(_ctx(), "s")
    q = webapp._CHAT_QUEUE.get("s", [])
    assert len(q) == 1
    assert "lost tests" in q[0]["text"] and "delivered review" not in q[0]["text"]
    assert webapp._bg_continue_count["s"] == 1


@pytest.mark.asyncio
async def test_spent_budget_is_not_reported_for_a_delivered_completion(wake_env, monkeypatch):
    """With the budget spent, a delivered completion is silence, not a "send any message" toast."""
    toasts = []
    monkeypatch.setattr(webapp, "_notify_wake_suppressed", lambda *a, **k: toasts.append(a))
    flip = time.time()
    _write(wake_env, [_native_wake("agentA", flip + 1)])
    webapp._bg_continue_count["s"] = webapp._AUTO_CONTINUE_MAX
    webapp._completion_wake_pending["s"] = [
        {"id": "agentA", "kind": "agent", "status": "done", "label": "review", "ts": flip}]
    await webapp._completion_wake_fire(_ctx(), "s")
    assert toasts == [] and webapp._CHAT_QUEUE.get("s", []) == []


@pytest.mark.asyncio
async def test_wake_as_before_when_the_transcript_cannot_answer(wake_env, monkeypatch):
    flip = time.time()
    rec = {"id": "agentA", "kind": "agent", "status": "done", "label": "review", "ts": flip}
    # no transcript file at all
    webapp._completion_wake_pending["s"] = [dict(rec)]
    await webapp._completion_wake_fire(_ctx(), "s")
    assert len(webapp._CHAT_QUEUE.get("s", [])) == 1
    # no session id known for the project
    webapp._CHAT_QUEUE.clear()
    monkeypatch.setattr(webapp, "_active_chat_session_id", lambda ctx, pid: None)
    webapp._completion_wake_pending["s"] = [dict(rec)]
    await webapp._completion_wake_fire(_ctx(), "s")
    assert len(webapp._CHAT_QUEUE.get("s", [])) == 1


@pytest.mark.asyncio
async def test_crash_recovery_completion_wakes_even_if_an_old_delivery_exists(wake_env):
    flip = time.time()
    _write(wake_env, [_mid_turn("agentA", flip + 2)])
    webapp._completion_wake_pending["s"] = [
        {"id": "agentA", "kind": "agent", "status": "stopped", "label": "review", "ts": flip,
         "crash_recovery": True}]
    await webapp._completion_wake_fire(_ctx(), "s")
    q = webapp._CHAT_QUEUE.get("s", [])
    assert len(q) == 1 and "service restarted" in q[0]["text"]


@pytest.mark.asyncio
async def test_wake_wording_asks_for_the_work_not_for_silence(wake_env):
    """The old text closed every wake with "say so in one line and stop"; a one-line reply is
    now the whole answer only when nothing can move."""
    webapp._completion_wake_pending["s"] = [
        {"id": "agentA", "kind": "agent", "status": "done", "label": "review", "ts": time.time()}]
    await webapp._completion_wake_fire(_ctx(), "s")
    text = webapp._CHAT_QUEUE["s"][0]["text"]
    assert text.startswith(webapp._BG_CONTINUE_PREFIX)
    assert "Pick the work up from here." in text
    assert "say so in one line and stop" not in text
    assert "If nothing can move until other background tasks finish" in text
