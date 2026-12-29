"""
Going on after a usage limit resets (spec-051), in the chat the limit cut off.

The question "continue when it resets?" used to come only after a message the operator had sent
themselves. A chat that works on its own (a queued message, the wake about a finished agent, a turn
Claude starts itself) stopped at the limit without a word: on 2026-12-27 for the 50 minutes after the
reset until the operator noticed. And the continuation ran in the project's ACTIVE chat, on the project's
model and subscription, whichever chat had been cut off.

The real engine and handlers run; only the SDK client is scripted (test_live_client_owner).
"""
import asyncio
import contextlib
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from claude_agent_sdk import RateLimitInfo

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import engine as _engine
import webapp as _webapp
from test_live_client_owner import (  # noqa: E402,F401 - fixtures used by name
    CHAT_A, CHAT_B, PROJECT_ID, SESSION_KEY, _app, _auth, _busy_a, _record, _seed, _send, _settle, _until,
    engines, fake_ctx, isolate, no_wake, world,
)

HOUR = 3600


def _spent(resets_in: float = HOUR, kind: str = "five_hour") -> RateLimitInfo:
    return RateLimitInfo(status="rejected", resets_at=int(time.time() + resets_in), rate_limit_type=kind)


@pytest.fixture
def limits(world, monkeypatch, tmp_path):
    """The project asks; what goes over the bus is kept; no usage reading reaches the network."""
    monkeypatch.setattr(_webapp, "_DEFERRED_FILE", tmp_path / "deferred.json")
    monkeypatch.setattr(_webapp, "_AUTO_RESUME_ON_RATE_LIMIT", 0)
    monkeypatch.setattr(_webapp, "_usage_cache", {"data": None, "ts": 0.0, "account": None})
    monkeypatch.setattr(_webapp, "_usage_cache_others", {})
    usage = {"active": {}, "others": {}}
    monkeypatch.setattr(_webapp, "_get_cached_usage_data", AsyncMock(side_effect=lambda ctx: usage["active"]))
    monkeypatch.setattr(_webapp, "_other_account_limits",
                        AsyncMock(side_effect=lambda account: {"limits": usage["others"].get(account)}))
    bus: list = []
    real = _webapp._bus_publish
    monkeypatch.setattr(_webapp, "_bus_publish",
                        lambda key, ev, persist=True: (bus.append(ev), real(key, ev, persist=persist))[1])

    def asked():
        return [e for e in bus if e.get("kind") == "rate_limit_prompt"]

    def answered():
        return [e for e in bus if e.get("kind") == "rate_limit_answered"]

    return SimpleNamespace(ctx=world.ctx, cli=world.cli, usage=usage, bus=bus, asked=asked, answered=answered,
                           records=_webapp._load_deferred, topic=world.ctx["topics"][SESSION_KEY])


async def _poll(ctx):
    """One look of the loop at what is due."""
    naps: list = []

    async def sleep(seconds, *a):
        naps.append(seconds)
        if len(naps) > 1:
            raise asyncio.CancelledError

    real, asyncio.sleep = asyncio.sleep, sleep
    try:
        with contextlib.suppress(asyncio.CancelledError):
            await _webapp._deferred_loop(ctx)
    finally:
        asyncio.sleep = real


def _due(limits, **change):
    """The operator has said yes, and the reset has come."""
    records = limits.records()
    records[-1].update({"status": "pending", "limit_resets_at": time.time() - 200, **change})
    _webapp._save_deferred(records)


# ── who is asked ──────────────────────────────────────────────────────────────────────────────

async def test_a_queued_message_the_limit_cuts_off_is_asked_about(aiohttp_client, limits, no_wake):
    _seed(limits.ctx, CHAT_A, CHAT_B, active=CHAT_B)
    limits.cli.refusals = [_spent()]
    _webapp._chat_queue_enqueue(SESSION_KEY, "apple", CHAT_A, PROJECT_ID)
    await _webapp._chat_queue_drain_one(limits.ctx, SESSION_KEY)
    await _settle(limits.ctx)
    (rec,), (question,) = limits.records(), limits.asked()
    assert rec["status"] == "awaiting_confirmation" and question["deferred_id"] == rec["id"]
    assert rec["chat_id"] == question["chat_id"] == CHAT_A, "the chat that was cut off, not the one on screen"
    assert rec["resume_session_id"] == _record(limits.ctx, CHAT_A)["session_id"]
    assert question["resets_at_display"], "the refusal names the time; no usage reading was there"


