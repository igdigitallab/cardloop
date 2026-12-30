"""
spec-102 WP5: what the server does with context readings and compaction.

* every branch of a history response carries a ContextReading (no session, missing transcript, after a
  compaction, after a model or backend switch; Claude, Codex, Grok), and compact rows carry their sizes;
* `/compact` is a command in the direct and the queue lane: refused with a code, nothing put in front
  of it, nothing consumed, never steered, no episode, no reconciler;
* early compaction: off by default, per chat, once, labelled `early`, native for Codex;
* handoff or nothing on every engine; the stored readings; the background run.

Engines are fakes; no SDK, no CLI, no network, and every file is under tmp_path.
"""
import asyncio
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).parent))

import context_meter
import grok_engine
import history_index
import providers
import webapp as _webapp
from test_grok_history import a, put_session, q
from test_grok_wiring import (  # noqa: E402,F401 - fixtures used by name
    CHAT_ID, PROJECT_ID, SESSION_KEY, _auth, _grok_info, _sse_events, codex_on, engines, fake_ctx,
    grok_on, isolate,
)

URL = f"/api/projects/{PROJECT_ID}"
OTHER_CHAT = "bbbbbb"
GROK_SID = "01a00000-0000-7000-8000-0000000000c1"
SID = "sid-claude-1"


@pytest.fixture(autouse=True)
def _world(monkeypatch, tmp_path):
    for name in ("CONTEXT_WINDOW", "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "CONTEXT_ROTATION",
                 "CONTEXT_WARN_AT", "CONTEXT_WARN_YELLOW", "CONTEXT_WARN_RED", "CONTEXT_ROTATE_AT",
                 "OLLAMA_CONTEXT_WINDOW"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_webapp, "_sdk_sessions_dir", lambda cwd: tmp_path / "sdk")
    monkeypatch.setattr(_webapp, "_secrets_read", lambda *a, **k: {})
    monkeypatch.setattr(_webapp, "_build_agents_kwargs", lambda *a, **k: {})
    monkeypatch.setattr(_webapp, "_compact_inflight", {})
    monkeypatch.setattr(_webapp, "_early_runs", set())
    monkeypatch.setattr(_webapp, "_last_turn_options", {})
    monkeypatch.setattr(_webapp, "_bg_run_reading", {})
    monkeypatch.setattr(_webapp, "_live_chat", {})
    monkeypatch.setattr(_webapp, "_bg_run_chat", {})
    (tmp_path / "sdk").mkdir()
    history_index._CACHE.clear()


@pytest.fixture
def bus(monkeypatch):
    events: list = []
    real = _webapp._bus_publish

    def publish(session_key, event, persist=True):
        events.append(dict(event))
        real(session_key, event, persist=persist)

    monkeypatch.setattr(_webapp, "_bus_publish", publish)
    return events


@pytest.fixture
def timeline(fake_ctx, monkeypatch):
    """The project timeline, written to tmp_path; returns a reader of its rows."""
    monkeypatch.setattr(_webapp, "_TIMELINE_DATA_DIR", None)
    monkeypatch.setattr(_webapp, "_TIMELINE_TOPICS", None)
    _webapp._timeline_init(fake_ctx)

    def rows(kind):
        path = _webapp._timeline_path(SESSION_KEY)
        if not path.exists():
            return []
        return [r for r in map(json.loads, path.read_text().splitlines()) if r.get("kind") == kind]
    return rows


@pytest.fixture
def app(fake_ctx):
    from aiohttp import web

    a = web.Application(middlewares=[_webapp.auth_middleware])
    a["ctx"] = fake_ctx
    a.router.add_post("/api/projects/{id}/chat", _webapp.api_project_chat)
    a.router.add_post("/api/projects/{id}/chat/steer", _webapp.api_chat_steer)
    a.router.add_post("/api/projects/{id}/rotate", _webapp.api_project_rotate)
    a.router.add_get("/api/projects/{id}/session-history", _webapp.api_project_session_history)
    a.router.add_get("/api/projects/{id}/sessions", _webapp.api_project_sessions)
    a.router.add_get("/api/projects/{id}/chats", _webapp.api_project_chats_list)
    a.router.add_post("/api/projects/{id}/chats", _webapp.api_project_chats_create)
    a.router.add_route("PATCH", "/api/projects/{id}/chats/{chat_id}", _webapp.api_project_chats_patch)
    return a


# ─────────────────────────── helpers ───────────────────────────


def _chat(chat_id=CHAT_ID, provider="claude", **extra):
    return {"id": chat_id, "name": chat_id, "provider": provider, "model": None, **extra}


def _seed(ctx, *chats, active=None):
    _webapp._save_chats(ctx, {PROJECT_ID: {"active": active or chats[0]["id"], "chats": list(chats)}})


def _record(ctx, chat_id=CHAT_ID):
    return next(c for c in _webapp._load_chats(ctx)[PROJECT_ID]["chats"] if c["id"] == chat_id)


def _iso(offset=0.0):
    return datetime.fromtimestamp(time.time() + offset, timezone.utc).isoformat()


def _assistant(size, at, uuid="a1"):
    return {"type": "assistant", "uuid": uuid, "timestamp": at,
            "message": {"role": "assistant", "content": [{"type": "text", "text": "reply"}],
                        "usage": {"input_tokens": 10, "cache_read_input_tokens": size - 1010,
                                  "cache_creation_input_tokens": 1000,
                                  "cache_creation": {"ephemeral_1h_input_tokens": 1000}}}}


def _boundary(at, *, uuid="b1", anchor="s1", pre=612_000, post=14_000, trigger="manual"):
    meta = {"trigger": trigger, "preTokens": pre, "postTokens": post, "durationMs": 61_000}
    if anchor:
        meta["preservedSegment"] = {"anchorUuid": anchor}
    return {"type": "system", "subtype": "compact_boundary", "uuid": uuid, "timestamp": at,
            "compactMetadata": meta}


def _summary(at, *, uuid="s1", parent="b1"):
    return {"type": "user", "uuid": uuid, "parentUuid": parent, "isCompactSummary": True,
            "timestamp": at, "message": {"content": "This session is being continued. SUMMARY"}}


def _transcript(tmp_path, *rows, sid=SID):
    (tmp_path / "sdk" / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


async def _history(client, ctx, query=""):
    resp = await client.get(f"{URL}/session-history{query}", headers=_auth(ctx))
    assert resp.status == 200, await resp.text()
    return await resp.json()


def _compact_row(body):
    rows = [m for m in body["messages"] if m["role"] == "compact"]
    assert len(rows) == 1, body["messages"]
    return rows[0]


def _result(tokens=300_000, *, sid=SID, fresh=1_000, window=1_000_000, **extra):
    return {"type": "result", "session_id": sid, **context_meter.reading("claude", tokens, window),
            "fresh_tokens": fresh, "cache_read_tokens": tokens - fresh if fresh else 0,
            "model_requested": "sonnet", **extra}


def _engine(log, *events, hook=None):
    async def engine(**kwargs):
        log.append(kwargs)
        if hook:
            hook(kwargs)
        for event in events:
            yield dict(event)
    return engine


async def _send(client, ctx, prompt, **body):
    return await client.post(f"{URL}/chat", json={"prompt": prompt, **body}, headers=_auth(ctx))


async def _turn(client, ctx, prompt, **body):
    resp = await _send(client, ctx, prompt, **body)
    assert resp.status == 200, await resp.text()
    return await _sse_events(resp)


async def _settle(ctx):
    """Until the queue is empty and nothing runs."""
    for _ in range(300):
        await asyncio.sleep(0.02)
        if not ctx["running"].get(SESSION_KEY) and not _webapp._chat_queue_get(SESSION_KEY):
            return
    raise AssertionError("the queue did not drain")


async def _drain(ctx, *texts, **item):
    for text in texts:
        _webapp._chat_queue_enqueue(SESSION_KEY, text, item.get("chat_id", CHAT_ID), PROJECT_ID,
                                    **{k: v for k, v in item.items() if k != "chat_id"})
    await _webapp._chat_queue_drain_one(ctx, SESSION_KEY)
    await _settle(ctx)


def _stored(ctx, provider="claude", sid=SID):
    return context_meter.recall(ctx["DATA"], provider, sid)


# ═════════════════════════ history readings ═════════════════════════


async def test_no_session_is_zero_with_the_window_known_for_the_model(aiohttp_client, fake_ctx, app):
    fake_ctx["sessions"].clear()
    _seed(fake_ctx, _chat(model="opus"))
    client = await aiohttp_client(app)
    bare = await _history(client, fake_ctx)
    assert (bare["context_tokens"], bare["context_window"], bare["context_compact_at"]) == (0, None, None)
    context_meter.remember(fake_ctx["DATA"], "claude", "another", tokens=9, window=400_000, model="opus")
    known = await _history(client, fake_ctx)
    assert (known["context_tokens"], known["context_window"], known["context_compact_at"]) == \
        (0, 400_000, 367_000)


async def test_no_session_takes_the_configured_window(aiohttp_client, fake_ctx, app, monkeypatch):
    fake_ctx["sessions"].clear()
    _seed(fake_ctx, _chat())
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "400k")
    client = await aiohttp_client(app)
    assert (await _history(client, fake_ctx))["context_window"] == 400_000


async def test_a_missing_transcript_is_unmeasured_or_the_stored_reading(aiohttp_client, fake_ctx, app):
    _seed(fake_ctx, _chat(session_id=SID))
    client = await aiohttp_client(app)
    nothing = await _history(client, fake_ctx)
    assert nothing["context_tokens"] is None and nothing["messages"] == []
    assert nothing["last_cache_ttl_sec"] is None
    context_meter.remember(fake_ctx["DATA"], "claude", SID, tokens=81_000, window=1_000_000, model="sonnet")
    stored = await _history(client, fake_ctx)
    assert (stored["context_tokens"], stored["context_window"]) == (81_000, 1_000_000)


async def test_a_reply_wins_over_an_older_stored_reading(aiohttp_client, fake_ctx, app, tmp_path):
    _seed(fake_ctx, _chat(session_id=SID))
    context_meter.remember(fake_ctx["DATA"], "claude", SID, tokens=50_000, window=1_000_000, model="sonnet")
    _transcript(tmp_path, _assistant(90_000, _iso(+60)))         # recorded after the stored reading
    client = await aiohttp_client(app)
    body = await _history(client, fake_ctx)
    assert body["context_tokens"] == 90_000 and body["context_approx"] is False
    assert body["last_cache_ttl_sec"] == 3600
    _transcript(tmp_path, _assistant(91_000, _iso(-60)))         # older than the stored reading
    history_index._CACHE.clear()
    assert (await _history(client, fake_ctx))["context_tokens"] == 50_000


