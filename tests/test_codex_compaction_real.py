"""In-place compaction and steering against the REAL Codex binary (the SDK's bundle) and a loopback model.

No login, no network, no model: see tests/codex_loopback.py. Only the account check is patched.
"""
from __future__ import annotations

import asyncio
import json
import threading

import pytest

openai_codex = pytest.importorskip("openai_codex")
pytest.importorskip("codex_cli_bin")

import codex_engine  # noqa: E402
from tests.codex_loopback import MODEL, LoopbackModel  # noqa: E402

_LIMIT = 15.0                      # any single run; a hang must fail, not stall the suite
_EARLY_AT = 206_720                # 80 % of the 258,400 the binary reports for a 272,000 window


@pytest.fixture
def model(tmp_path, monkeypatch):
    server = LoopbackModel(tmp_path)
    for name, value in server.env().items():
        monkeypatch.setenv(name, value)
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CODEX_ENABLED", "true")
    monkeypatch.setattr(codex_engine, "_account_auth", lambda response: (True, "chatgpt", "team"))
    yield server
    server.close()


@pytest.fixture
def ctx(tmp_path):
    noted = []
    return {"running": {}, "DATA": tmp_path, "noted": noted,
            "note_compaction": lambda key, provider, event: noted.append((key, provider, event))}


async def _run(model, ctx, prompt, resume=None, *, selection=MODEL, **kwargs):
    async def collect():
        return [event async for event in codex_engine.run_codex_engine(
            project_name="demo", cwd=str(model.cwd), prompt=prompt, session_key="demo", model=selection,
            resume_thread_id=resume, ctx=ctx, **kwargs)]
    return await asyncio.wait_for(collect(), _LIMIT)


def _types(events):
    return [e["type"] for e in events if e["type"] in ("context", "compact_start", "compact", "compact_failed",
                                                       "error", "result")]


def _one(events, kind):
    (event,) = [e for e in events if e["type"] == kind]
    return event


async def _first_turn(model, ctx, tokens=200_000):
    model.tokens.append(tokens)
    events = await _run(model, ctx, "hello")
    assert _one(events, "result")["context_tokens"] == tokens
    return events[-1]["thread_id"]


async def _size_on_reload(thread_id):
    thread = (await codex_engine.read_thread(thread_id))["thread"]
    return codex_engine.thread_contexts({thread_id: thread}, None)[thread_id]["context_tokens"]


async def _next_turn_works(model, ctx, thread_id):
    model.tokens.append(30_000)
    events = await _run(model, ctx, "still there?", thread_id)
    assert _one(events, "result")["context_tokens"] == 30_000
    assert any(e["type"] == "text" and e["text"].startswith("OK ") for e in events)


@pytest.mark.asyncio
async def test_steering_reaches_the_model_in_the_same_turn(model, ctx, monkeypatch):
    """Hold the model's first answer. The CLI must deliver both inputs before returning a result."""
    import webapp

    monkeypatch.setattr(webapp, "_live_turns", {})
    monkeypatch.setattr(webapp, "_bus_publish", lambda *a, **kw: None)
    monkeypatch.setattr(webapp, "STEER_MID_TURN", 1)
    live = webapp._live_turn_create("demo", MODEL, "start")
    live.update(provider="codex", chat_id="abc123")
    model.modes.append("pause")
    task = asyncio.create_task(_run(model, ctx, "start", chat_id="abc123"))
    try:
        assert await asyncio.to_thread(model.hanging.wait, 8)
        for text in ("first detail", "second detail"):
            assert await asyncio.wait_for(webapp._try_steer_mid_turn(ctx, "demo", text, "abc123"), 4)
        assert not task.done()
    finally:
        model.release.set()
        events = await task
    assert len(model.requests) == 2
    for text in (b"first detail", b"second detail"):
        assert text not in model.requests[0] and model.requests[1].count(text) == 1
    assert [e["text"] for e in live["events"] if e["kind"] == "steer"] == ["first detail", "second detail"]
    payload = await codex_engine.read_thread(_one(events, "result")["thread_id"])
    assert len(payload["thread"]["turns"]) == 1
    rows = codex_engine.history_messages(payload)
    assert [r["text"] for r in rows] == ["start", "first detail", "second detail", "OK 2"]
    assert [r["text"] for r in rows if r.get("steered")] == ["first detail", "second detail"]