async def test_so_is_the_wake_about_a_finished_agent(aiohttp_client, limits):
    """2026-12-27: the wake ran into the limit and the orchestrator stood still until somebody looked."""
    client, _ = await _busy_a(aiohttp_client, limits)
    limits.cli.refusals = [_spent()]
    _webapp._monitor_update(SESSION_KEY, {"id": "a1", "status": "done"}, only_existing=True)
    await _until(limits.records)
    assert limits.records()[0]["chat_id"] == CHAT_A


async def test_so_is_a_turn_claude_started_itself(aiohttp_client, limits, no_wake):
    _, first = await _busy_a(aiohttp_client, limits)
    await first.arrives(first.ended("a1"), *first.wakes(), *first.refused(_spent()))
    await _until(limits.records)
    (rec,) = limits.records()
    assert rec["chat_id"] == CHAT_A and rec["resume_session_id"] == first.session
    assert rec["limit_type"] == "five_hour" and rec["limit_resets_at"] > time.time()


async def test_a_message_in_a_chat_that_is_not_the_active_one(aiohttp_client, limits, no_wake):
    """It resumed the active chat's session."""
    _seed(limits.ctx, CHAT_A, CHAT_B)
    client = await aiohttp_client(_app(limits.ctx))
    await _send(client, limits.ctx, "apple", CHAT_A)
    limits.cli.refusals = [_spent()]
    data = _webapp._load_chats(limits.ctx)
    await _send(client, limits.ctx, "banana", CHAT_B)
    data = _webapp._load_chats(limits.ctx)
    data[PROJECT_ID]["active"] = CHAT_A
    _webapp._save_chats(limits.ctx, data)
    (rec,) = limits.records()
    assert rec["chat_id"] == CHAT_B
    assert rec["resume_session_id"] == _record(limits.ctx, CHAT_B)["session_id"] != _record(limits.ctx, CHAT_A)["session_id"]


async def test_one_question_per_chat(aiohttp_client, limits, no_wake):
    _, first = await _busy_a(aiohttp_client, limits)
    await first.arrives(first.ended("a1"), *first.wakes(), *first.refused(_spent()))
    await _until(limits.records)
    await first.arrives(*first.wakes(), *first.refused())
    await _until(lambda: sum(e.get("kind") == "run_end" for e in limits.bus) >= 3)
    await asyncio.sleep(0.05)
    assert len(limits.records()) == len(limits.asked()) == 1


async def test_the_end_of_the_run_says_why(aiohttp_client, limits, no_wake):
    """The push said "Run finished"."""
    _, first = await _busy_a(aiohttp_client, limits)
    await first.arrives(first.ended("a1"), *first.wakes(), *first.refused(_spent()))
    await _until(limits.records)
    ends = [e for e in limits.bus if e.get("kind") == "run_end"]
    assert "limit_resets" not in ends[0] and ends[-1]["limit_resets"]


@pytest.mark.parametrize("mode, records", [("never", 0), ("always", 1)])
async def test_the_projects_policy_holds_here_too(aiohttp_client, limits, no_wake, mode, records):
    limits.topic["auto_resume_mode"] = mode
    _, first = await _busy_a(aiohttp_client, limits)
    await first.arrives(first.ended("a1"), *first.wakes(), *first.refused(_spent()))
    await _until(lambda: any("limit_resets" in e for e in limits.bus))
    await asyncio.sleep(0.05)
    assert [r["status"] for r in limits.records()] == ["pending"] * records
    assert limits.asked() == []


def test_a_result_speaks_of_the_limit_only_when_the_limit_ended_it():
    client = SimpleNamespace(_cardloop_limit=_spent())
    assert _engine._limit_facts(client, SimpleNamespace(api_error_status=None), "work") == {}
    refused = SimpleNamespace(api_error_status=429)
    assert _engine._limit_facts(client, refused, "work")["limit_account"] == "work"
    client._cardloop_limit = RateLimitInfo(status="allowed_warning", resets_at=1, rate_limit_type="seven_day")
    assert _engine._limit_facts(client, refused, "") == {"limit_account": "main"}, "that window did not refuse it"


# ── when the chat goes on without it ──────────────────────────────────────────────────────────

async def _cut_off(aiohttp_client, limits):
    """Chat A, stopped at the limit, with its question open."""
    client, first = await _busy_a(aiohttp_client, limits)
    await first.arrives(first.ended("a1"), *first.wakes(), *first.refused(_spent()))
    await _until(limits.records)
    return client, first