async def test_after_a_compaction_the_stored_size_fills_the_meter_and_the_row(
        aiohttp_client, fake_ctx, app, tmp_path):
    _seed(fake_ctx, _chat(session_id=SID))
    _transcript(tmp_path, _assistant(612_000, _iso(-120)), _boundary(_iso(-60)), _summary(_iso(-60)))
    context_meter.remember(fake_ctx["DATA"], "claude", SID, tokens=72_000, window=1_000_000,
                           compact=967_000, fixed=58_000, model="sonnet")
    client = await aiohttp_client(app)
    body = await _history(client, fake_ctx)
    assert (body["context_tokens"], body["context_approx"]) == (72_000, False)
    row = _compact_row(body)
    assert {k: row[k] for k in ("trigger", "pre_tokens", "post_tokens", "post_approx", "duration_ms")} == {
        "trigger": "manual", "pre_tokens": 612_000, "post_tokens": 72_000, "post_approx": False,
        "duration_ms": 61_000}
    assert "parent_uuid" not in row and row["uuid"] == "s1"


async def test_a_stored_reading_older_than_the_boundary_is_not_used(aiohttp_client, fake_ctx, app, tmp_path):
    _seed(fake_ctx, _chat(session_id=SID))
    context_meter.remember(fake_ctx["DATA"], "claude", SID, tokens=612_000, window=1_000_000,
                           fixed=58_000, model="sonnet")
    _transcript(tmp_path, _assistant(612_000, _iso(+30)), _boundary(_iso(+60)), _summary(_iso(+60)))
    client = await aiohttp_client(app)
    body = await _history(client, fake_ctx)
    # the CLI's own postTokens plus what compaction cannot remove, marked as an estimate
    assert (body["context_tokens"], body["context_approx"]) == (72_000, True)
    row = _compact_row(body)
    assert (row["post_tokens"], row["post_approx"]) == (72_000, True)


async def test_the_first_request_after_a_compaction_is_its_real_size(aiohttp_client, fake_ctx, app, tmp_path):
    _seed(fake_ctx, _chat(session_id=SID))
    _transcript(tmp_path, _assistant(612_000, _iso(-120)), _boundary(_iso(-90), trigger="auto"),
                _summary(_iso(-90)), _assistant(74_500, _iso(-60), uuid="a2"))
    client = await aiohttp_client(app)
    body = await _history(client, fake_ctx)
    assert (body["context_tokens"], body["context_approx"]) == (74_500, False)
    row = _compact_row(body)
    assert (row["trigger"], row["post_tokens"], row["post_approx"]) == ("auto", 74_500, False)


async def test_a_summary_without_a_preserved_segment_is_matched_by_its_parent(
        aiohttp_client, fake_ctx, app, tmp_path):
    _seed(fake_ctx, _chat(session_id=SID))
    # the segment names a line that is no summary: only parentUuid links the two
    _transcript(tmp_path, _assistant(612_000, _iso(-120)), _boundary(_iso(-60), anchor="elsewhere"),
                _summary(_iso(-60)))
    client = await aiohttp_client(app)
    row = _compact_row(await _history(client, fake_ctx))
    assert (row["pre_tokens"], row["duration_ms"]) == (612_000, 61_000)


async def test_the_window_follows_the_chats_current_model(aiohttp_client, fake_ctx, app, tmp_path):
    _seed(fake_ctx, _chat(session_id=SID, model="opus"))
    _transcript(tmp_path, _assistant(90_000, _iso(-60)))
    data = fake_ctx["DATA"]
    context_meter.remember(data, "claude", "elsewhere", tokens=5, window=200_000, model="opus")
    context_meter.remember(data, "claude", SID, tokens=90_000, window=1_000_000, model="sonnet")
    client = await aiohttp_client(app)
    body = await _history(client, fake_ctx)
    assert (body["context_window"], body["context_compact_at"]) == (200_000, 167_000)


async def test_a_history_read_takes_the_window_of_the_chat_holding_that_session(
        aiohttp_client, fake_ctx, app, tmp_path):
    _seed(fake_ctx, _chat(session_id="the-active-one", model="sonnet"),
          _chat(OTHER_CHAT, session_id=SID, model="opus"))
    _transcript(tmp_path, _assistant(90_000, _iso(-60)))
    context_meter.remember(fake_ctx["DATA"], "claude", "x1", tokens=5, window=200_000, model="opus")
    context_meter.remember(fake_ctx["DATA"], "claude", "x2", tokens=5, window=1_000_000, model="sonnet")
    client = await aiohttp_client(app)
    body = await _history(client, fake_ctx, f"?session_id={SID}")
    assert (body["context_tokens"], body["context_window"]) == (90_000, 200_000)


async def test_a_chat_moved_to_the_local_backend_gets_its_window_and_no_cost_limits(
        aiohttp_client, fake_ctx, app, tmp_path, monkeypatch):
    async def info():
        return {"available": True, "models": [{"value": "glimmer"}]}

    fake_ctx["ollama_backend_info"] = info
    monkeypatch.setenv("OLLAMA_CONTEXT_WINDOW", "131072")
    _seed(fake_ctx, _chat(session_id=SID, backend="ollama", model="glimmer"))
    _transcript(tmp_path, _assistant(60_000, _iso(-60)))
    context_meter.remember(fake_ctx["DATA"], "claude", SID, tokens=60_000, window=1_000_000, model="sonnet")
    client = await aiohttp_client(app)
    body = await _history(client, fake_ctx)
    assert (body["context_window"], body["context_compact_at"]) == (131_072, 98_072)
    assert body["context_warn_basis"] == "capacity" and body["context_tokens"] == 60_000


async def test_codex_without_a_thread_is_zero(aiohttp_client, fake_ctx, app, codex_on):
    _seed(fake_ctx, _chat(provider="codex"))
    client = await aiohttp_client(app)
    body = await _history(client, fake_ctx)
    assert (body["context_tokens"], body["context_window"], body["provider"]) == (0, None, "codex")


async def test_codex_compact_rows_take_their_sizes_from_the_ledger(
        aiohttp_client, fake_ctx, app, codex_on, monkeypatch):
    _seed(fake_ctx, _chat(provider="codex", codex_thread_id="thread-ctx12345"))

    async def read_thread(tid):
        return {"thread": {"tokenUsage": {"last": {"totalTokens": 24_000}, "modelContextWindow": 258_400},
                           "turns": [{"items": [{"type": "contextCompaction", "id": "item-1",
                                                 "startedAtMs": 1_000, "completedAtMs": 95_000}]}]}}

    monkeypatch.setattr(_webapp._codex, "read_thread", read_thread)
    (fake_ctx["DATA"] / "codex_usage.jsonl").write_text(json.dumps(
        {"thread_id": "thread-ctx12345",
         "compactions": [{"item": "item-1", "trigger": "early", "pre": 245_000, "post": 24_000}]}) + "\n")
    client = await aiohttp_client(app)
    body = await _history(client, fake_ctx)
    assert (body["context_tokens"], body["context_compact_at"]) == (24_000, 244_800)
    row = _compact_row(body)
    assert (row["trigger"], row["pre_tokens"], row["post_tokens"], row["duration_ms"]) == \
        ("early", 245_000, 24_000, 94_000)


async def test_codex_history_restores_an_old_compaction_from_its_own_rollout(
        aiohttp_client, fake_ctx, app, codex_on, monkeypatch, tmp_path):
    tid = "thread-ctx12345"
    _seed(fake_ctx, _chat(provider="codex", codex_thread_id=tid))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    path = tmp_path / "sessions" / f"rollout-date-{tid}.jsonl"
    path.parent.mkdir()

    def count(sec, total, *, boundary=False):
        last = {"input_tokens": 0 if boundary else total - 10, "output_tokens": 0 if boundary else 10,
                "total_tokens": total}
        return {"timestamp": f"1970-01-01T00:00:{sec:02d}.000Z", "type": "event_msg", "payload": {
            "type": "token_count", "info": {"last_token_usage": last, "model_context_window": 258_400}}}

    def done(item, start, end, thread=tid):
        return {"type": "event_msg", "payload": {"type": "item_completed", "thread_id": thread,
                "item": {"type": "ContextCompaction", "id": item},
                "started_at_ms": start * 1000, "completed_at_ms": end * 1000}}

    path.write_text("\n".join(map(json.dumps, [
        count(1, 244_918), count(3, 150_123),  # summarizer
        {"type": "compacted", "payload": {"message": "x" * 100_000}},
        count(4, 21_341, boundary=True), done("first", 2, 5),
        count(6, 120_000), count(8, 85_000), done("incomplete", 7, 9),
        count(10, 231_000), count(12, 19_000, boundary=True), done("foreign", 11, 13, "other"),
        count(14, 35_000),
    ])))

    async def read_thread(thread_id):
        items = [{"type": "userMessage", "content": [{"type": "text", "text": "start"}]}]
        items.extend({"type": "contextCompaction", "id": item, "startedAtMs": start * 1000,
                      "completedAtMs": end * 1000} for item, start, end in
                     [("first", 2, 5), ("incomplete", 7, 9), ("foreign", 11, 13)])
        return {"thread": {"id": thread_id, "path": str(path), "turns": [{"items": items}]}}

    monkeypatch.setattr(_webapp._codex, "read_thread", read_thread)
    client = await aiohttp_client(app)
    body = await _history(client, fake_ctx)
    assert body["context_tokens"] == 35_000
    first, incomplete, foreign = [r for r in body["messages"] if r["role"] == "compact"]
    assert (first["trigger"], first["pre_tokens"], first["post_tokens"]) == ("auto", 244_918, 21_341)
    assert incomplete["post_tokens"] is None
    assert foreign["pre_tokens"] is foreign["post_tokens"] is None
    path = path.rename(tmp_path / path.name)  # same name, outside the session store
    first = (await _history(client, fake_ctx))["messages"][1]
    assert first["pre_tokens"] is first["post_tokens"] is None


@pytest.fixture
def grok_rows(monkeypatch):
    rows = [{"role": "user", "text": "hi", "tools": [], "uuid": "u1"},
            {"role": "compact", "text": "", "tools": [], "uuid": "ev@1", "trigger": "manual",
             "pre_tokens": 210_000, "post_tokens": 7_532, "post_approx": True, "duration_ms": 73_000}]

    async def messages(ctx, cwd, sid, **kw):
        return [dict(r) for r in rows], {"context_window": 256_000, "feed_id": "grok:updates",
                                         "context_tokens": 1_342}

    monkeypatch.setattr(_webapp, "_grok_session_messages", messages)
    return rows


async def test_grok_size_comes_from_the_store_never_from_its_files(
        aiohttp_client, fake_ctx, app, grok_on, grok_rows):
    _seed(fake_ctx, _chat(provider="grok", grok_session_id="g-1"))
    client = await aiohttp_client(app)
    unmeasured = await _history(client, fake_ctx)
    assert unmeasured["context_tokens"] is None and unmeasured["context_window"] == 256_000
    assert unmeasured["context_compact_at"] == 204_800 and unmeasured["feed_id"] == "grok:updates"
    context_meter.remember(fake_ctx["DATA"], "grok", "g-1", tokens=13_792, window=256_000, model="grok-4.7")
    assert (await _history(client, fake_ctx))["context_tokens"] == 13_792