@pytest.mark.asyncio
async def test_manual_compaction_after_a_resume_in_a_new_process(model, ctx, tmp_path, monkeypatch):
    thread_id = await _first_turn(model, ctx)

    async def no_fallback(*args):
        return None, None

    # So the old size below can only be the one the server itself re-sends on resume.
    monkeypatch.setattr(codex_engine, "_stored_reading", no_fallback)
    model.tokens.append(150_123)                       # the summarizer's own request

    events = await _run(model, ctx, "/compact", thread_id)

    assert _types(events) == ["compact_start", "compact", "context", "context", "result"]
    start, done, result = _one(events, "compact_start"), _one(events, "compact"), events[-1]
    assert start["trigger"] == done["trigger"] == "manual"
    assert start["pre_tokens"] == done["pre_tokens"] == 200_000      # re-sent by the server on resume
    post = done["post_tokens"]
    assert 0 < post < 100_000 and done["post_approx"] is False and done["duration_ms"] >= 0
    assert [e["context_tokens"] for e in events if e["type"] in ("context", "result")] == [post] * 3
    assert 150_123 not in [e.get("context_tokens") for e in events]
    assert result["context_window"] == 258_400 and result["context_compact_at"] == 244_800
    assert result["prompt_tokens"] is None and result["cache_hit_pct"] is None
    assert not any(b"/compact" in body for body in model.requests)   # a command, never a message
    assert ctx["noted"] == [("demo", "codex", done)]
    assert ctx["running"]["demo"] is True

    rows = codex_engine.history_messages(
        await codex_engine.read_thread(thread_id), codex_engine.compaction_ledger(tmp_path, thread_id))
    (row,) = [r for r in rows if r["role"] == "compact"]
    assert row["uuid"] == done["item_id"]
    assert (row["trigger"], row["pre_tokens"], row["post_tokens"]) == ("manual", 200_000, post)
    assert row["duration_ms"] == done["duration_ms"] and row["ts"]
    assert await _size_on_reload(thread_id) == post          # from the binary's own rollout
    await _next_turn_works(model, ctx, thread_id)


@pytest.mark.asyncio
async def test_the_rollout_of_the_real_binary_still_gives_the_old_size(model, ctx):
    thread_id = await _first_turn(model, ctx)
    async with codex_engine.client() as codex:          # no resume, so nothing is re-sent
        assert await codex_engine._stored_reading(codex, thread_id, None) == (200_000, 258_400)


@pytest.mark.asyncio
async def test_a_failed_compaction_keeps_the_thread_and_the_old_size(model, ctx, tmp_path):
    thread_id = await _first_turn(model, ctx)
    model.modes.append("fail")

    events = await _run(model, ctx, "/compact", thread_id)

    assert _types(events) == ["compact_start", "compact_failed", "context", "result"]
    failed = _one(events, "compact_failed")
    assert failed["error"] and failed["cancelled"] is False and failed["trigger"] == "manual"
    assert events[-1]["context_tokens"] == 200_000
    assert ctx["noted"] == [] and codex_engine.compaction_ledger(tmp_path, thread_id) == {}
    rows = codex_engine.history_messages(await codex_engine.read_thread(thread_id))
    assert not [r for r in rows if r["role"] == "compact"]
    assert await _size_on_reload(thread_id) == 200_000
    await _next_turn_works(model, ctx, thread_id)


