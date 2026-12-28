"""spec-102 §5.3 / §5.4 (Grok): the context meter and compaction events of the engine.

The same harness as ``test_grok_engine``: a REAL subprocess, the fake ACP agent. The
``synthetic_compact_*`` fixtures carry the shapes measured on grok 1.0.116; the scenario tests at the
end run the fake's prompt-driven mode, which also writes the session files, so engine and history
reader are exercised together.
"""
from __future__ import annotations

import uuid

import pytest

import context_meter
import grok_engine
import grok_history
import grok_sends
from grok_engine import run_grok_engine
from tests.test_grok_engine import Env, only, types

RESUMED = "01a40000-0000-7000-8000-000000000001"
MODEL = "grok-4.7"
T = 1795000000000


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(grok_engine, "HANDSHAKE_TIMEOUT_SEC", 3.0)
    monkeypatch.setattr(grok_engine, "TERM_WAIT_SEC", 1.5)
    monkeypatch.setattr(grok_engine, "INTERRUPT_WAIT_SEC", 1.5)
    e = Env(tmp_path, monkeypatch)
    e.notes = []
    e.ctx["note_compaction"] = lambda key, provider, event: e.notes.append((key, provider, dict(event)))
    yield e
    grok_engine.reset_cache()


def recorded(env, tokens=25000, *, sid=RESUMED, model=MODEL, window=256000, **kw):
    context_meter.remember(env.data, "grok", sid, tokens=tokens, window=window, model=model, **kw)


def stored(env, sid=RESUMED) -> dict:
    return context_meter.recall(env.data, "grok", sid) or {}


async def compaction_turn(env, fixture, prompt="/compact", **switches):
    env.fake(fixture, **switches)
    return await env.run(prompt=prompt, resume_session_id=RESUMED)


def meter(events) -> list:
    return [(e["context_tokens"], e["context_approx"]) for e in only(events, "context")]


def one(events, kind) -> dict:
    found = only(events, kind)
    assert len(found) == 1, (kind, types(events))
    return found[0]


async def interrupt_at(env, kind, fixture, prompt, **switches) -> list:
    """Run a turn and press Stop as soon as the first event of ``kind`` arrives."""
    env.fake(fixture, **switches)
    events = []
    async for ev in run_grok_engine(**env.kwargs(prompt=prompt, resume_session_id=RESUMED)):
        events.append(ev)
        if ev["type"] == kind and len(only(events, kind)) == 1:
            await env.ctx["running"]["p:1"].interrupt()
    return events


# ------------------------------------------------------------------------------------------
# the meter
# ------------------------------------------------------------------------------------------

async def test_result_carries_the_reading_and_the_last_requests_cache_fields(env):
    env.fake("synthetic_no_usage_block")          # two requests, the second 500 + 900 cached
    events = await env.run()
    res = one(events, "result")
    assert {k: res[k] for k in res if k.startswith("context_")} == {
        "context_tokens": 1400, "context_window": 256000, "context_compact_at": 204800,
        "context_warn_at": 163840, "context_warn_red": 194560, "context_early_at": 174080,
        "context_warn_basis": "capacity", "context_fixed": None, "context_approx": False}
    assert (res["prompt_tokens"], res["cache_read_tokens"], res["fresh_tokens"], res["cache_hit_pct"]) == (
        1400, 900, 500, 64)
    assert types(events)[-2:] == ["context", "result"]
    assert events[-2] == {"type": "context", **{k: v for k, v in res.items() if k.startswith("context_")}}


async def test_context_event_after_a_request_only_when_the_size_moved(env):
    env.fake("synthetic_no_usage_block")          # both requests are 1400
    events = await env.run()
    assert meter(events) == [(1400, False), (1400, False)]     # the change, then the one before `result`
    assert types(events).index("context") < types(events).index("result") - 1


async def test_the_recorded_size_is_the_last_request_not_signals_json(env):
    """A8: after a reload the meter is what the last request was."""
    env.fake("synthetic_text")
    res = one(await env.run(), "result")
    sid = res["provider_session_id"]
    assert stored(env, sid)["tokens"] == 1400 == res["context_tokens"]
    assert stored(env, sid)["window"] == 256000 and stored(env, sid)["model"] == MODEL
    sdir = env.home / "sessions" / grok_history.encode_cwd(str(env.cwd)) / RESUMED
    sdir.mkdir(parents=True)
    (sdir / "signals.json").write_text('{"contextTokensUsed": 140, "contextWindowTokens": 256000}')
    assert grok_history.session_context(RESUMED, str(env.cwd), grok_home=env.home) == {"context_window": 256000}