@pytest.fixture
def grok_session(monkeypatch, tmp_path, fake_ctx):
    """A real session directory on disk whose `signals.json` holds the usual 10x too low size."""
    home = tmp_path / "grok-home"
    home.mkdir()
    monkeypatch.setattr(_webapp._grok, "grok_home", lambda ctx=None: home)
    cwd = fake_ctx["topics"][SESSION_KEY]["cwd"]
    put_session(home, cwd, GROK_SID, [q("hello"), a("done")],
                signals={"contextTokensUsed": 1_342, "contextWindowTokens": 256_000})
    grok_engine.record_session_binding(fake_ctx["DATA"], GROK_SID, cwd)     # the cockpit's witness
    return GROK_SID


async def test_grok_after_a_reload_shows_the_last_request_not_its_signals_file(
        aiohttp_client, fake_ctx, app, grok_on, grok_session):
    _seed(fake_ctx, _chat(provider="grok", grok_session_id=grok_session))
    context_meter.remember(fake_ctx["DATA"], "grok", grok_session, tokens=13_792, window=256_000,
                           model="grok-4.7")
    client = await aiohttp_client(app)
    body = await _history(client, fake_ctx)
    assert (body["context_tokens"], body["context_window"]) == (13_792, 256_000)
    assert body["feed_id"] == "grok:chat" and [m["role"] for m in body["messages"]] == ["user", "assistant"]


async def test_grok_without_a_session_is_zero(aiohttp_client, fake_ctx, app, grok_on):
    _seed(fake_ctx, _chat(provider="grok"))
    client = await aiohttp_client(app)
    assert (await _history(client, fake_ctx))["context_tokens"] == 0


async def test_an_early_compaction_still_reads_early_after_a_reload(
        aiohttp_client, fake_ctx, app, timeline, grok_on, grok_rows):
    _seed(fake_ctx, _chat(provider="grok", grok_session_id="g-1"))
    client = await aiohttp_client(app)
    assert _compact_row(await _history(client, fake_ctx))["trigger"] == "manual"
    _webapp._timeline_append(SESSION_KEY, {"kind": "session_compacted", "trigger": "early",
                                           "item_id": "ev@1"})
    assert _compact_row(await _history(client, fake_ctx))["trigger"] == "early"


# ═════════════════════════ a row reads the same after a reload ═════════════════════════


ROW_KEYS = ("trigger", "pre_tokens", "post_tokens", "post_approx", "duration_ms")


def _noted(ctx, provider="claude", **event):
    """What an engine reports when a compaction finishes: the event the live feed showed."""
    _webapp._register_note_compaction(ctx)
    event = {"type": "compact", "trigger": "manual", "pre_tokens": 612_000, "post_tokens": 37_000,
             "post_approx": False, "duration_ms": 62_000, "item_id": "s1", **event}
    ctx["note_compaction"](SESSION_KEY, provider, event)
    return {k: event[k] for k in ROW_KEYS}


def _shown(row):
    return {k: row[k] for k in ROW_KEYS}


@pytest.mark.parametrize("live", [{}, {"post_approx": True, "trigger": "auto"}, {"post_tokens": None}],
                         ids=["measured", "estimate", "unknown size"])
async def test_a_claude_row_keeps_the_numbers_it_showed_live(
        aiohttp_client, fake_ctx, app, tmp_path, timeline, live):
    _seed(fake_ctx, _chat(session_id=SID))
    # the next answer's request is larger than what was measured at the boundary
    _transcript(tmp_path, _assistant(612_000, _iso(-120)), _boundary(_iso(-90)), _summary(_iso(-90)),
                _assistant(39_000, _iso(-60), uuid="a2"))
    shown = _noted(fake_ctx, **live)
    client = await aiohttp_client(app)
    body = await _history(client, fake_ctx)
    assert _shown(_compact_row(body)) == shown
    assert body["context_tokens"] == 39_000          # the meter is the latest request, not the row


async def test_a_compaction_the_timeline_does_not_know_reads_the_transcript(
        aiohttp_client, fake_ctx, app, tmp_path, timeline):
    _seed(fake_ctx, _chat(session_id=SID))
    _transcript(tmp_path, _assistant(612_000, _iso(-120)), _boundary(_iso(-90)), _summary(_iso(-90)),
                _assistant(39_000, _iso(-60), uuid="a2"))
    _noted(fake_ctx, item_id="another-compaction")
    client = await aiohttp_client(app)
    assert _shown(_compact_row(await _history(client, fake_ctx))) == {
        "trigger": "manual", "pre_tokens": 612_000, "post_tokens": 39_000, "post_approx": False,
        "duration_ms": 61_000}


async def test_a_record_in_the_rotated_timeline_is_found_and_a_newer_one_wins(
        aiohttp_client, fake_ctx, app, tmp_path, timeline):
    _seed(fake_ctx, _chat(session_id=SID))
    _transcript(tmp_path, _assistant(612_000, _iso(-120)), _boundary(_iso(-90)), _summary(_iso(-90)))
    shown = _noted(fake_ctx)
    path = _webapp._timeline_path(SESSION_KEY)
    path.rename(path.with_suffix(".jsonl.1"))
    client = await aiohttp_client(app)
    assert _shown(_compact_row(await _history(client, fake_ctx))) == shown
    newer = _noted(fake_ctx, post_tokens=38_000)
    assert _shown(_compact_row(await _history(client, fake_ctx))) == newer


async def test_a_codex_row_keeps_the_numbers_it_showed_live(
        aiohttp_client, fake_ctx, app, timeline, codex_on, monkeypatch):
    _seed(fake_ctx, _chat(provider="codex", codex_thread_id="thread-ctx12345"))

    async def read_thread(tid):
        return {"thread": {"tokenUsage": {"last": {"totalTokens": 30_000}, "modelContextWindow": 258_400},
                           "turns": [{"items": [{"type": "contextCompaction", "id": "item-1",
                                                 "startedAtMs": 1_000, "completedAtMs": 95_000}]}]}}

    monkeypatch.setattr(_webapp._codex, "read_thread", read_thread)
    shown = _noted(fake_ctx, "codex", item_id="item-1", trigger="early", pre_tokens=245_000,
                   post_tokens=24_000, duration_ms=93_000)          # no ledger line at all
    client = await aiohttp_client(app)
    assert _shown(_compact_row(await _history(client, fake_ctx))) == shown


async def test_a_grok_row_keeps_the_numbers_it_showed_live(
        aiohttp_client, fake_ctx, app, timeline, grok_on, grok_rows):
    _seed(fake_ctx, _chat(provider="grok", grok_session_id="g-1"))
    shown = _noted(fake_ctx, "grok", item_id="ev@1", trigger="auto", pre_tokens=209_000,
                   post_tokens=7_600, post_approx=True, duration_ms=74_111)
    client = await aiohttp_client(app)
    assert _shown(_compact_row(await _history(client, fake_ctx))) == shown


async def test_a_page_without_a_compact_row_never_reads_the_timeline(
        aiohttp_client, fake_ctx, app, tmp_path, grok_on, grok_rows, monkeypatch):
    def scan(session_key, ids):
        raise AssertionError("the timeline was scanned")

    monkeypatch.setattr(_webapp, "_recorded_compactions", scan)
    _seed(fake_ctx, _chat(session_id=SID), _chat(OTHER_CHAT, provider="grok", grok_session_id="g-1"))
    _transcript(tmp_path, _assistant(90_000, _iso(-60)))
    client = await aiohttp_client(app)
    await _history(client, fake_ctx)
    # the compaction exists but sits above the page asked for
    grok_rows.append({"role": "assistant", "text": "later", "tools": [], "uuid": "a9"})
    body = await _history(client, fake_ctx, f"?chat_id={OTHER_CHAT}&limit=1")
    assert [m["role"] for m in body["messages"]] == ["assistant"]


async def test_the_session_list_shows_the_stored_grok_size(
        aiohttp_client, fake_ctx, app, grok_on, monkeypatch):
    _seed(fake_ctx, _chat(provider="grok", grok_session_id="g-1"))
    monkeypatch.setattr(_webapp._grok_history, "list_sessions",
                        lambda *a, **k: [{"id": "g-1"}, {"id": "g-2"}])
    context_meter.remember(fake_ctx["DATA"], "grok", "g-1", tokens=13_792)
    client = await aiohttp_client(app)
    resp = await client.get(f"{URL}/sessions", headers=_auth(fake_ctx))
    assert {s["session_id"]: s["context_tokens"] for s in (await resp.json())["sessions"]} == \
        {"g-1": 13_792, "g-2": None}


# ═════════════════════════ /compact is a command ═════════════════════════


def _nothing_started(ctx, log):
    assert not log and not ctx["running"].get(SESSION_KEY)
    assert not _webapp._chat_queue_get(SESSION_KEY)


@pytest.mark.parametrize("chat", [_chat(), _chat(provider="codex")], ids=["claude", "codex"])
async def test_compact_without_a_session_is_refused_before_anything(
        aiohttp_client, fake_ctx, app, codex_on, monkeypatch, chat):
    log: list = []
    fake_ctx["sessions"].clear()
    fake_ctx["run_engine"] = fake_ctx["run_codex_engine"] = _engine(log)
    _seed(fake_ctx, chat)
    pack = []
    monkeypatch.setattr(_webapp._context_pack, "assemble", lambda *a, **k: pack.append(1) or "PACK")
    client = await aiohttp_client(app)
    for busy in (False, True):                      # refused before the busy branch too
        if busy:
            fake_ctx["running"][SESSION_KEY] = True
        resp = await _send(client, fake_ctx, "/compact", chat_id=CHAT_ID)
        assert resp.status == 409
        assert (await resp.json())["code"] == "nothing_to_compact"
    fake_ctx["running"].clear()
    _nothing_started(fake_ctx, log)
    assert not pack


async def test_the_flat_session_answers_for_the_active_chat_only(aiohttp_client, fake_ctx, app):
    log: list = []
    fake_ctx["run_engine"] = _engine(log)
    fake_ctx["sessions"][SESSION_KEY] = "active-chats-session"
    _seed(fake_ctx, _chat(session_id="active-chats-session"), _chat(OTHER_CHAT))
    client = await aiohttp_client(app)
    # another tab, and a chat that does not exist (404 before any provider's own refusal)
    for chat_id, status in ((OTHER_CHAT, 409), ("cccccc", 404)):
        resp = await _send(client, fake_ctx, "/compact", chat_id=chat_id)
        assert resp.status == status, chat_id
    _nothing_started(fake_ctx, log)