@pytest.mark.asyncio
async def test_stop_ends_a_compaction_and_the_thread_survives(model, ctx):
    thread_id = await _first_turn(model, ctx)
    model.modes.append("hang")
    run = asyncio.create_task(_run(model, ctx, "/compact", thread_id))
    assert await asyncio.to_thread(model.hanging.wait, 10)

    await ctx["running"]["demo"].interrupt()           # the compaction's own handle: what Stop does
    events = await run
    model.release.set()

    assert _types(events) == ["compact_start", "compact_failed", "context", "result"]
    assert _one(events, "compact_failed")["cancelled"] is True
    assert events[-1]["context_tokens"] == 200_000
    assert await _size_on_reload(thread_id) == 200_000
    await _next_turn_works(model, ctx, thread_id)


@pytest.mark.asyncio
async def test_cancelling_the_run_mid_compaction_does_not_hang(model, ctx):
    thread_id = await _first_turn(model, ctx)
    model.modes.append("hang")
    run = asyncio.create_task(_run(model, ctx, "/compact", thread_id))
    assert await asyncio.to_thread(model.hanging.wait, 10)
    run.cancel()
    done, _ = await asyncio.wait({run}, timeout=8.0)
    model.release.set()
    assert done and run.cancelled()


@pytest.mark.asyncio
async def test_native_auto_compaction_resumes_without_early_or_manual_compact(model, ctx):
    """The next turn starts at the native limit, with the early switch off."""
    thread_id = await _first_turn(model, ctx, tokens=244_800)
    model.tokens.extend([150_123, 35_000])  # the summarizer, then the actual answer
    events = await _run(model, ctx, "continue here", thread_id)
    done, result = _one(events, "compact"), _one(events, "result")
    assert done["trigger"] == "auto" and done["pre_tokens"] == 244_800
    assert 0 < done["post_tokens"] < 100_000
    assert result["thread_id"] == thread_id and result["context_tokens"] == 35_000
    assert not any(e.get("context_tokens") == 150_123 for e in events)
    assert len(model.requests) == 3 and b"continue here" in model.requests[-1]
    assert ctx["noted"] == [("demo", "codex", done)]
    payload = await codex_engine.read_thread(thread_id)
    rows = codex_engine.history_messages(payload)   # also recover without the cockpit ledger
    codex_engine.recover_compactions(thread_id, payload["thread"].get("path"), rows)
    (row,) = [r for r in rows if r["role"] == "compact"]
    assert (row["trigger"], row["pre_tokens"], row["post_tokens"]) == ("auto", 244_800, done["post_tokens"])
    assert await _size_on_reload(thread_id) == 35_000


@pytest.mark.asyncio
async def test_early_compaction_starts_exactly_at_the_early_point(model, ctx):
    model.tokens.append(_EARLY_AT - 1)
    below = await _run(model, ctx, "just under", early_compact=True)
    assert _types(below) == ["context", "context", "result"]

    model.tokens.append(_EARLY_AT)
    events = await _run(model, ctx, "just at", early_compact=True)

    assert _types(events) == ["context", "compact_start", "compact", "context", "context", "result"]
    done, result = _one(events, "compact"), events[-1]
    assert done["trigger"] == "early" and done["pre_tokens"] == _EARLY_AT
    assert result["context_tokens"] == done["post_tokens"] < 100_000
    assert result["context_early_at"] == _EARLY_AT
    # The line under the answer describes the answer's request, not the compaction's.
    assert result["prompt_tokens"] == _EARLY_AT - 10 and result["cache_hit_pct"] == 50
    await _next_turn_works(model, ctx, result["thread_id"])


@pytest.mark.asyncio
async def test_without_early_compact_the_same_answer_compacts_nothing(model, ctx):
    model.tokens.append(_EARLY_AT)
    events = await _run(model, ctx, "just at")
    assert _types(events) == ["context", "context", "result"]


async def _thread_with_a_turn(codex, model):
    thread = await codex.thread_start(model=MODEL, cwd=str(model.cwd),
                                      approval_mode=openai_codex.ApprovalMode.deny_all)
    turn = await thread.turn("hello")
    async for _ in turn.stream():
        pass
    return thread.id