async def test_a_turn_that_ends_in_an_error_still_records_what_it_measured(env):
    env.fake("synthetic_resume", stop_reason="refusal")
    events = await env.run(resume_session_id=RESUMED)
    assert "result" not in types(events) and types(events)[-1] == "error"
    assert stored(env)["tokens"] == 100


@pytest.mark.parametrize("switches", [{}, {"ignore_cancel": 1}], ids=["answered", "killed"])
async def test_a_stopped_turn_that_measured_nothing_reports_the_old_size(env, switches):
    recorded(env, 5000)
    events = await interrupt_at(env, "tool", "synthetic_resume_stop", "go", **switches)
    res = one(events, "result")
    assert res["context_tokens"] == 5000 and res["context_window"] == 256000
    assert res["prompt_tokens"] is None and res["cache_hit_pct"] is None
    assert types(events)[-2:] == ["context", "result"]


async def test_a_stopped_turn_with_nothing_recorded_reports_unknown_not_zero(env):
    events = await interrupt_at(env, "tool", "synthetic_resume_stop", "go")
    assert one(events, "result")["context_tokens"] is None


async def test_stop_during_the_handshake_reports_the_old_size(env):
    recorded(env, 5000)
    env.fake("synthetic_resume", hang_on="session/resume")
    events: list = []

    async def consume():
        async for ev in run_grok_engine(**env.kwargs(prompt="go", resume_session_id=RESUMED)):
            events.append(ev)

    import asyncio
    task = asyncio.ensure_future(consume())
    for _ in range(400):
        if env.sent("session/resume"):
            break
        await asyncio.sleep(0.02)
    await env.ctx["running"]["p:1"].interrupt()
    await task
    assert one(events, "result")["context_tokens"] == 5000


async def test_the_window_comes_from_the_record_when_resume_names_none(env):
    recorded(env, 5000, window=500000)
    env.fake("synthetic_resume")
    res = one(await env.run(resume_session_id=RESUMED), "result")
    assert res["context_window"] == 500000


async def test_the_record_of_another_model_does_not_set_the_window(env):
    recorded(env, 5000, window=500000, model="grok-4.6")
    env.fake("synthetic_resume")
    res = one(await env.run(resume_session_id=RESUMED), "result")
    assert res["context_window"] is None
    # ... the last window seen for THIS model does
    grok_engine._window_cache.clear()
    recorded(env, 1, sid=str(uuid.uuid4()), window=131072, model=MODEL)
    recorded(env, 5000, window=500000, model="grok-4.6")
    res = one(await env.run(resume_session_id=RESUMED), "result")
    assert res["context_window"] == 131072


async def test_sub_agent_size_is_reported_when_it_moved_by_more_than_a_thousand(env):
    env.fake("synthetic_subagent_sizes")
    events = await env.run(resume_session_id=RESUMED)
    progress = [e for e in only(events, "subagent") if e["subtype"] == "progress"]
    assert [e.get("context_tokens") for e in progress] == [12000, None, None, 13001, 45000, 14000]
    assert [e.get("context_window") for e in progress] == [200000, None, None, 200000, 200000, 200000]
    assert one(events, "result")["context_tokens"] == 1400          # never the parent's meter


# ------------------------------------------------------------------------------------------
# compaction
# ------------------------------------------------------------------------------------------

async def test_manual_compaction_gets_a_start_and_the_estimate_of_the_new_size(env):
    recorded(env, 25000)
    events = await compaction_turn(env, "synthetic_compact_manual")
    assert types(events) == ["compact_start", "compact", "context", "context", "result"]
    start, done = events[0], events[1]
    assert start["trigger"] == "manual" and start["pre_tokens"] == 25000
    assert abs(start["started_at"] - __import__("time").time()) < 60
    duration = done.pop("duration_ms")
    assert isinstance(duration, int) and 0 <= duration < 30000
    assert done == {"type": "compact", "trigger": "manual", "pre_tokens": 25122, "post_tokens": 7532,
                    "post_approx": True, "item_id": f"{RESUMED}-6@{T + 6}"}
    assert meter(events) == [(7532, True), (7532, True)]
    res = one(events, "result")
    assert res["context_tokens"] == 7532 and res["context_approx"] is True
    assert res["prompt_tokens"] is None and res["cache_hit_pct"] is None
    record = stored(env)
    assert (record["tokens"], record["approx"], record["after_compact"]) == (7532, True, 7532)
    assert [(k, p, e["item_id"]) for k, p, e in env.notes] == [("p:1", "grok", f"{RESUMED}-6@{T + 6}")]