async def test_an_engine_that_cannot_compact_says_so(aiohttp_client, fake_ctx, app, monkeypatch):
    log: list = []
    fake_ctx["run_engine"] = _engine(log)
    _seed(fake_ctx, _chat(session_id=SID))
    monkeypatch.setitem(providers.CLAUDE_CAPABILITIES, "compact", False)
    client = await aiohttp_client(app)
    resp = await _send(client, fake_ctx, "/compact", chat_id=CHAT_ID)
    assert resp.status == 409 and (await resp.json())["code"] == "compact_unsupported"
    _nothing_started(fake_ctx, log)
    await _drain(fake_ctx, "/compact")
    assert not log
    errors = [e for e in _webapp._live_turns[SESSION_KEY]["events"] if e.get("type") == "error"]
    assert errors and errors[0]["code"] == "compact_unsupported"


def _armed(for_provider="claude"):
    return {"text": "ARMED-BLOCK", "created_at": 1.0, "from_label": "a", "to_label": "b",
            "for_provider": for_provider, "for_backend": ""}


@pytest.mark.parametrize("lane", ["direct", "queue"])
@pytest.mark.parametrize("armed_for", ["claude", "codex"])     # codex = stale for this chat
async def test_compact_consumes_no_handoff_and_starts_no_episode(
        aiohttp_client, fake_ctx, app, monkeypatch, lane, armed_for):
    log: list = []
    reconciled, episodes = [], []
    fake_ctx["run_engine"] = _engine(log, _result(72_000))
    fake_ctx["pending_handoff"] = {SESSION_KEY: "PENDING-SUMMARY"}
    fake_ctx["reconcile_board"] = AsyncMock(side_effect=lambda **k: reconciled.append(k))
    monkeypatch.setattr(_webapp, "_bg_continue_reset", lambda sk: episodes.append(sk))
    monkeypatch.setattr(_webapp, "_maybe_schedule_bg_continuation", lambda *a: None)   # turn END, not ours
    options = {"ask_mode": True}
    _webapp._last_turn_options[SESSION_KEY] = dict(options)
    _seed(fake_ctx, _chat(session_id=SID, runtime_handoff=_armed(armed_for)))
    client = await aiohttp_client(app)
    if lane == "direct":
        await _turn(client, fake_ctx, "/compact keep the plan", chat_id=CHAT_ID)
    else:
        await _drain(fake_ctx, "/compact keep the plan")
    await asyncio.sleep(0.05)
    assert [k["prompt"] for k in log] == ["/compact keep the plan"]
    assert log[0]["resume_session_id"] == SID
    assert _record(fake_ctx)["runtime_handoff"] == _armed(armed_for)
    assert fake_ctx["pending_handoff"] == {SESSION_KEY: "PENDING-SUMMARY"}
    assert not reconciled and not episodes
    if lane == "direct":
        assert _webapp._last_turn_options[SESSION_KEY] == options


@pytest.mark.parametrize("lane", ["direct", "queue"])
async def test_a_session_gone_since_ends_the_turn_and_the_engine_is_not_called(
        aiohttp_client, fake_ctx, app, monkeypatch, lane):
    log: list = []
    fake_ctx["run_engine"] = _engine(log, _result())
    fake_ctx["pending_handoff"] = {SESSION_KEY: "PENDING-SUMMARY"}
    _seed(fake_ctx, _chat(session_id=SID))

    async def gone(*a, **k):
        return None

    monkeypatch.setattr(_webapp, "_live_resume_id", gone)
    pack: list = []
    monkeypatch.setattr(_webapp._context_pack, "assemble", lambda *a, **k: pack.append(a[2]) or "PACK")
    client = await aiohttp_client(app)
    if lane == "direct":
        events = await _turn(client, fake_ctx, "/compact", chat_id=CHAT_ID)
        assert [e["code"] for e in events if e.get("type") == "error"] == ["nothing_to_compact"]
        assert events[-1]["type"] == "done"
    else:
        await _drain(fake_ctx, "/compact", "after it")
    ring = list(_webapp._live_turns[SESSION_KEY]["events"])
    assert not fake_ctx["running"].get(SESSION_KEY)
    assert not [p for p in pack if p.startswith("/compact")]
    if lane == "direct":
        assert not log
        assert [e["code"] for e in ring if e.get("type") == "error"] == ["nothing_to_compact"]
        assert [e["outcome"] for e in ring if e.get("kind") == "run_end"] == ["fail"]
    else:   # the refusal released the slot and the queue went on
        assert [k["prompt"] for k in log if k["prompt"] == "/compact"] == []
        assert len(log) == 1 and log[0]["prompt"].endswith("after it")
    assert fake_ctx["pending_handoff"].get(SESSION_KEY) == (None if lane == "queue" else "PENDING-SUMMARY")


async def test_a_chat_deleted_while_its_compact_is_being_accepted_compacts_nothing(
        aiohttp_client, fake_ctx, app, monkeypatch):
    log: list = []
    fake_ctx["run_engine"] = _engine(log, _result())
    fake_ctx["sessions"][SESSION_KEY] = "other-chats-session"
    _seed(fake_ctx, _chat(session_id=SID), _chat(OTHER_CHAT, session_id="other-chats-session"),
          active=OTHER_CHAT)

    async def delete_meanwhile(*a, **k):        # an await between the refusal check and the run
        _seed(fake_ctx, _chat(OTHER_CHAT, session_id="other-chats-session"))
        return "", ""

    monkeypatch.setattr(_webapp, "_resolve_run_backend", delete_meanwhile)
    client = await aiohttp_client(app)
    events = await _turn(client, fake_ctx, "/compact", chat_id=CHAT_ID)
    assert not log
    assert [e["code"] for e in events if e.get("type") == "error"] == ["nothing_to_compact"]


async def test_compact_is_never_steered_into_a_running_turn(aiohttp_client, fake_ctx, app):
    client_ = SimpleNamespace(query=AsyncMock(), interrupt=AsyncMock())
    fake_ctx["running"][SESSION_KEY] = client_
    fake_ctx["live_clients"] = {SESSION_KEY: SimpleNamespace(client=client_)}
    _seed(fake_ctx, _chat(session_id=SID))
    client = await aiohttp_client(app)
    events = await _turn(client, fake_ctx, "/compact", chat_id=CHAT_ID)
    assert [e["type"] for e in events] == ["queued"]
    resp = await client.post(f"{URL}/chat/steer", json={"text": "/compact now"}, headers=_auth(fake_ctx))
    assert (await resp.json())["steered"] is False
    client_.query.assert_not_awaited()


async def test_two_chats_compact_commands_are_not_each_others_duplicate(aiohttp_client, fake_ctx, app):
    fake_ctx["running"][SESSION_KEY] = True
    _seed(fake_ctx, _chat(session_id=SID), _chat(OTHER_CHAT, session_id="sid-2"))
    client = await aiohttp_client(app)
    await _turn(client, fake_ctx, "/compact", chat_id=CHAT_ID)
    other = await _turn(client, fake_ctx, "/compact", chat_id=OTHER_CHAT)
    again = await _turn(client, fake_ctx, "/compact", chat_id=CHAT_ID)
    assert "duplicate" not in other[0] and again[0].get("duplicate") is True
    assert [i["chat_id"] for i in _webapp._chat_queue_get(SESSION_KEY)] == [CHAT_ID, OTHER_CHAT]


# ═════════════════════════ events, labels, the timeline ═════════════════════════


def _compaction_events(fake_ctx):
    """An engine that compacts the way a real one does: it notes it, then yields it."""
    done = {"type": "compact", "trigger": "manual", "pre_tokens": 612_000, "post_tokens": 72_000,
            "post_approx": False, "duration_ms": 61_000, "item_id": "s1"}

    async def engine(**kwargs):
        yield {"type": "compact_start", "trigger": "manual", "pre_tokens": 612_000, "started_at": time.time()}
        kwargs["ctx"]["note_compaction"](kwargs["session_key"], "claude", dict(done))
        yield dict(done)
        yield {"type": "compact_start", "trigger": "manual", "pre_tokens": 72_000, "started_at": time.time()}
        yield {"type": "compact_failed", "trigger": "manual", "error": "x", "cancelled": False}
        yield {"type": "context", **context_meter.reading("claude", 72_000, 1_000_000)}
        yield _result(72_000, fresh=0)

    _webapp._register_note_compaction(fake_ctx)
    return engine


@pytest.mark.parametrize("early", [True, False])
async def test_a_queued_compaction_is_labelled_early_only_when_the_cockpit_queued_it(
        fake_ctx, bus, timeline, early):
    fake_ctx["run_engine"] = _compaction_events(fake_ctx)
    fake_ctx["context_warned"] = {SESSION_KEY}
    _seed(fake_ctx, _chat(session_id=SID))
    await _drain(fake_ctx, "/compact", early=early)
    label = "early" if early else "manual"
    kinds = ("compact_start", "compact", "compact_failed")
    assert [e["trigger"] for e in bus if e.get("type") in kinds] == [label] * 4
    ring = [e for e in _webapp._live_turns[SESSION_KEY]["events"] if e.get("type") in kinds]
    assert [e["trigger"] for e in ring] == [label] * 4
    (row,) = timeline("session_compacted")
    assert {k: row[k] for k in ("provider", "trigger", "pre_tokens", "post_tokens", "duration_ms")} == {
        "provider": "claude", "trigger": label, "pre_tokens": 612_000, "post_tokens": 72_000,
        "duration_ms": 61_000}
    assert SESSION_KEY not in fake_ctx["context_warned"], "the warning is re-armed"
    assert not _webapp._early_runs


async def test_a_parked_early_compaction_stays_early(fake_ctx):
    async def down():
        return {"available": False, "error": "gpu busy", "models": []}

    fake_ctx["ollama_backend_info"] = down
    _seed(fake_ctx, _chat(session_id=SID, backend="ollama"))
    _webapp._chat_queue_enqueue(SESSION_KEY, "/compact", CHAT_ID, PROJECT_ID, early=True)
    await _webapp._chat_queue_drain_one(fake_ctx, SESSION_KEY)
    for _ in range(100):
        await asyncio.sleep(0.02)
        if not fake_ctx["running"].get(SESSION_KEY):
            break
    (parked,) = _webapp._chat_queue_get(SESSION_KEY)
    assert parked["early"] is True and parked["not_before"] > time.time()