@pytest.mark.asyncio
async def test_a_process_that_dies_while_we_wait_does_not_cost_the_whole_timeout(model, monkeypatch):
    monkeypatch.setattr(codex_engine, "_COMPACT_START_TIMEOUT_SEC", 12.0)
    codex = codex_engine.client()
    async with codex:
        thread_id = await _thread_with_a_turn(codex, model)
        sync = codex._client._sync
        # No turn is ever announced; the process is gone a moment later.
        monkeypatch.setattr(sync, "thread_compact", lambda tid: threading.Timer(0.2, sync._proc.kill).start())
        with pytest.raises(openai_codex.TransportClosedError):
            await asyncio.wait_for(codex_engine._start_compaction(codex, thread_id), 6.0)


@pytest.mark.asyncio
async def test_a_late_reading_of_an_older_turn_is_not_taken_for_the_compaction(model, monkeypatch):
    from openai_codex.generated.v2_all import ThreadTokenUsageUpdatedNotification
    from openai_codex.models import Notification

    codex = codex_engine.client()
    async with codex:
        thread_id = await _thread_with_a_turn(codex, model)
        sync = codex._client._sync
        breakdown = dict.fromkeys(
            ("cachedInputTokens", "inputTokens", "outputTokens", "reasoningOutputTokens", "totalTokens"), 5)
        replay = Notification(method="thread/tokenUsage/updated", payload=ThreadTokenUsageUpdatedNotification
                              .model_validate({"threadId": thread_id, "turnId": "an-older-turn",
                                               "tokenUsage": {"last": breakdown, "total": breakdown}}))
        send = sync.thread_compact

        def send_after_the_replay(tid):
            sync._router.route_notification(replay)
            return send(tid)

        monkeypatch.setattr(sync, "thread_compact", send_after_the_replay)

        async def compact():
            turn = await codex_engine._start_compaction(codex, thread_id)
            return turn.id, [n.method async for n in turn.stream()]

        turn_id, methods = await asyncio.wait_for(compact(), 8.0)
        assert turn_id != "an-older-turn"
        assert methods[0] == "turn/started" and methods[-1] == "turn/completed"


@pytest.mark.asyncio
async def test_native_effort_survives_start_and_resume_then_switches_back(model, ctx, monkeypatch):
    # Loopback has no subscription catalogue. Exercise the real SDK, app-server and rollout.
    async def catalog(client):
        return [{"value": MODEL, "reasoning_levels": ["max", "persistent"]}]

    monkeypatch.setattr(codex_engine, "_catalog", catalog)
    thread_id = None
    choices = ["persistent", "persistent", "max"]
    for mode in choices:
        events = await _run(model, ctx, "continue", thread_id, selection=codex_engine.LATEST_ASTRA, effort=mode)
        result = _one(events, "result")
        assert result["model"] == MODEL
        assert not thread_id or result["thread_id"] == thread_id
        thread_id = result["thread_id"]
    (rollout,) = model.codex_home.glob(f"sessions/*/*/*/*{thread_id}.jsonl")
    records = map(json.loads, rollout.read_text().splitlines())
    assert [r["payload"]["effort"] for r in records if r["type"] == "turn_context"] == choices
    usage = map(json.loads, (ctx["DATA"] / "codex_usage.jsonl").read_text().splitlines())
    assert [r["effort"] for r in usage] == choices


@pytest.mark.asyncio
async def test_missing_persistent_never_spends_a_turn_on_another_effort(model, ctx, monkeypatch):
    async def catalog(client):
        return [{"value": MODEL, "reasoning_levels": ["max"]}]

    monkeypatch.setattr(codex_engine, "_catalog", catalog)
    events = await _run(model, ctx, "continue", selection=codex_engine.LATEST_ASTRA, effort="persistent")
    assert "Persistent is unavailable" in str(_one(events, "error")["exc"])
    assert not model.requests