@pytest.mark.parametrize("kind", ["async", "broken"])
async def test_note_compaction_may_be_a_coroutine_and_may_fail(env, kind):
    seen = []

    async def later(*args):
        seen.append(args)

    def broken(*args):
        raise RuntimeError("timeline unwritable")

    env.ctx["note_compaction"] = later if kind == "async" else broken
    events = await compaction_turn(env, "synthetic_compact_manual")
    assert one(events, "result") and "error" not in types(events)
    assert len(seen) == (1 if kind == "async" else 0)


async def test_automatic_compaction_holds_readings_and_ignores_sub_agents(env):
    events = await compaction_turn(env, "synthetic_compact_auto", prompt="keep going")
    assert [t for t in types(events) if t.startswith("compact")] == ["compact_start", "compact"]
    start, done = one(events, "compact_start"), one(events, "compact")
    assert (start["trigger"], start["pre_tokens"]) == ("auto", 205989)
    assert (done["trigger"], done["pre_tokens"], done["post_tokens"], done["duration_ms"]) == (
        "auto", 205989, 16152, 96433)
    # 210000 is the summarizer's own request, 99999 and 100 are a sub-agent's
    assert meter(events) == [(205989, False), (16152, True), (31000, False), (31000, False)]
    at = [t for t in types(events) if t in ("compact_start", "compact", "context")]
    assert at == ["context", "compact_start", "compact", "context", "context", "context"]
    res = one(events, "result")
    assert res["context_tokens"] == 31000 and res["context_approx"] is False
    assert res["prompt_tokens"] == 31000 and res["cache_read_tokens"] == 30000
    assert stored(env, RESUMED)["after_compact"] == 16152 and stored(env)["tokens"] == 31000


async def test_without_a_later_request_the_size_is_tokens_after_and_approximate(env):
    events = await compaction_turn(env, "synthetic_compact_auto_last", prompt="keep going")
    res = one(events, "result")
    assert res["context_tokens"] == 16152 and res["context_approx"] is True


async def test_failed_manual_compaction_keeps_the_old_size_and_is_not_an_error(env):
    recorded(env, 25000)
    events = await compaction_turn(env, "synthetic_compact_failed")
    assert types(events) == ["compact_start", "compact_failed", "context", "result"]
    assert events[1] == {"type": "compact_failed", "trigger": "manual", "error": "summarizer unavailable",
                         "cancelled": False}
    assert one(events, "result")["context_tokens"] == 25000 and stored(env)["tokens"] == 25000
    assert env.notes == []


async def test_failed_automatic_compaction_lets_the_turn_go_on(env):
    events = await compaction_turn(env, "synthetic_compact_auto_failed", prompt="keep going")
    assert [t for t in types(events) if t.startswith("compact")] == ["compact_start", "compact_failed"]
    assert one(events, "compact_failed")["trigger"] == "auto"
    assert meter(events) == [(205989, False), (207000, False), (207000, False)]


async def test_cancelled_notification(env):
    events = await compaction_turn(env, "synthetic_compact_cancelled", prompt="keep going")
    failed = one(events, "compact_failed")
    assert failed["cancelled"] is True and failed["error"] is None


async def test_manual_compaction_the_cli_says_nothing_about_is_a_failure(env):
    recorded(env, 25000)
    events = await compaction_turn(env, "synthetic_compact_silent")
    assert types(events) == ["compact_start", "compact_failed", "context", "result"]
    assert "without reporting" in events[1]["error"] and events[1]["cancelled"] is False
    assert events[-1]["context_tokens"] == 25000


async def test_engine_error_during_a_manual_compaction_is_swallowed(env):
    recorded(env, 25000)
    events = await compaction_turn(env, "synthetic_compact_silent",
                                   prompt_error='{"code": -32603, "message": "compactor exploded"}')
    assert types(events) == ["compact_start", "compact_failed", "context", "result"]
    assert "compactor exploded" in events[1]["error"]
    assert events[-1]["context_tokens"] == 25000