async def test_the_direct_stream_forwards_compaction_and_sub_agent_sizes(aiohttp_client, fake_ctx, app):
    log: list = []
    fake_ctx["run_engine"] = _engine(
        log,
        {"type": "compact_start", "trigger": "auto", "pre_tokens": 1, "started_at": 5.0},
        {"type": "compact", "trigger": "auto", "pre_tokens": 1, "post_tokens": 2, "post_approx": False,
         "duration_ms": 3, "item_id": None},
        {"type": "compact_failed", "trigger": "auto", "error": None, "cancelled": True},
        {"type": "subagent", "subtype": "progress", "task_id": "t1", "context_tokens": 45_000,
         "context_window": 200_000},
        {"type": "subagent", "subtype": "progress", "task_id": "t2"},
        _result(cache_ttl_sec=3600))
    _seed(fake_ctx, _chat(session_id=SID))
    client = await aiohttp_client(app)
    events = await _turn(client, fake_ctx, "hello", chat_id=CHAT_ID)
    (frame,) = [e for e in events if e.get("type") == "result"]
    assert (frame["cache_ttl_sec"], frame["provider"], frame["session_id"]) == (3600, "claude", SID)
    compaction = [e for e in events if e.get("type", "").startswith("compact")]
    assert [e["type"] for e in compaction] == ["compact_start", "compact", "compact_failed"]
    assert all(isinstance(e.get("seq"), int) for e in compaction)
    sized, bare = [e for e in events if e.get("type") == "subagent"]
    assert (sized["context_tokens"], sized["context_window"]) == (45_000, 200_000)
    assert "context_tokens" not in bare


async def test_a_queued_turn_moves_the_meter_while_it_runs(fake_ctx, bus):
    release = asyncio.Event()

    async def engine(**kwargs):
        yield {"type": "context", **context_meter.reading("claude", 90_000, 1_000_000)}
        await release.wait()
        yield _result(91_000)

    fake_ctx["run_engine"] = engine
    _seed(fake_ctx, _chat(session_id=SID))
    _webapp._chat_queue_enqueue(SESSION_KEY, "hello", CHAT_ID, PROJECT_ID)
    await _webapp._chat_queue_drain_one(fake_ctx, SESSION_KEY)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if any(e.get("type") == "context" for e in bus):
            break
    (live,) = [e for e in bus if e.get("type") == "context"]
    assert live["context_tokens"] == 90_000 and live["chat_id"] == CHAT_ID and isinstance(live["seq"], int)
    assert fake_ctx["running"].get(SESSION_KEY), "published before the turn ended"
    release.set()
    await _settle(fake_ctx)


def _live_client(sid=SID, model="sonnet", local=False):
    meter = SimpleNamespace(session_id=sid, model=model, local=local)
    return SimpleNamespace(client=SimpleNamespace(_cardloop_context=meter))


async def test_a_background_run_moves_the_meter_and_stores_it_at_the_end(fake_ctx, bus, monkeypatch):
    fake_ctx["live_clients"] = {SESSION_KEY: _live_client()}
    fake_ctx["sessions"][SESSION_KEY] = "the-active-tabs-session"      # not the client's
    monkeypatch.setattr(_webapp, "_WEBAPP_CTX", fake_ctx)
    reading = context_meter.reading("claude", 123_000, 1_000_000)
    _webapp._bg_run_event(SESSION_KEY, "start")
    _webapp._bg_run_event(SESSION_KEY, "event", event={"type": "context", **reading})
    assert _stored(fake_ctx) is None, "stored at the end of the run"
    (live,) = [e for e in bus if e.get("type") == "context"]
    assert live["bg"] is True and isinstance(live["seq"], int)
    assert any(e.get("type") == "context" for e in _webapp._live_turns[SESSION_KEY]["events"])
    _webapp._bg_run_event(SESSION_KEY, "end")
    assert _stored(fake_ctx)["tokens"] == 123_000
    assert _stored(fake_ctx)["model"] == "sonnet"
    assert context_meter.recall(fake_ctx["DATA"], "claude", "the-active-tabs-session") is None


async def test_a_background_compaction_is_shown_and_its_estimate_is_not_stored(
        fake_ctx, bus, monkeypatch):
    fake_ctx["live_clients"] = {SESSION_KEY: _live_client()}
    monkeypatch.setattr(_webapp, "_WEBAPP_CTX", fake_ctx)
    estimate = context_meter.reading("claude", 72_000, 1_000_000, approx=True)
    _webapp._bg_run_event(SESSION_KEY, "start")
    for event in ({"type": "compact_start", "trigger": "auto", "pre_tokens": 612_000, "started_at": 1.0},
                  {"type": "compact", "trigger": "auto", "pre_tokens": 612_000, "post_tokens": 72_000},
                  {"type": "context", **estimate},
                  {"type": "compact_failed", "trigger": "auto", "error": None, "cancelled": True}):
        _webapp._bg_run_event(SESSION_KEY, "event", event=event)
    _webapp._bg_run_event(SESSION_KEY, "end")
    assert [e["type"] for e in bus if e.get("bg") and e.get("type")] == \
        ["compact_start", "compact", "context", "compact_failed"]
    assert _stored(fake_ctx) is None


def _bg_events(bus):
    return [e for e in bus if e.get("source") == "bg" or e.get("bg")]


@pytest.mark.parametrize("lane", ["direct", "queue"])
async def test_a_background_run_belongs_to_the_chat_whose_turn_last_ran(
        aiohttp_client, fake_ctx, app, bus, monkeypatch, lane):
    monkeypatch.setattr(_webapp, "_WEBAPP_CTX", fake_ctx)
    fake_ctx["run_engine"] = _engine([], _result(sid="sid-b"))
    _seed(fake_ctx, _chat(session_id=SID), _chat(OTHER_CHAT, session_id="sid-b"), active=CHAT_ID)
    client = await aiohttp_client(app)
    if lane == "direct":
        await _turn(client, fake_ctx, "hello", chat_id=OTHER_CHAT)
    else:
        await _drain(fake_ctx, "hello", chat_id=OTHER_CHAT)
    fake_ctx["live_clients"] = {SESSION_KEY: _live_client(sid="sid-b")}
    fake_ctx["sessions"][SESSION_KEY] = SID                 # the active tab's session, not the client's
    bus.clear()
    reading = context_meter.reading("claude", 123_000, 1_000_000)
    _webapp._bg_run_event(SESSION_KEY, "start")
    _webapp._bg_run_event(SESSION_KEY, "text", "woke up")
    _webapp._bg_run_event(SESSION_KEY, "event", event={"type": "context", **reading})
    assert _webapp._live_turns[SESSION_KEY]["chat_id"] == OTHER_CHAT
    _webapp._bg_run_event(SESSION_KEY, "end")
    events = _bg_events(bus)
    assert [e.get("kind") or e.get("type") for e in events] == ["run_start", "text", "context", "run_end"]
    assert [e["chat_id"] for e in events] == [OTHER_CHAT] * 4
    assert events[-1]["session_id"] == "sid-b"
    assert _stored(fake_ctx, sid="sid-b")["tokens"] == 123_000 and _stored(fake_ctx) is None


async def test_a_run_keeps_its_owner_when_the_next_turn_claims_the_client(fake_ctx, bus, monkeypatch):
    monkeypatch.setattr(_webapp, "_WEBAPP_CTX", fake_ctx)
    _seed(fake_ctx, _chat(session_id=SID), _chat(OTHER_CHAT, session_id="sid-b"))
    _webapp._claim_live_client(SESSION_KEY, PROJECT_ID, CHAT_ID)
    fake_ctx["live_clients"] = {SESSION_KEY: _live_client(sid=None)}      # a client that cannot say
    _webapp._bg_run_event(SESSION_KEY, "start")
    _webapp._bg_run_event(SESSION_KEY, "event",
                          event={"type": "context", **context_meter.reading("claude", 5_000, 1_000_000)})
    _webapp._claim_live_client(SESSION_KEY, PROJECT_ID, OTHER_CHAT)     # the next turn, before the close
    _webapp._bg_run_event(SESSION_KEY, "end")
    assert {e["chat_id"] for e in _bg_events(bus)} == {CHAT_ID}
    assert _stored(fake_ctx)["tokens"] == 5_000, "the owner's session when the client names none"
    assert _stored(fake_ctx, sid="sid-b") is None


async def test_a_deferred_run_claims_the_client_for_the_chat_of_the_session_it_resumes(
        fake_ctx, monkeypatch):
    monkeypatch.setattr(_webapp, "_notify_operator", AsyncMock())
    monkeypatch.setattr(_webapp, "_load_deferred", lambda: [])
    fake_ctx["run_engine"] = _engine([], _result(sid="sid-b"))
    _seed(fake_ctx, _chat(session_id=SID), _chat(OTHER_CHAT, session_id="sid-b"))
    _webapp._claim_live_client(SESSION_KEY, PROJECT_ID, CHAT_ID)
    await _webapp._execute_deferred(fake_ctx, {"id": "d1", "session_key": SESSION_KEY, "project": PROJECT_ID,
                                              "prompt": "later", "resume_session_id": "sid-b"})
    assert _webapp._live_chat[SESSION_KEY] == (PROJECT_ID, OTHER_CHAT)


def test_an_unreadable_chat_file_never_ends_a_run(fake_ctx, bus, monkeypatch):
    def broken(ctx):
        raise KeyError("DATA")

    monkeypatch.setattr(_webapp, "_WEBAPP_CTX", fake_ctx)
    monkeypatch.setattr(_webapp, "_load_chats", broken)
    assert _webapp._chat_holding(fake_ctx, SID) == (None, None)
    _webapp._claim_live_client(SESSION_KEY, PROJECT_ID, CHAT_ID)
    _webapp._bg_run_event(SESSION_KEY, "start")
    _webapp._bg_run_event(SESSION_KEY, "end")
    assert [e["kind"] for e in _bg_events(bus)] == ["run_start", "run_end"]


async def test_a_turn_that_only_failed_does_not_take_the_client_over(aiohttp_client, fake_ctx, app):
    _webapp._claim_live_client(SESSION_KEY, PROJECT_ID, CHAT_ID)
    fake_ctx["run_engine"] = _engine([], {"type": "error", "exc": RuntimeError("could not connect")})
    _seed(fake_ctx, _chat(session_id=SID), _chat(OTHER_CHAT, session_id="sid-b"))
    client = await aiohttp_client(app)
    await _turn(client, fake_ctx, "hello", chat_id=OTHER_CHAT)
    assert _webapp._live_chat[SESSION_KEY] == (PROJECT_ID, CHAT_ID)


async def test_an_adapter_turn_leaves_the_claude_client_with_its_chat(
        aiohttp_client, fake_ctx, app, codex_on):
    _webapp._claim_live_client(SESSION_KEY, PROJECT_ID, CHAT_ID)
    fake_ctx["run_codex_engine"] = _engine([], {"type": "result", "thread_id": "thread-other123"})
    _seed(fake_ctx, _chat(session_id=SID),
          _chat(OTHER_CHAT, provider="codex", codex_thread_id="thread-other123"))
    client = await aiohttp_client(app)
    await _turn(client, fake_ctx, "hello", chat_id=OTHER_CHAT)
    await _drain(fake_ctx, "queued", chat_id=OTHER_CHAT)
    assert _webapp._live_chat[SESSION_KEY] == (PROJECT_ID, CHAT_ID)


# ═════════════════════════ what gets stored ═════════════════════════