async def test_a_message_that_is_answered_withdraws_the_question(aiohttp_client, limits, no_wake):
    client, _ = await _cut_off(aiohttp_client, limits)
    await _send(client, limits.ctx, "go on", CHAT_A)
    assert limits.records()[0]["status"] == "cancelled"
    assert [e["deferred_id"] for e in limits.answered()] == [limits.records()[0]["id"]]


async def test_nothing_else_does(aiohttp_client, limits, no_wake):
    client, first = await _cut_off(aiohttp_client, limits)
    limits.cli.refusals = [None]
    await _send(client, limits.ctx, "still spent", CHAT_A)
    await first.arrives(*first.wakes(), *first.answers("an event of a monitor"))
    _webapp._chat_queue_enqueue(SESSION_KEY, "[auto-continue] an agent is done", CHAT_A, PROJECT_ID)
    await _webapp._chat_queue_drain_one(limits.ctx, SESSION_KEY)
    await _settle(limits.ctx)
    await _send(client, limits.ctx, "another chat", CHAT_B)
    assert [r["status"] for r in limits.records()] == ["awaiting_confirmation"]


async def test_a_message_that_was_being_answered_as_the_limit_reset(aiohttp_client, limits, no_wake):
    """The continuation was queued behind it, and took the agent back to what it had been told to drop."""
    client, first = await _cut_off(aiohttp_client, limits)
    _due(limits)
    limits.cli.writes_for = 0.4
    sending = asyncio.ensure_future(_send(client, limits.ctx, "do something else", CHAT_A))
    await _until(lambda: limits.ctx["running"].get(SESSION_KEY) and len(first.queries) == 2)
    await _poll(limits.ctx)
    assert len(_webapp._chat_queue_get(SESSION_KEY)) == 1
    _webapp._chat_queue_enqueue(SESSION_KEY, "and then this", CHAT_A, PROJECT_ID)
    await sending
    await _settle(limits.ctx)
    assert first.queries == ["apple", "do something else", "and then this"]


@pytest.mark.parametrize("path", ["sent", "queued"])
async def test_a_local_model_cannot_hit_this_limit(aiohttp_client, limits, no_wake, monkeypatch, path):
    """The chat keeps its session when it moves to a local model, so the prompt for Claude ran there."""
    client, _ = await _cut_off(aiohttp_client, limits)
    data = _webapp._load_chats(limits.ctx)
    next(c for c in data[PROJECT_ID]["chats"] if c["id"] == CHAT_A)["backend"] = "ollama"
    _webapp._save_chats(limits.ctx, data)
    monkeypatch.setattr(_webapp, "_resolve_run_backend", AsyncMock(return_value=("ollama", "")))
    monkeypatch.setattr(_webapp, "_coerce_model_for_backend", AsyncMock(return_value=("qwen", "")))
    status = [429, None]

    async def engine(**kwargs):
        yield {"type": "result", "session_id": kwargs["resume_session_id"], "api_error_status": status.pop(0)}

    async def say(text):
        if path == "sent":
            return await _send(client, limits.ctx, text, CHAT_A)
        _webapp._chat_queue_enqueue(SESSION_KEY, text, CHAT_A, PROJECT_ID)
        await _webapp._chat_queue_drain_one(limits.ctx, SESSION_KEY)
        await _settle(limits.ctx)

    limits.ctx["run_engine"] = engine
    limits.records()
    _webapp._save_deferred([])
    await say("the box is busy")
    assert limits.records() == [], "its 429 is not the subscription's limit"

    _webapp._save_deferred([{"id": "def-1", "project": "p", "session_key": SESSION_KEY, "chat_id": CHAT_A,
                             "project_id": PROJECT_ID, "auto_resume": True, "status": "pending", "prompt": "x",
                             "fire_on_reset": True, "limit_resets_at": time.time() - 200}])
    before = limits.records()
    await _poll(limits.ctx)
    assert "local model" in limits.records()[0]["error"]
    _webapp._save_deferred(before)
    await say("go on here")
    assert limits.records()[0]["error"] == "the chat went on", "an answer is an answer, whoever gave it"


# ── after the reset ───────────────────────────────────────────────────────────────────────────

async def test_the_chat_goes_on_in_its_own_conversation(aiohttp_client, limits, no_wake):
    client, first = await _cut_off(aiohttp_client, limits)
    data = _webapp._load_chats(limits.ctx)
    data[PROJECT_ID]["active"] = CHAT_B
    _webapp._save_chats(limits.ctx, data)
    _due(limits)
    await _poll(limits.ctx)
    await _settle(limits.ctx)
    assert limits.records()[0]["status"] == "fired"
    assert first.queries[-1] == _webapp._RESUME_PROMPT and len(limits.cli.built) == 1