async def test_engine_error_after_a_failed_notification_is_swallowed_too(env):
    events = await compaction_turn(env, "synthetic_compact_failed",
                                   prompt_error='{"code": -32603, "message": "boom"}')
    assert "error" not in types(events) and types(events)[-1] == "result"
    assert one(events, "compact_failed")["error"] == "summarizer unavailable"


async def test_engine_error_after_a_finished_compaction_is_an_ordinary_error(env):
    events = await compaction_turn(env, "synthetic_compact_manual",
                                   prompt_error='{"code": -32603, "message": "boom"}')
    assert types(events)[-1] == "error" and "result" not in types(events)
    assert "compact_failed" not in types(events)
    assert stored(env)["tokens"] == 7532


async def test_engine_error_during_an_automatic_compaction_fails_it_first(env):
    events = await compaction_turn(env, "synthetic_compact_open", prompt="keep going",
                                   prompt_error='{"code": -32603, "message": "boom"}')
    assert types(events)[-2:] == ["compact_failed", "error"]
    assert "boom" in events[-2]["error"] and "result" not in types(events)


async def test_a_turn_that_ends_inside_a_compaction_closes_it(env):
    events = await compaction_turn(env, "synthetic_compact_open", prompt="keep going")
    assert [t for t in types(events) if t.startswith("compact")] == ["compact_start", "compact_failed"]
    assert types(events)[-1] == "result" and events[-1]["context_tokens"] == 205989


@pytest.mark.parametrize("switches", [{}, {"ignore_cancel": 1}], ids=["answered", "killed"])
async def test_stopped_manual_compaction(env, switches):
    recorded(env, 25000)
    events = await interrupt_at(env, "compact_start", "synthetic_compact_stop", "/compact", **switches)
    assert types(events) == ["compact_start", "compact_failed", "context", "result"]
    assert events[1] == {"type": "compact_failed", "trigger": "manual", "cancelled": True, "error": None}
    assert events[-1]["context_tokens"] == 25000


@pytest.mark.parametrize("switches", [{}, {"ignore_cancel": 1}], ids=["answered", "killed"])
async def test_stopped_automatic_compaction(env, switches):
    events = await interrupt_at(env, "compact_start", "synthetic_compact_auto_stop", "keep going", **switches)
    assert one(events, "compact_failed")["cancelled"] is True and "error" not in types(events)
    assert types(events)[-1] == "result" and events[-1]["context_tokens"] == 205989


def test_a_compaction_that_fails_after_stop_is_a_stopped_one():
    """The CLI may report the aborted summarizer request as a failure."""
    mapper = grok_engine._Mapper("s", tokens=100, compact_command=True, stopping=lambda: True)
    mapper.start_compaction()
    out = mapper.feed({"method": "_x.ai/session_notification", "params": {"sessionId": "s", "update": {
        "sessionUpdate": "auto_compact_failed", "error": "request was aborted"}}})
    assert out == [{"type": "compact_failed", "trigger": "manual", "cancelled": True, "error": None}]


async def test_the_store_is_written_before_the_cockpit_hears_of_a_compaction_or_a_result(env):
    """`note_compaction` and the `result` consumer read it (early compaction needs `after_compact`)."""
    seen = []
    env.ctx["note_compaction"] = lambda *_: seen.append(("note", stored(env).get("after_compact")))
    env.fake("synthetic_compact_auto")
    async for ev in run_grok_engine(**env.kwargs(prompt="keep going", resume_session_id=RESUMED)):
        if ev["type"] == "result":
            seen.append(("result", stored(env).get("tokens")))
    assert seen == [("note", 16152), ("result", 31000)]


def test_compaction_id_survives_missing_parts():
    assert grok_engine.compaction_id({"eventId": "s-6", "agentTimestampMs": 5}) == "s-6@5"
    assert grok_engine.compaction_id({"eventId": "s-6"}) == "s-6"
    for meta in (None, "x", {}, {"eventId": 6}, {"eventId": ""}):
        assert grok_engine.compaction_id(meta) is None


def test_garbage_in_a_compaction_notification_does_not_break_the_mapper():
    mapper = grok_engine._Mapper("s", tokens=100)
    note = {"method": "_x.ai/session/update", "params": {"sessionId": "s", "_meta": "junk", "update": {
        "sessionUpdate": "auto_compact_completed", "tokens_before": "many", "tokens_after": True,
        "elapsed_ms": -4}}}
    out = mapper.feed(note)
    assert [e["type"] for e in out] == ["compact_start", "compact", "context"]
    done = out[1]
    assert done["pre_tokens"] == 100 and done["post_tokens"] is None and done["item_id"] is None
    assert done["duration_ms"] >= 0
    assert out[2]["context_tokens"] is None          # the old size is wrong now: unknown, never 0