async def _run_once(client, ctx, lane, *events):
    ctx["run_engine"] = _engine([], *events)
    if lane == "direct":
        await _turn(client, ctx, "hello", chat_id=CHAT_ID)
    else:
        await _drain(ctx, "hello")


@pytest.mark.parametrize("lane", ["direct", "queue"])
async def test_a_measured_result_is_stored_and_an_unmeasured_one_renews_nothing(
        aiohttp_client, fake_ctx, app, lane):
    _seed(fake_ctx, _chat(session_id=SID))
    client = await aiohttp_client(app)
    await _run_once(client, fake_ctx, lane, _result(300_000, context_fixed=58_000))
    first = _stored(fake_ctx)
    assert (first["tokens"], first["window"], first["compact"], first["fixed"], first["model"]) == \
        (300_000, 1_000_000, 967_000, 58_000, "sonnet")
    # a stopped compaction: no request, the old size; and an estimate
    for unmeasured in (_result(612_000, fresh=0), _result(72_000, context_approx=True)):
        await _run_once(client, fake_ctx, lane, unmeasured)
        assert _stored(fake_ctx) == first


async def test_grok_is_stored_under_its_model_and_codex_not_at_all(
        aiohttp_client, fake_ctx, app, grok_on, codex_on, monkeypatch):
    monkeypatch.setattr(_webapp._grok_history, "session_exists", lambda *a, **k: True)
    monkeypatch.setattr(_webapp._grok_history, "resumable", lambda *a, **k: True)
    client = await aiohttp_client(app)
    for provider, key, field in (("grok", "provider_session_id", "grok_session_id"),
                                 ("codex", "thread_id", "codex_thread_id")):
        reading = context_meter.reading(provider, 13_000, 256_000)
        fake_ctx[f"run_{provider}_engine"] = _engine(
            [], {"type": "result", key: f"{provider}-id", "model": "the-model", "fresh_tokens": 10,
                 "cache_read_tokens": 0, **reading})
        _seed(fake_ctx, _chat(provider=provider, **{field: "old-id-123"}))
        await _turn(client, fake_ctx, "hello", chat_id=CHAT_ID)
    assert _stored(fake_ctx, "grok", "grok-id")["model"] == "the-model"
    assert _stored(fake_ctx, "codex", "codex-id") is None


# ═════════════════════════ the chat's switch ═════════════════════════


async def test_early_compact_is_a_chat_setting_returned_once_it_was_set(aiohttp_client, fake_ctx, app):
    _seed(fake_ctx, _chat(session_id=SID))
    client = await aiohttp_client(app)

    async def patch(value):
        resp = await client.patch(f"{URL}/chats/{CHAT_ID}", json={"early_compact": value},
                                  headers=_auth(fake_ctx))
        return resp.status, await resp.json()

    async def listed():
        resp = await client.get(f"{URL}/chats", headers=_auth(fake_ctx))
        return (await resp.json())["chats"][0]

    # no value until somebody sets one: the UI migrates its old browser flag only then
    assert "early_compact" not in await listed()
    for bad in ("true", 1, None):
        assert (await patch(bad))[0] == 400, bad
    fake_ctx["running"][SESSION_KEY] = True         # accepted while a turn runs
    status, body = await patch(True)
    assert status == 200 and body["chat"]["early_compact"] is True
    assert (await listed())["early_compact"] is True and _record(fake_ctx)["early_compact"] is True
    created = await client.post(f"{URL}/chats", json={"name": "n"}, headers=_auth(fake_ctx))
    assert "early_compact" not in await created.json()
    assert (await patch(False))[1]["chat"]["early_compact"] is False
    assert (await listed())["early_compact"] is False, "switched off is a value, not an absence"


# ═════════════════════════ early compaction ═════════════════════════


def _big_then_small(log, *, big=800_000):
    async def engine(**kwargs):
        log.append(kwargs)
        if kwargs["prompt"] == "/compact":
            context_meter.remember(kwargs["ctx"]["DATA"], "claude", SID, tokens=72_000,
                                   model="sonnet", after_compact=72_000)
            yield _result(72_000, fresh=0)
        else:
            yield _result(big)
    return engine


@pytest.mark.parametrize("lane", ["direct", "queue"])
async def test_early_compaction_is_off_by_default_and_the_chat_turns_it_on(
        aiohttp_client, fake_ctx, app, lane):
    log: list = []
    fake_ctx["run_engine"] = _big_then_small(log)
    _seed(fake_ctx, _chat(session_id=SID))
    client = await aiohttp_client(app)

    async def turn():
        if lane == "direct":
            await _turn(client, fake_ctx, "work", chat_id=CHAT_ID)
        else:
            await _drain(fake_ctx, "work")
        await asyncio.sleep(0.6)                      # past the soft re-drain
        await _settle(fake_ctx)

    await turn()
    assert [k["prompt"] for k in log] == ["work"]
    await client.patch(f"{URL}/chats/{CHAT_ID}", json={"early_compact": True}, headers=_auth(fake_ctx))
    log.clear()
    await turn()
    assert [k["prompt"] for k in log] == ["work", "/compact"], "once, not again after itself"
    assert not _webapp._compact_inflight


async def test_context_rotation_zero_switches_early_compaction_off(aiohttp_client, fake_ctx, app, monkeypatch):
    log: list = []
    monkeypatch.setenv("CONTEXT_ROTATION", "0")
    fake_ctx["run_engine"] = _big_then_small(log)
    _seed(fake_ctx, _chat(session_id=SID, early_compact=True))
    client = await aiohttp_client(app)
    await _turn(client, fake_ctx, "work", chat_id=CHAT_ID, auto_rotate=True)
    await _settle(fake_ctx)
    assert [k["prompt"] for k in log] == ["work"]


async def test_early_compaction_does_not_repeat_when_the_fixed_part_fills_a_small_window(fake_ctx):
    # 100K window: compacts at 67K, early at 61.75K, and 60K of it never goes away
    def reading(tokens):
        return context_meter.reading("claude", tokens, 100_000, fixed=50_000)

    project = {"id": PROJECT_ID}
    after = reading(64_500)["context_early_at"]
    context_meter.remember(fake_ctx["DATA"], "claude", SID, tokens=after, after_compact=after)

    async def check(tokens):
        await _webapp._maybe_auto_rotate(fake_ctx, project, SESSION_KEY, reading(tokens), session_id=SID,
                                         opt_in=True, chat_id=CHAT_ID, prompt="work")
        return [i["text"] for i in _webapp._chat_queue_get(SESSION_KEY)]

    fake_ctx["running"][SESSION_KEY] = True            # keep the queued item where it is
    assert reading(after + 100)["context_early_at"] == after
    # a quarter of the compaction point over the fixed part, but only 2.5K since the last compaction
    assert await check(after + 2_500) == [], "past the early point but hardly grown since the compaction"
    assert await check(after + 17_000) == ["/compact"]
    assert _webapp._chat_queue_get(SESSION_KEY)[0]["early"] is True


async def test_one_chats_pending_compaction_does_not_hold_back_another(fake_ctx):
    reading = context_meter.reading("claude", 800_000, 1_000_000)
    fake_ctx["running"][SESSION_KEY] = True
    for chat_id in (CHAT_ID, OTHER_CHAT, CHAT_ID):
        await _webapp._maybe_auto_rotate(fake_ctx, {"id": PROJECT_ID}, SESSION_KEY, reading, opt_in=True,
                                         chat_id=chat_id, prompt="work")
    assert sorted(i["chat_id"] for i in _webapp._chat_queue_get(SESSION_KEY)) == [CHAT_ID, OTHER_CHAT]


async def test_a_codex_chat_gets_the_setting_as_an_engine_argument(
        aiohttp_client, fake_ctx, app, codex_on):
    log: list = []
    big = {"type": "result", "thread_id": "thread-early1234", **context_meter.reading("codex", 250_000, 258_400)}
    fake_ctx["run_codex_engine"] = _engine(log, big)
    _seed(fake_ctx, _chat(provider="codex", codex_thread_id="thread-early1234"))
    client = await aiohttp_client(app)
    await _turn(client, fake_ctx, "work", chat_id=CHAT_ID)
    await _drain(fake_ctx, "queued work")
    assert not any("early_compact" in k for k in log), "off by default"
    log.clear()
    await client.patch(f"{URL}/chats/{CHAT_ID}", json={"early_compact": True}, headers=_auth(fake_ctx))
    await _turn(client, fake_ctx, "work", chat_id=CHAT_ID)
    await _drain(fake_ctx, "queued work")
    await asyncio.sleep(0.6)
    assert [k.get("early_compact") for k in log] == [True, True]
    assert [k["prompt"].endswith("work") for k in log] == [True, True], "the cockpit queues nothing itself"
    log.clear()
    await _turn(client, fake_ctx, "/compact", chat_id=CHAT_ID)
    await _drain(fake_ctx, "/compact")
    assert not any("early_compact" in k for k in log), "a manual compaction needs no setting"


async def test_a_grok_chat_is_compacted_early_through_the_queue(
        aiohttp_client, fake_ctx, app, grok_on, monkeypatch):
    monkeypatch.setattr(_webapp._grok_history, "session_exists", lambda *a, **k: True)
    monkeypatch.setattr(_webapp._grok_history, "resumable", lambda *a, **k: True)
    log: list = []

    async def engine(**kwargs):
        log.append(kwargs)
        size = 20_000 if kwargs["prompt"] == "/compact" else 200_000
        yield {"type": "result", "provider_session_id": "g-1", "model": "grok-4.7",
               **context_meter.reading("grok", size, 256_000)}

    fake_ctx["run_grok_engine"] = engine
    _seed(fake_ctx, _chat(provider="grok", grok_session_id="g-1", early_compact=True))
    client = await aiohttp_client(app)
    await _turn(client, fake_ctx, "work", chat_id=CHAT_ID)
    await asyncio.sleep(0.6)
    await _settle(fake_ctx)
    assert [k["prompt"] for k in log][-1] == "/compact" and len(log) == 2
    assert "early_compact" not in log[0]


# ═════════════════════════ a chat deleted while its compaction waits ═════════════════════════


@pytest.mark.parametrize("early", [True, False])
async def test_compaction_of_a_deleted_chat_never_reaches_another_chats_session(fake_ctx, bus, early):
    log: list = []
    fake_ctx["run_engine"] = _engine(log, _result())
    fake_ctx["sessions"][SESSION_KEY] = "active-chats-session"
    _seed(fake_ctx, _chat(session_id="active-chats-session"))      # OTHER_CHAT is gone
    _webapp._chat_queue_enqueue(SESSION_KEY, "/compact", OTHER_CHAT, PROJECT_ID, early=early)
    _webapp._chat_queue_enqueue(SESSION_KEY, "next", CHAT_ID, PROJECT_ID)
    await _webapp._chat_queue_drain_one(fake_ctx, SESSION_KEY)
    await _settle(fake_ctx)
    assert [k["prompt"] for k in log] == ["next"]
    errors = [e for e in bus if e.get("type") == "error"]
    if early:
        assert not errors and not [e for e in bus if e.get("outcome") == "fail"], "dropped quietly"
    else:
        assert [e["code"] for e in errors] == ["nothing_to_compact"]