async def test_not_before_the_time_the_refusal_named(aiohttp_client, limits, no_wake):
    """The usage reading may already show the next window, five hours on."""
    _, first = await _cut_off(aiohttp_client, limits)
    _due(limits, limit_resets_at=time.time() + 60)
    limits.usage["active"] = {"five_hour": {"utilization": 0.99, "resets_at": time.time() + 60}}
    await _poll(limits.ctx)
    assert limits.records()[0]["status"] == "pending"
    _due(limits)
    limits.usage["active"] = {"five_hour": {"utilization": 0.4, "resets_at": time.time() + 5 * HOUR}}
    await _poll(limits.ctx)
    assert limits.records()[0]["status"] == "fired"
    await _settle(limits.ctx)


@pytest.mark.parametrize("window, reading, fires", [
    ("five_hour", {"five_hour": {"utilization": 0.0}}, True),
    ("five_hour", {"five_hour": {"utilization": 0.0, "ts": 1.0}}, False),       # read before the refusal
    ("seven_day_opus", {"five_hour": {"utilization": 0.0}, "seven_day_opus": {"utilization": 1.0}}, False),
    ("seven_day_overage_included", {"five_hour": {"utilization": 0.0}}, False),    # a window the reading has no name for
])
async def test_an_early_reset_is_noticed_on_the_window_that_refused(
        aiohttp_client, limits, no_wake, window, reading, fires):
    await _cut_off(aiohttp_client, limits)
    _due(limits, limit_resets_at=time.time() + HOUR, limit_type=window)
    limits.usage["active"] = reading
    await _poll(limits.ctx)
    assert limits.records()[0]["status"] == ("fired" if fires else "pending")
    await _settle(limits.ctx)


async def test_the_subscription_that_was_refused_is_the_one_looked_at(aiohttp_client, limits, no_wake):
    await _cut_off(aiohttp_client, limits)
    _due(limits, limit_resets_at=time.time() + HOUR, limit_account="other")
    limits.usage["active"] = {"five_hour": {"utilization": 0.0}}
    limits.usage["others"]["other"] = {"five_hour": {"utilization": 1.0}}
    await _poll(limits.ctx)
    assert limits.records()[0]["status"] == "pending"


@pytest.mark.parametrize("change, why", [
    (lambda chat: chat.update(session_id="fresh"), "new session"),
    (lambda chat: chat.update(provider="codex"), "another engine"),
    (lambda chat: chat.update(id="gone"), "no longer exists"),
])
async def test_a_chat_that_has_moved_on_is_left_alone(aiohttp_client, limits, no_wake, change, why):
    _, first = await _cut_off(aiohttp_client, limits)
    data = _webapp._load_chats(limits.ctx)
    change(next(c for c in data[PROJECT_ID]["chats"] if c["id"] == CHAT_A))
    _webapp._save_chats(limits.ctx, data)
    _due(limits)
    await _poll(limits.ctx)
    (rec,) = limits.records()
    assert rec["status"] == "cancelled" and why in rec["error"]
    assert not _webapp._chat_queue_get(SESSION_KEY) and _webapp._RESUME_PROMPT not in first.queries


async def test_what_was_answered_while_the_loop_asked_for_the_usage_stands(aiohttp_client, limits, no_wake):
    """The loop read the file, waited for the usage endpoint and wrote the whole file back."""
    _, first = await _cut_off(aiohttp_client, limits)
    _due(limits)

    async def usage(ctx):
        records = limits.records()
        records[0]["status"] = "cancelled"
        _webapp._save_deferred([*records, {"id": "def-new", "status": "awaiting_confirmation"}])
        return {}

    _webapp._get_cached_usage_data.side_effect = usage
    await _poll(limits.ctx)
    assert [(r["id"] == "def-new", r["status"]) for r in limits.records()] == [
        (False, "cancelled"), (True, "awaiting_confirmation")]
    assert not _webapp._chat_queue_get(SESSION_KEY) and _webapp._RESUME_PROMPT not in first.queries


async def test_a_long_deferred_run_does_not_undo_what_happened_meanwhile(limits, monkeypatch):
    record = {"id": "def-long", "project": "p", "session_key": SESSION_KEY, "prompt": "x", "status": "fired"}
    _webapp._save_deferred([record])

    async def engine(**kwargs):
        _webapp._save_deferred([*limits.records(), {"id": "def-new", "status": "awaiting_confirmation"}])
        yield {"type": "result", "session_id": "s"}

    limits.ctx["run_engine"] = engine
    await _webapp._execute_deferred(limits.ctx, record)
    assert [r["id"] for r in limits.records()] == ["def-long", "def-new"]