# ------------------------------------------------------------------------------------------
# the fake's prompt-driven scenario: engine + session files + history reader
# ------------------------------------------------------------------------------------------

async def say(env, prompt, sid=None, **switches):
    env.fake(scenario=1, compact_pause=0.05, **switches)
    events = await env.run(prompt=prompt, resume_session_id=sid)
    new_sid = next(e["provider_session_id"] for e in events if e["type"] == "result")
    grok_sends.record(env.data, new_sid, prompt)          # what webapp does at `result`
    return events, new_sid


def feed(env, sid):
    rows, feed_id = grok_history.history_feed(sid, str(env.cwd), grok_home=env.home, data_dir=env.data)
    return grok_sends.tag_rows(rows, grok_sends.sent_fingerprints(env.data, sid)), feed_id


async def test_scenario_two_compactions_keep_every_message_and_the_live_ids(env):
    events, sid = await say(env, "first question")
    assert meter(events)[-1] == (120000, False)
    assert feed(env, sid)[1] == grok_history.FEED_CHAT
    first, _ = await say(env, "/compact", sid)
    assert types(first) == ["compact_start", "compact", "context", "context", "result"]
    assert one(first, "compact_start")["pre_tokens"] == 120000
    events, _ = await say(env, "second question", sid)
    assert meter(events)[-1] == (15500, False)
    second, _ = await say(env, "/compact", sid)
    events, _ = await say(env, "third question", sid)

    rows, feed_id = feed(env, sid)
    assert feed_id == grok_history.FEED_UPDATES
    assert [r["role"] for r in rows] == [
        "user", "assistant", "compact", "user", "assistant", "compact", "user", "assistant"]
    assert [(r["text"], r["verified"]) for r in rows if r["role"] == "user"] == [
        ("first question", True), ("second question", True), ("third question", True)]
    live = [one(first, "compact"), one(second, "compact")]
    dividers = [r for r in rows if r["role"] == "compact"]
    assert [r["uuid"] for r in dividers] == [e["item_id"] for e in live]
    assert len({r["uuid"] for r in rows}) == len(rows)
    assert [(r["trigger"], r["pre_tokens"], r["post_tokens"], r["post_approx"]) for r in dividers] == [
        ("manual", 120000, 14000, True), ("manual", 15500, 14000, True)]
    assert all(r["duration_ms"] >= 40 for r in dividers)


async def test_scenario_automatic_compaction(env):
    _, sid = await say(env, "first question")
    events, _ = await say(env, "grok:autocompact please", sid)
    assert [t for t in types(events) if t in ("tool", "compact_start", "compact", "text")] == [
        "tool", "compact_start", "compact", "text"]
    rows, _feed = feed(env, sid)
    assert [r["role"] for r in rows] == ["user", "assistant", "user", "assistant", "compact", "assistant"]
    assert rows[3]["tools"][0]["name"] == "Read"
    assert rows[4]["trigger"] == "auto" and rows[4]["uuid"] == one(events, "compact")["item_id"]
    assert rows[4]["duration_ms"] == one(events, "compact")["duration_ms"]


async def test_scenario_failed_and_stopped_compaction_change_nothing(env):
    _, sid = await say(env, "first question")
    events, _ = await say(env, "/compact fail", sid)
    assert one(events, "compact_failed")["error"] == "scripted compaction failure"
    env.fake(scenario=1, compact_pause=30)
    events = []
    async for ev in run_grok_engine(**env.kwargs(prompt="/compact", resume_session_id=sid)):
        events.append(ev)
        if ev["type"] == "compact_start":
            await env.ctx["running"]["p:1"].interrupt()
    assert types(events) == ["compact_start", "compact_failed", "context", "result"]
    assert events[1]["cancelled"] is True and events[-1]["context_tokens"] == 120000
    rows, feed_id = feed(env, sid)
    assert feed_id == grok_history.FEED_CHAT and [r["role"] for r in rows] == ["user", "assistant"]


async def test_scenario_big_context(env):
    events, _ = await say(env, "grok:bigctx")
    res = one(events, "result")
    assert res["context_tokens"] == 200000 > res["context_warn_red"]