async def test_an_early_compaction_is_dropped_once_the_chat_runs_on_codex(fake_ctx, bus, codex_on):
    log: list = []
    fake_ctx["run_engine"] = fake_ctx["run_codex_engine"] = _engine(log, _result())
    _seed(fake_ctx, _chat(provider="codex", codex_thread_id="thread-switch123"))
    await _drain(fake_ctx, "/compact", early=True)
    assert not log and not [e for e in bus if e.get("type") == "error"]


# ═════════════════════════ handoff or nothing ═════════════════════════


async def _rotate(client, ctx):
    resp = await client.post(f"{URL}/rotate", json={"handoff": True}, headers=_auth(ctx))
    return resp.status, await resp.json()


@pytest.fixture
def evicted(fake_ctx, monkeypatch):
    calls: list = []

    async def evict(session_key, ctx):
        calls.append(session_key)

    fake_ctx.update(evict_live_client=evict, live_clients={SESSION_KEY: object()}, pending_handoff={},
                    context_warned=set())
    monkeypatch.setitem(_webapp._monitors, SESSION_KEY, {"m": {"kind": "agent", "status": "done"}})
    return calls


def _untouched(ctx, evicted, field, value):
    assert _record(ctx)[field] == value
    assert "rotated_from" not in _record(ctx) and "runtime_handoff" not in _record(ctx)
    assert not evicted and "m" in _webapp._monitors[SESSION_KEY]
    assert not ctx["running"].get(SESSION_KEY)


async def test_a_claude_digest_that_cannot_be_built_changes_nothing(
        aiohttp_client, fake_ctx, app, evicted):
    fake_ctx["sessions"][SESSION_KEY] = SID
    _seed(fake_ctx, _chat(session_id=SID))                  # no transcript: the digest is empty
    client = await aiohttp_client(app)
    status, body = await _rotate(client, fake_ctx)
    assert status == 409 and "still active" in body["error"]
    assert fake_ctx["sessions"][SESSION_KEY] == SID and not fake_ctx["pending_handoff"]
    _untouched(fake_ctx, evicted, "session_id", SID)


async def test_a_claude_digest_of_facts_only_counts(
        aiohttp_client, fake_ctx, app, evicted, tmp_path, monkeypatch):
    monkeypatch.setattr(_webapp, "_haiku_summarize", AsyncMock(return_value=""))
    fake_ctx["sessions"][SESSION_KEY] = SID
    _seed(fake_ctx, _chat(session_id=SID))
    _transcript(tmp_path, {"type": "user", "uuid": "u", "timestamp": _iso(-5),
                           "message": {"role": "user", "content": "fix the meter"}})
    client = await aiohttp_client(app)
    status, body = await _rotate(client, fake_ctx)
    assert status == 200 and body["handoff"] is True
    assert "fix the meter" in fake_ctx["pending_handoff"][SESSION_KEY]


@pytest.mark.parametrize("provider,field", [("codex", "codex_thread_id"), ("grok", "grok_session_id")])
@pytest.mark.parametrize("how", ["empty", "raises"])
async def test_an_adapter_digest_that_cannot_be_built_changes_nothing(
        aiohttp_client, fake_ctx, app, evicted, codex_on, grok_on, monkeypatch, provider, field, how):
    async def source(*a, **k):
        if how == "raises":
            raise RuntimeError("unreadable")
        return []

    monkeypatch.setattr(_webapp, "_adapter_rotation_source", source)
    _seed(fake_ctx, _chat(provider=provider, **{field: "keep-me-123456"}))
    client = await aiohttp_client(app)
    status, body = await _rotate(client, fake_ctx)
    assert status == 409 and "still active" in body["error"]
    assert body["error"].startswith("Could not prepare" if how == "raises" else "No history")
    _untouched(fake_ctx, evicted, field, "keep-me-123456")


# ═════════════════════════ review findings ═════════════════════════


def _running_client(ctx):
    """A turn in flight on this session's persistent client, which steering would write into."""
    client_ = SimpleNamespace(query=AsyncMock(), interrupt=AsyncMock())
    ctx["running"][SESSION_KEY] = client_
    ctx["live_clients"] = {SESSION_KEY: SimpleNamespace(client=client_)}
    return client_


@pytest.mark.parametrize("prompt,events", [
    ("/compact", []),
    ("/compact keep the plan", []),
    ("work", [{"type": "compact_start", "trigger": "auto"}]),
], ids=["compact turn", "compact with focus", "automatic, still open"])
async def test_nothing_is_steered_into_a_compaction(aiohttp_client, fake_ctx, app, prompt, events):
    client_ = _running_client(fake_ctx)
    _seed(fake_ctx, _chat(session_id=SID))
    _webapp._live_turn_create(SESSION_KEY, "sonnet", prompt)["chat_id"] = CHAT_ID
    for event in events:
        _webapp._live_turn_append(SESSION_KEY, event)
    client = await aiohttp_client(app)
    sent = await _turn(client, fake_ctx, "and another thing", chat_id=CHAT_ID)
    assert [e["type"] for e in sent] == ["queued"]
    resp = await client.post(f"{URL}/chat/steer", json={"text": "a third", "chat_id": CHAT_ID},
                             headers=_auth(fake_ctx))
    assert (await resp.json())["steered"] is False
    client_.query.assert_not_awaited()
    assert [i["text"] for i in _webapp._chat_queue_get(SESSION_KEY)] == ["and another thing", "a third"]


@pytest.mark.parametrize("end", ["compact", "compact_failed"])
async def test_steering_works_again_once_the_compaction_ended(fake_ctx, end):
    client_ = _running_client(fake_ctx)
    _webapp._live_turn_create(SESSION_KEY, "sonnet", "work")
    _webapp._live_turn_append(SESSION_KEY, {"type": "compact_start", "trigger": "auto"})
    _webapp._live_turn_append(SESSION_KEY, {"type": end, "trigger": "auto"})
    assert await _webapp._try_steer_mid_turn(fake_ctx, SESSION_KEY, "go on", None) is True
    client_.query.assert_awaited_once_with("go on")


async def test_a_queued_compaction_without_a_chat_id_is_not_doubled(fake_ctx):
    reading = context_meter.reading("claude", 800_000, 1_000_000)
    fake_ctx["running"][SESSION_KEY] = True
    _webapp._chat_queue_enqueue(SESSION_KEY, "/compact", None, PROJECT_ID)
    await _webapp._maybe_auto_rotate(fake_ctx, {"id": PROJECT_ID}, SESSION_KEY, reading, opt_in=True,
                                     chat_id=CHAT_ID, prompt="work")
    assert [i["text"] for i in _webapp._chat_queue_get(SESSION_KEY)] == ["/compact"]


async def test_the_grok_history_scans_the_timeline_off_the_event_loop(
        aiohttp_client, fake_ctx, app, grok_rows, monkeypatch):
    on_loop: list = []

    def scan(session_key, ids):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return {i: {"trigger": "early"} for i in ids}

    monkeypatch.setattr(_webapp, "_recorded_compactions", scan)
    _seed(fake_ctx, _chat(provider="grok", grok_session_id=GROK_SID))
    client = await aiohttp_client(app)
    body = await _history(client, fake_ctx)
    assert _compact_row(body)["trigger"] == "early"
    assert on_loop == [False]


@pytest.mark.parametrize("stored", [True, False], ids=["stored reading", "estimate"])
async def test_the_session_list_shows_a_compacted_claude_session_as_history_does(
        aiohttp_client, fake_ctx, app, tmp_path, stored):
    _transcript(tmp_path, _assistant(612_000, _iso(-60)), _boundary(_iso(-30)), _summary(_iso(-30)))
    context_meter.remember(fake_ctx["DATA"], "claude", "another", tokens=90_000, window=1_000_000,
                           compact=967_000, fixed=58_000, model="sonnet")
    if stored:
        context_meter.remember(fake_ctx["DATA"], "claude", SID, tokens=73_500, window=1_000_000,
                               compact=967_000, fixed=58_000, model="sonnet")
    _seed(fake_ctx, _chat(session_id=SID))
    client = await aiohttp_client(app)
    history = await _history(client, fake_ctx)
    listed = (await (await client.get(f"{URL}/sessions", headers=_auth(fake_ctx))).json())["sessions"]
    assert history["context_tokens"] == (73_500 if stored else 72_000)
    assert [r["context_tokens"] for r in listed] == [history["context_tokens"]]


async def test_a_message_queued_for_a_deleted_chat_runs_on_nobodys_session(fake_ctx):
    log: list = []
    fake_ctx["run_engine"] = _engine(log, _result())
    fake_ctx["sessions"][SESSION_KEY] = SID
    _seed(fake_ctx, _chat(session_id=SID))
    await _drain(fake_ctx, "for the chat that is gone", chat_id=OTHER_CHAT)
    assert log == []
    ring = list(_webapp._live_turns[SESSION_KEY]["events"])
    (error,) = [e for e in ring if e.get("type") == "error"]
    assert "no longer exists" in error["error"]
    assert [e["outcome"] for e in ring if e.get("kind") == "run_end"] == ["fail"]


# ── replayed events name their chat ──


async def _replayed(client, ctx, count):
    resp = await client.get(f"{URL}/activity-stream?since=0", headers=_auth(ctx))
    events: list = []
    while len(events) < count:
        line = (await asyncio.wait_for(resp.content.readline(), 5)).decode()
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    resp.close()
    return events


async def test_a_replayed_event_carries_the_chat_of_its_turn(aiohttp_client, fake_ctx, app):
    app.router.add_get("/api/projects/{id}/activity-stream", _webapp.api_project_activity_stream)
    client = await aiohttp_client(app)
    _webapp._live_turn_create(SESSION_KEY, "sonnet", "work")["chat_id"] = CHAT_ID
    for event in ({"type": "text", "text": "mine"}, {"type": "compact_start", "trigger": "auto"},
                  {"kind": "run_end", "source": "bg"},           # an ownerless run beside the turn
                  {"type": "context", "chat_id": OTHER_CHAT}):
        _webapp._live_turn_append(SESSION_KEY, event)
    replayed = await _replayed(client, fake_ctx, 4)
    assert [e.get("chat_id") for e in replayed] == [CHAT_ID, CHAT_ID, None, OTHER_CHAT]
    assert not any("chat_id" in e for e in list(_webapp._live_turns[SESSION_KEY]["events"])[:2])