def test_the_time_is_the_servers_unless_the_operator_says_otherwise(monkeypatch):
    """It was UTC: a reset at 21:10 in California was announced as 05:10."""
    at = time.time() + 60
    monkeypatch.delenv("OPERATOR_TZ", raising=False)
    assert _webapp._get_resets_at_display({}, {"limit_resets_at": at})[-5:] == time.strftime("%H:%M", time.localtime(at))
    monkeypatch.setenv("OPERATOR_TZ", "Asia/Kathmandu")
    assert _webapp._get_resets_at_display({}, {"limit_resets_at": at})[-5:] == time.strftime(
        "%H:%M", time.gmtime(at + 5.75 * HOUR))


async def test_a_chain_of_refusals_ends(aiohttp_client, limits, no_wake, monkeypatch):
    monkeypatch.setattr(_webapp, "_AUTO_RESUME_MAX", 2)
    limits.topic["auto_resume_mode"] = "always"
    await _cut_off(aiohttp_client, limits)
    for _ in range(3):
        limits.cli.refusals = [None]
        _due(limits)
        await _poll(limits.ctx)
        await _settle(limits.ctx)
        if limits.records()[-1]["status"] == "fired":
            break
    assert [r["auto_resume_count"] for r in limits.records()] == [1, 2]
    assert any("Auto-resume limit reached" in str(e.get("text")) for e in limits.bus)


async def test_the_answer_takes_the_question_off_every_window(aiohttp_client, limits, no_wake):
    await _cut_off(aiohttp_client, limits)
    app = _app(limits.ctx)
    app.router.add_post("/api/deferred/{id}/confirm", _webapp.api_deferred_confirm)
    client = await aiohttp_client(app)
    did = limits.records()[0]["id"]
    resp = await client.post(f"/api/deferred/{did}/confirm", json={"decision": "yes"}, headers=_auth(limits.ctx))
    assert resp.status == 200 and limits.records()[0]["status"] == "pending"
    assert [(e["deferred_id"], e["chat_id"]) for e in limits.answered()] == [(did, CHAT_A)]


@pytest.mark.parametrize("said, body", [
    ({"limit_resets": "21:10"}, "Stopped at the usage limit, resets ~21:10"),
    ({"limit_resets": ""}, "Stopped at the usage limit"),
    ({}, "Background run finished"),
])
async def test_the_phone_is_told_the_same(limits, monkeypatch, said, body):
    sent: list = []
    for name, value in (("_PUSH_AVAILABLE", True), ("_PUSH_CTX", limits.ctx), ("_PUSH_PRIV_KEY", "k"),
                        ("_PUSH_PUB_KEY", "k"), ("_push_ensure_vapid_keys", lambda: None),
                        ("_push_broadcast", AsyncMock(side_effect=sent.append))):
        monkeypatch.setattr(_webapp, name, value)
    await _webapp._push_notify_run_end(SESSION_KEY, {"kind": "run_end", "source": "bg", "outcome": "ok", **said})
    assert f'"body": "{body}"' in sent[0]


async def test_no_is_the_last_word(aiohttp_client, limits, no_wake):
    """Pressed on a phone that did not know of the "yes" given elsewhere, it answered nothing."""
    await _cut_off(aiohttp_client, limits)
    app = _app(limits.ctx)
    app.router.add_post("/api/deferred/{id}/confirm", _webapp.api_deferred_confirm)
    client = await aiohttp_client(app)
    url = f"/api/deferred/{limits.records()[0]['id']}/confirm"
    for decision, status in (("yes", "pending"), ("yes", "pending"), ("no", "cancelled"), ("yes", "cancelled")):
        resp = await client.post(url, json={"decision": decision}, headers=_auth(limits.ctx))
        assert (await resp.json())["status"] == limits.records()[0]["status"] == status


def test_the_remembered_answer_is_shown_and_kept(limits):
    """Settings showed the default whatever was stored, and wrote it back on the next save."""
    assert _webapp._set_project_resume_mode(limits.ctx, SESSION_KEY, "always") == 1
    project = _webapp._find_project_by_id(limits.ctx, PROJECT_ID)
    assert _webapp._project_settings_view(project)["auto_resume_mode"] == "always"
    assert _webapp._resume_mode_for(project) == "always"