@pytest.mark.parametrize("lane", ["direct", "queue"])
async def test_a_turn_sent_without_a_chat_id_is_buffered_under_the_chat_it_runs_on(
        aiohttp_client, fake_ctx, app, lane):
    fake_ctx["run_engine"] = _engine([], _result())
    _seed(fake_ctx, _chat(session_id=SID))
    client = await aiohttp_client(app)
    if lane == "direct":
        await _turn(client, fake_ctx, "work")
    else:
        _webapp._chat_queue_enqueue(SESSION_KEY, "work", None, PROJECT_ID)
        await _webapp._chat_queue_drain_one(fake_ctx, SESSION_KEY)
        await _settle(fake_ctx)
    assert _webapp._live_turns[SESSION_KEY].get("chat_id") == CHAT_ID


# ── reset acts on the chat it was asked for ──


def _two_chats(ctx, **other):
    """CHAT_ID is the server's active chat; OTHER_CHAT is the one another window looks at."""
    ctx["pending_handoff"] = {}
    ctx["save_handoff"] = lambda: None
    ctx["evict_live_client"] = AsyncMock()
    ctx["sessions"][SESSION_KEY] = "sid-a"
    ctx["live_clients"] = {SESSION_KEY: SimpleNamespace(client=SimpleNamespace())}
    _seed(ctx, _chat(session_id="sid-a"), _chat(OTHER_CHAT, **{"session_id": "sid-b", **other}))
    _webapp._claim_live_client(SESSION_KEY, PROJECT_ID, CHAT_ID)


async def _rotate_chat(client, ctx, status=200, **body):
    resp = await client.post(f"{URL}/rotate", json=body, headers=_auth(ctx))
    assert resp.status == status, await resp.text()
    return await resp.json()


def _digest(monkeypatch, text="DIGEST"):
    asked: list = []

    async def build(ctx, session_key, cwd, session_id):
        asked.append(session_id)
        return text

    async def title(summary):
        return ""

    monkeypatch.setattr(_webapp, "_build_handoff", build)
    monkeypatch.setattr(_webapp, "_build_session_title", title)
    return asked


async def test_rotating_another_chat_leaves_the_active_one_alone(aiohttp_client, fake_ctx, app, bus):
    _two_chats(fake_ctx)
    client = await aiohttp_client(app)
    assert (await _rotate_chat(client, fake_ctx, chat_id=OTHER_CHAT))["reset"] is True
    assert _record(fake_ctx, OTHER_CHAT)["session_id"] is None
    assert _record(fake_ctx, OTHER_CHAT)["rotated_from"]["session_id"] == "sid-b"
    assert _record(fake_ctx)["session_id"] == "sid-a"
    assert fake_ctx["sessions"][SESSION_KEY] == "sid-a"
    fake_ctx["evict_live_client"].assert_not_awaited()
    (event,) = [e for e in bus if e.get("kind") == "session_rotated"]
    assert event["chat_id"] == OTHER_CHAT


async def test_rotating_the_chat_the_live_client_is_on_evicts_it(aiohttp_client, fake_ctx, app):
    _two_chats(fake_ctx)
    _webapp._claim_live_client(SESSION_KEY, PROJECT_ID, OTHER_CHAT)
    fake_ctx["sessions"][SESSION_KEY] = "sid-b"      # the flat map followed its last turn
    client = await aiohttp_client(app)
    await _rotate_chat(client, fake_ctx, chat_id=OTHER_CHAT)
    fake_ctx["evict_live_client"].assert_awaited_once()
    assert fake_ctx["sessions"][SESSION_KEY] == "sid-a", "back to the active chat's, not the ended one"


async def test_without_a_chat_id_the_active_chat_is_rotated_as_before(aiohttp_client, fake_ctx, app, bus):
    _two_chats(fake_ctx)
    client = await aiohttp_client(app)
    await _rotate_chat(client, fake_ctx)
    assert _record(fake_ctx)["session_id"] is None and SESSION_KEY not in fake_ctx["sessions"]
    assert _record(fake_ctx, OTHER_CHAT)["session_id"] == "sid-b"
    fake_ctx["evict_live_client"].assert_awaited_once()
    (event,) = [e for e in bus if e.get("kind") == "session_rotated"]
    assert event["chat_id"] == CHAT_ID


async def test_rotating_a_chat_that_does_not_exist_changes_nothing(aiohttp_client, fake_ctx, app):
    _two_chats(fake_ctx)
    client = await aiohttp_client(app)
    await _rotate_chat(client, fake_ctx, 404, chat_id="cccccc")
    await _rotate_chat(client, fake_ctx, 400, chat_id="../x")
    assert _record(fake_ctx)["session_id"] == "sid-a" and fake_ctx["sessions"][SESSION_KEY] == "sid-a"


async def test_another_chats_background_work_does_not_block_a_reset(aiohttp_client, fake_ctx, app, monkeypatch):
    _two_chats(fake_ctx)
    monitors = {SESSION_KEY: {"m1": {"kind": "agent", "status": "running"}}}
    monkeypatch.setattr(_webapp, "_monitors", monitors)
    client = await aiohttp_client(app)
    await _rotate_chat(client, fake_ctx, chat_id=OTHER_CHAT)     # the agents run on CHAT_ID's client
    assert monitors[SESSION_KEY], "and they stay listed"
    await _rotate_chat(client, fake_ctx, 409, chat_id=CHAT_ID)


async def test_a_handoff_for_another_chat_stays_on_that_chat(aiohttp_client, fake_ctx, app, monkeypatch):
    _two_chats(fake_ctx)
    asked = _digest(monkeypatch)
    log: list = []
    fake_ctx["run_engine"] = _engine(log, _result(sid="sid-new"))
    client = await aiohttp_client(app)
    assert (await _rotate_chat(client, fake_ctx, chat_id=OTHER_CHAT, handoff=True))["handoff"] is True
    assert asked == ["sid-b"] and fake_ctx["pending_handoff"] == {}
    fake_ctx["sessions"].pop(SESSION_KEY)
    _webapp._save_chats(fake_ctx, {PROJECT_ID: {"active": CHAT_ID, "chats": [
        _chat(), _record(fake_ctx, OTHER_CHAT)]}})
    await _turn(client, fake_ctx, "unrelated", chat_id=CHAT_ID)
    await _turn(client, fake_ctx, "go on", chat_id=OTHER_CHAT)
    assert "DIGEST" not in log[0]["prompt"]
    assert "<prior-session-summary>" in log[1]["prompt"] and "DIGEST" in log[1]["prompt"]
    assert "runtime_handoff" not in _record(fake_ctx, OTHER_CHAT)


@pytest.mark.parametrize("lane", ["direct", "queue"])
async def test_the_pending_handoff_waits_for_the_chat_it_was_made_for(
        aiohttp_client, fake_ctx, app, monkeypatch, lane):
    _two_chats(fake_ctx, session_id=None)              # the other chat is fresh too
    _digest(monkeypatch)
    log: list = []
    fake_ctx["run_engine"] = _engine(log, {"type": "result", "session_id": None})
    client = await aiohttp_client(app)
    await _rotate_chat(client, fake_ctx, chat_id=CHAT_ID, handoff=True)

    async def turn(prompt, chat_id):
        if lane == "direct":
            await _turn(client, fake_ctx, prompt, chat_id=chat_id)
        else:
            await _drain(fake_ctx, prompt, chat_id=chat_id)

    await turn("from the other window", OTHER_CHAT)
    assert "DIGEST" not in log[0]["prompt"] and fake_ctx["pending_handoff"]
    await turn("go on", CHAT_ID)
    assert "DIGEST" in log[1]["prompt"] and not fake_ctx["pending_handoff"]


async def test_a_second_handoff_does_not_overwrite_the_first_chats(aiohttp_client, fake_ctx, app, monkeypatch):
    _two_chats(fake_ctx)
    _digest(monkeypatch)
    client = await aiohttp_client(app)
    await _rotate_chat(client, fake_ctx, chat_id=CHAT_ID, handoff=True)
    _webapp._save_chats(fake_ctx, {PROJECT_ID: {"active": OTHER_CHAT, "chats": [
        _record(fake_ctx), _record(fake_ctx, OTHER_CHAT)]}})
    await _rotate_chat(client, fake_ctx, chat_id=OTHER_CHAT, handoff=True)
    assert "DIGEST" in _record(fake_ctx)["runtime_handoff"]["text"]
    assert fake_ctx["pending_handoff"][SESSION_KEY] == "DIGEST"


@pytest.mark.parametrize("how", ["reset it blank", "delete it"])
async def test_a_waiting_summary_ends_with_its_chat(aiohttp_client, fake_ctx, app, monkeypatch, how):
    app.router.add_delete("/api/projects/{id}/chats/{chat_id}", _webapp.api_project_chats_delete)
    _two_chats(fake_ctx)
    _digest(monkeypatch)
    client = await aiohttp_client(app)
    await _rotate_chat(client, fake_ctx, chat_id=CHAT_ID, handoff=True)
    assert fake_ctx["pending_handoff"]
    if how == "delete it":
        assert (await client.delete(f"{URL}/chats/{CHAT_ID}", headers=_auth(fake_ctx))).status == 200
    else:
        _record_data = _webapp._load_chats(fake_ctx)
        _record_data[PROJECT_ID]["chats"][0]["session_id"] = "sid-again"   # a chat with a session
        _webapp._save_chats(fake_ctx, _record_data)
        await _rotate_chat(client, fake_ctx, chat_id=CHAT_ID)
    assert fake_ctx["pending_handoff"] == {}


async def test_a_stale_mark_never_blocks_the_chat_the_summary_is_for(aiohttp_client, fake_ctx, app, monkeypatch):
    _two_chats(fake_ctx)
    _digest(monkeypatch)
    data = _webapp._load_chats(fake_ctx)
    data[PROJECT_ID]["chats"][1]["handoff_pending"] = True     # its summary was forgotten since
    _webapp._save_chats(fake_ctx, data)
    client = await aiohttp_client(app)
    await _rotate_chat(client, fake_ctx, chat_id=CHAT_ID, handoff=True)
    marked = [c["id"] for c in _webapp._load_chats(fake_ctx)[PROJECT_ID]["chats"] if c.get("handoff_pending")]
    assert marked == [CHAT_ID]


async def test_history_can_be_asked_for_by_chat(aiohttp_client, fake_ctx, app, tmp_path):
    _transcript(tmp_path, _assistant(50_000, _iso(-30)))
    _seed(fake_ctx, _chat(session_id=SID), _chat(OTHER_CHAT))       # the other one was just reset
    fake_ctx["sessions"][SESSION_KEY] = SID
    client = await aiohttp_client(app)
    assert (await _history(client, fake_ctx))["session_id"] == SID
    fresh = await _history(client, fake_ctx, f"?chat_id={OTHER_CHAT}")
    assert (fresh["session_id"], fresh["messages"], fresh["context_tokens"]) == (None, [], 0)
    # an id nothing knows reads the active chat, as before
    assert (await _history(client, fake_ctx, "?chat_id=cccccc"))["session_id"] == SID
