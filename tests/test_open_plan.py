"""
A plan that nobody has approved stays open in its chat (GitHub #40).

The cockpit starts turns of its own: it reports a finished agent, goes on after a usage limit has reset,
passes a "Stop agents" on. A message can miss the running turn and become a turn of its own. None of these
says whether it is meant as planning, and all of them used to run with the rights of a normal turn: the
agents a plan turn had sent out came back, and the work began without an approval.

The real engine and handlers run; only the SDK client is scripted (test_live_client_owner).
"""
import asyncio
import dataclasses
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import engine as _engine
import webapp as _webapp
from test_limit_resume import _due, _poll, _spent, limits  # noqa: E402,F401 - fixtures used by name
from test_live_client_owner import (  # noqa: E402,F401
    CHAT_A, CHAT_B, PROJECT_ID, SESSION_KEY, URL, _app, _auth, _finish, _record, _say, _seed, _send, _settle, _until,
    engines, fake_ctx, isolate, no_wake, world,
)


@pytest.fixture(autouse=True)
def plans(monkeypatch, tmp_path):
    for name in ("_plan_turn_chat", "_plan_gate_approved", "_plan_write_paths", "_ask_turn_chat"):
        monkeypatch.setattr(_engine, name, {})
    monkeypatch.setattr(_webapp, "_PLANS_DIR", tmp_path / "plans")
    for name in ("_plan_records", "_plan_pending_by_session", "_pending_plan_futures"):
        monkeypatch.setattr(_webapp, name, {})


async def _planning_chat(aiohttp_client, world, *agents):
    """Chat A was asked for a plan; its turn is over and there is no plan to approve yet."""
    _seed(world.ctx, CHAT_A, CHAT_B)
    client = await aiohttp_client(_app(world.ctx))
    world.cli.agents = list(agents)
    await _send(client, world.ctx, "plan it", CHAT_A, plan_mode=True)
    return client


async def _queue(world, text, chat_id=CHAT_A, **how):
    _webapp._chat_queue_enqueue(SESSION_KEY, text, chat_id, PROJECT_ID, **how)
    await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY)
    await _settle(world.ctx)


def _modes(world) -> dict:
    """The permission mode every prompt ran in, by its first words."""
    return {" ".join(q.split()[:2]): c.options.permission_mode for c in world.cli.built for q in c.queries}


def _approve(ctx):
    plan_id, _ = _webapp.create_pending_plan(ctx, SESSION_KEY, CHAT_A, "THE PLAN")
    assert _webapp.resolve_plan(ctx, plan_id, "approve")


async def test_the_news_about_an_agent_of_the_planning_turn(aiohttp_client, world):
    await _planning_chat(aiohttp_client, world, "a1")
    _finish("a1")
    await _until(lambda: any(q.startswith("[auto-continue]") for c in world.cli.built for q in c.queries))
    await _settle(world.ctx)
    assert _modes(world) == {"plan it": "plan", "[auto-continue] Background": "plan"}


async def test_going_on_after_the_usage_limit_has_reset(aiohttp_client, limits, no_wake):
    _seed(limits.ctx, CHAT_A)
    client = await aiohttp_client(_app(limits.ctx))
    limits.cli.refusals = [_spent()]
    await _send(client, limits.ctx, "plan it", CHAT_A, plan_mode=True)
    _due(limits)
    await _poll(limits.ctx)
    await _settle(limits.ctx)
    modes = _modes(limits)
    assert len(modes) == 2 and set(modes.values()) == {"plan"}, modes


@pytest.mark.parametrize("lane", ["steer", "chat"])
@pytest.mark.parametrize("running, sent, joins", [
    ({}, {"plan_mode": True}, False), ({}, {"ask_mode": True}, False), ({}, {}, True),
    ({"plan_mode": True}, {"plan_mode": True}, True), ({"ask_mode": True}, {"ask_mode": True}, True),
    ({"plan_mode": True}, {}, False),
    ({"plan_mode": True}, None, True),      # it does not say: a button's own prompt, an older window
])
async def test_a_message_joins_only_a_turn_of_its_kind(aiohttp_client, world, no_wake, lane, running, sent, joins):
    """"Make a plan", typed while the agent was at work, went into that turn with all its rights; "just do
    it", typed while it was planning, into one that refuses."""
    _seed(world.ctx, CHAT_A)
    client = await aiohttp_client(_app(world.ctx))
    world.cli.writes_for = 0.4
    turn = asyncio.create_task(_send(client, world.ctx, "first message", CHAT_A, **running))
    await _until(lambda: world.cli.built and world.cli.built[0].queries)
    await asyncio.sleep(0.1)
    toggles = {} if sent is None else {"plan_mode": False, "ask_mode": False, **sent}
    if lane == "steer":
        resp = await client.post(f"{URL}/chat/steer", json={"text": "second message", "chat_id": CHAT_A, **toggles},
                                 headers=_auth(world.ctx))
        steered = (await resp.json())["steered"]
    else:
        steered = (await _send(client, world.ctx, "second message", CHAT_A, **toggles))[0]["type"] == "steered"
    assert steered is joins
    await turn
    await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY)
    await _settle(world.ctx)
    mode = {"plan_mode": "plan", "ask_mode": "default"}.get(next(iter(running if sent is None else sent), ""), "bypassPermissions")
    assert _modes(world)["second message"] == mode


async def test_a_message_goes_by_the_turn_that_runs_not_by_the_last_one(aiohttp_client, world, no_wake, monkeypatch):
    """"Just do it", then at once "and plan that". The chat counts as planning until the new turn has said
    something, so the second one joined the first and would have been carried out."""
    client = await _planning_chat(aiohttp_client, world)
    monkeypatch.setattr(_webapp, "_note_planning", lambda *a: None)      # nothing heard yet
    world.cli.writes_for = 0.4
    turn = asyncio.create_task(_send(client, world.ctx, "just do", CHAT_A, plan_mode=False))
    await _until(lambda: any("just do" in q for c in world.cli.built for q in c.queries))
    await asyncio.sleep(0.1)
    (ack,) = await _send(client, world.ctx, "and plan", CHAT_A, plan_mode=True)
    assert ack["type"] == "queued"
    await turn
    await _settle(world.ctx)
    assert _modes(world)["and plan"] == "plan"


async def test_a_message_with_plan_mode_off_does_not_join_claudes_own_turn_for_the_plan(aiohttp_client, world, no_wake):
    client = await _planning_chat(aiohttp_client, world, "a1")
    planning = world.cli.built[0]
    await planning.arrives(planning.ended("a1"), *planning.wakes())
    (ack,) = await _send(client, world.ctx, "just do", CHAT_A, plan_mode=False)
    assert ack["type"] == "queued"
    await planning.arrives(*planning.answers("my findings"))
    await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY)
    await _settle(world.ctx)
    assert _modes(world)["just do"] == "bypassPermissions" and not _webapp._planning


async def test_what_does_not_say_goes_on_with_the_plan(aiohttp_client, world, no_wake):
    """The Recap button and other programs post without the toggle. That read as "off": full rights, and
    the plan was closed."""
    client = await _planning_chat(aiohttp_client, world)
    await _say(client, world.ctx, "recap please", CHAT_A)
    assert _modes(world)["recap please"] == "plan" and _webapp._planning


async def test_what_does_not_say_and_has_to_wait_goes_by_the_chat_when_it_runs(aiohttp_client, world, no_wake):
    """Recap, pressed while an answer was being written: it waited as a plan message, and opened the
    planning again after the approval."""
    client = await _planning_chat(aiohttp_client, world)
    world.ctx["running"][SESSION_KEY] = True
    (ack,) = await _send(client, world.ctx, "recap please", CHAT_A, ask_mode=True)
    assert ack["type"] == "queued"
    _approve(world.ctx)
    world.ctx["running"].clear()
    await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY)
    await _settle(world.ctx)
    assert _modes(world)["recap please"] == "default", "and it still asks, as its sender wanted"
    assert not _webapp._planning


@pytest.mark.parametrize("lane", ["queue", "queue, toggle off", "chat"])
async def test_a_compaction_has_no_say(aiohttp_client, world, no_wake, lane):
    client = await _planning_chat(aiohttp_client, world)
    if lane == "chat":
        await _send(client, world.ctx, "/compact", CHAT_A, plan_mode=False)
    else:
        await _queue(world, "/compact", **({"plan_mode": False} if "off" in lane else {}))
    assert _modes(world)["/compact"] == "plan" and _webapp._planning


async def test_the_news_about_the_first_agent_does_not_wait_for_the_last(aiohttp_client, world, no_wake):
    """The wake asks for the effort of the last message that was sent directly; the plan ran with another."""
    await _planning_chat(aiohttp_client, world, "a1", "a2")
    _finish("a1")
    await _queue(world, "[auto-continue] news", effort="max")
    assert len(world.cli.built) == 1 and _modes(world)["[auto-continue] news"] == "plan"


@pytest.fixture
def words(monkeypatch):
    """What the windows of chat A are told about its Plan mode, in order."""
    heard: list = []
    real = _webapp._bus_publish
    monkeypatch.setattr(_webapp, "_bus_publish", lambda key, ev, persist=True: (
        heard.append(ev) if ev.get("kind") == "planning" and ev["chat_id"] == CHAT_A else None,
        real(key, ev, persist=persist))[1])
    return heard


async def _listed(world):
    resp = await _webapp.api_project_chats_list(_Request(world.ctx))
    return {c["id"]: (c["planning"] or {}).get("open") for c in json.loads(resp.text)["chats"]}


async def test_every_window_hears_what_was_said_last(aiohttp_client, world, no_wake, words):
    """When it is said, not when it runs: a message leaves the queue before its turn begins, and a look at
    the chats in between switched the toggle off under the operator."""
    _seed(world.ctx, CHAT_A, CHAT_B)
    client = await aiohttp_client(_app(world.ctx))
    world.ctx["running"][SESSION_KEY] = True

    async def says(lane, text, plan, name):
        body = {"text": text, "prompt": text, "chat_id": CHAT_A, "plan_mode": plan, "msg_id": name}
        await (await client.post(f"{URL}/{lane}", json=body, headers=_auth(world.ctx))).read()
    await says("chat", "plan this", True, "m-1")
    assert await _listed(world) == {CHAT_A: True, CHAT_B: None}
    await says("chat/steer", "carry out", False, "m-2")
    await says("chat/steer", "/compact", True, "m-3")
    await says("chat", "/compact", True, "m-4")     # a double tap, whichever door it takes
    assert [it.get("plan_mode") for it in _webapp._chat_queue_get(SESSION_KEY)] == [True, False, None]
    await says("chat/queue", "and plan that", True, "")
    assert [w["open"] for w in words] == [True, False, True] and words[1]["said"] == ["m-1", "m-2"]
    assert words[0]["n"] < words[1]["n"] < words[2]["n"]
    assert not _webapp._planning, "nothing has run"

    world.ctx["running"].clear()
    await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY)
    await _settle(world.ctx)
    assert _modes(world)["carry out"] == "bypassPermissions" and _webapp._planning
    assert len(words) == 3 and await _listed(world) == {CHAT_A: True, CHAT_B: None}
    _approve(world.ctx)
    assert words[-1]["open"] is False and await _listed(world) == {CHAT_A: False, CHAT_B: None}


async def test_an_approval_does_not_unsay_the_next_plan(world, words):
    _seed(world.ctx, CHAT_A)
    _webapp._say_plan(SESSION_KEY, CHAT_A, True, "m-1")
    _webapp._chat_queue_enqueue(SESSION_KEY, "plan more", CHAT_A, PROJECT_ID, plan_mode=True)
    _approve(world.ctx)
    assert [w["open"] for w in words] == [True]


@pytest.mark.parametrize("how", ["deleted", "taken back"])
async def test_a_message_that_will_not_run_has_not_switched_plan_mode_off(aiohttp_client, world, no_wake, words, how):
    client = await _planning_chat(aiohttp_client, world)
    world.ctx["running"][SESSION_KEY] = True
    (ack,) = await _send(client, world.ctx, "just do", CHAT_A, plan_mode=False)
    assert words[-1]["open"] is False and _webapp._planning
    if how == "deleted":
        assert _webapp._chat_queue_delete(SESSION_KEY, ack["item"]["id"])
    else:
        _webapp._chat_queue_take(SESSION_KEY, CHAT_A)
    assert words[-1]["open"] is True
    assert words[-1]["said"][-1] != words[-2]["said"][-1], "a word nobody has a name for is still a new one"
    world.ctx["running"].clear()


@pytest.mark.parametrize("behind", [None, True, False])
async def test_a_plan_that_was_overtaken_shows_when_it_begins(world, words, behind):
    """It had to wait for the chat's own agents, and a normal message sent after it went first. But the
    last word stays with a message that waits behind it."""
    _seed(world.ctx, CHAT_A)
    _webapp._say_plan(SESSION_KEY, CHAT_A, False, "m-1")
    if behind is not None:
        _webapp._chat_queue_enqueue(SESSION_KEY, "and then", CHAT_A, PROJECT_ID, plan_mode=behind)
    _webapp._note_planning(SESSION_KEY, CHAT_A, True)
    assert words[-1]["open"] is (behind is not False)


async def test_a_message_that_names_no_chat_moves_no_toggle(aiohttp_client, world, no_wake, monkeypatch):
    """Its event went to every window, and each took it for its own chat."""
    client = await _planning_chat(aiohttp_client, world)
    told: list = []
    monkeypatch.setattr(_webapp, "_bus_publish", lambda key, ev, persist=True: told.append(ev))
    world.ctx["running"][SESSION_KEY] = True
    for lane in ("chat/steer", "chat/queue"):
        resp = await client.post(f"{URL}/{lane}", json={"text": f"do {lane}", "plan_mode": False}, headers=_auth(world.ctx))
        assert resp.status == 201
    assert [ev for ev in told if ev.get("kind") == "planning"] == []
    assert await _listed(world) == {CHAT_A: True, CHAT_B: None}
    world.ctx["running"].clear()


async def test_the_same_text_sent_again_to_have_it_planned(aiohttp_client, world, no_wake):
    """It was dropped as a double tap: the message without the plan ran, the one with it did not."""
    _seed(world.ctx, CHAT_A)
    client = await aiohttp_client(_app(world.ctx))
    world.ctx["running"][SESSION_KEY] = True
    for plan, dropped in ((False, None), (False, True), (True, None), (True, True)):
        (ack,) = await _send(client, world.ctx, "tidy up", CHAT_A, plan_mode=plan)
        assert ack.get("duplicate") is dropped
    assert [it["plan_mode"] for it in _webapp._chat_queue_get(SESSION_KEY)] == [False, True]
    world.ctx["running"].clear()


class _Request:
    def __init__(self, ctx):
        self.app, self.match_info = {"ctx": ctx}, {"id": PROJECT_ID}


@pytest.mark.parametrize("toggle, mode", [(None, "plan"), (True, "plan"), (False, "bypassPermissions")])
async def test_a_message_that_missed_the_turn(aiohttp_client, world, no_wake, toggle, mode):
    """The window names its toggle; an older one does not, and then the chat's planning goes on."""
    client = await _planning_chat(aiohttp_client, world)
    body = {"text": "look here", "chat_id": CHAT_A, **({} if toggle is None else {"plan_mode": toggle})}
    resp = await client.post(f"{URL}/chat/steer", json=body, headers=_auth(world.ctx))
    assert (await resp.json())["steered"] is False
    await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY)
    await _settle(world.ctx)
    assert _modes(world)["look here"] == mode


@pytest.mark.parametrize("closes", ["approval", "message", "queued message"])
async def test_what_ends_the_planning(aiohttp_client, world, no_wake, closes):
    client = await _planning_chat(aiohttp_client, world)
    if closes == "approval":
        _approve(world.ctx)
    elif closes == "message":
        await _send(client, world.ctx, "just do", CHAT_A, plan_mode=False)
    else:
        await _queue(world, "just do", plan_mode=False)
    await _queue(world, "[auto-continue] news")
    assert _modes(world)["[auto-continue] news"] == "bypassPermissions"


async def test_a_deferred_run_in_that_chat(aiohttp_client, world, no_wake, monkeypatch, tmp_path):
    monkeypatch.setattr(_webapp, "_DEFERRED_FILE", tmp_path / "deferred.json")
    await _planning_chat(aiohttp_client, world)
    record = {"id": "def-1", "session_key": SESSION_KEY, "prompt": "deferred work", "status": "running",
              "resume_session_id": _record(world.ctx, CHAT_A)["session_id"]}
    _webapp._save_deferred([record])
    await _webapp._execute_deferred(world.ctx, record)
    assert _modes(world)["deferred work"] == "plan"


async def test_a_deferred_run_whose_client_is_held_waits_quietly(aiohttp_client, world, no_wake, monkeypatch, tmp_path):
    """It reported a failed run with every look at the clock, a push message each time."""
    monkeypatch.setattr(_webapp, "_DEFERRED_FILE", tmp_path / "deferred.json")
    monkeypatch.setattr(_webapp, "_awaiting", {})
    # The deferred job must use a different account even when the host's active login is "work".
    monkeypatch.setattr(_engine._accounts, "active_id", lambda: _engine._accounts.MAIN_ID)
    heard: list = []
    real = _webapp._bus_publish
    monkeypatch.setattr(_webapp, "_bus_publish", lambda key, ev, persist=True: (
        heard.append(ev.get("outcome") or ev["kind"]) if ev.get("kind") in ("run_end", "notification") else None,
        real(key, ev, persist=persist))[1])
    await _planning_chat(aiohttp_client, world, "a1")
    world.ctx["live_clients"][SESSION_KEY].account = "work"     # the chat's; a deferred run asks for the project's
    heard.clear()
    record = {"id": "def-1", "project": "p", "session_key": SESSION_KEY, "prompt": "deferred work", "status": "running",
              "resume_session_id": _record(world.ctx, CHAT_A)["session_id"]}
    _webapp._save_deferred([record])
    assert _webapp._deferred_wait(world.ctx, record) is None, "nobody can tell before the engine is asked"
    await _webapp._execute_deferred(world.ctx, record)
    (record,) = _webapp._load_deferred()
    assert (record["status"], heard) == ("pending", ["requeued"]) and not _webapp._awaiting
    assert _webapp._deferred_wait(world.ctx, record) == "Waiting for 1 background task: this turn needs a new client"
    _finish("a1")
    assert _webapp._deferred_wait(world.ctx, record) is None
    await _webapp._execute_deferred(world.ctx, record)
    assert _webapp._load_deferred()[0]["status"] == "fired" and _modes(world)["deferred work"] == "plan"


async def test_a_plan_message_joins_the_agents_of_its_plan_without_waiting(aiohttp_client, world, no_wake):
    """The client is held by them, and it is the plan's own."""
    client = await _planning_chat(aiohttp_client, world, "a1")
    events = await _send(client, world.ctx, "look here", CHAT_A, plan_mode=True)
    assert [e["type"] for e in events if e["type"] in ("queued", "error")] == []
    assert len(world.cli.built) == 1 and _modes(world)["look here"] == "plan"
    (ack,) = await _send(client, world.ctx, "ask me", CHAT_A, plan_mode=False, ask_mode=True)
    assert ack["type"] == "queued", "another gate needs another client"


async def _may_write(world) -> bool:
    """What the approval callback of the live client answers to a file edit."""
    ask = world.ctx["live_clients"][SESSION_KEY].client.options.can_use_tool
    return (await ask("Write", {"file_path": "/x/y.py"}, None)).behavior == "allow"


async def test_an_approval_is_for_the_plan_it_was_given_to(aiohttp_client, world, no_wake):
    client = await _planning_chat(aiohttp_client, world, "a1")
    _engine._plan_gate_approved[SESSION_KEY] = True
    _approve(world.ctx)
    await _send(client, world.ctx, "plan more", CHAT_A, plan_mode=True)
    assert _modes(world)["plan more"] == "plan" and not await _may_write(world)


async def test_the_next_plan_does_not_stop_work_that_was_ordered(aiohttp_client, world, no_wake, monkeypatch):
    """An agent of the plan holds its client, so "just do it" runs there and sends out a worker. The next
    plan then took that same client, and the worker lost its rights halfway."""
    monkeypatch.setattr(_webapp, "_MUST_WAIT_RETRY_SEC", 0)
    client = await _planning_chat(aiohttp_client, world, "a1")
    world.cli.agents = ["w1"]
    await _send(client, world.ctx, "just do", CHAT_A, plan_mode=False)
    assert len(world.cli.built) == 1 and await _may_write(world)
    (ack,) = await _send(client, world.ctx, "plan more", CHAT_A, plan_mode=True)
    assert ack["type"] == "queued" and await _may_write(world)
    assert await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY)      # asks the engine once
    await _until(lambda: not world.ctx["running"])
    for task in ("a1", "w1"):
        assert await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY) is False and await _may_write(world)
        _finish(task)
    await _until(lambda: "plan more" in _modes(world))
    await _settle(world.ctx)
    assert _modes(world)["plan more"] == "plan" and not await _may_write(world)


@pytest.mark.parametrize("lane", ["chat", "queue"])
async def test_a_message_that_did_not_get_through_changes_nothing(aiohttp_client, world, no_wake, monkeypatch, lane):
    client = await _planning_chat(aiohttp_client, world)

    async def broken(**kw):
        yield {"type": "error", "exc": RuntimeError("no connection")}
    monkeypatch.setitem(world.ctx, "run_engine", broken)
    if lane == "chat":
        await _send(client, world.ctx, "plan more", CHAT_A, plan_mode=True)
        await _send(client, world.ctx, "just do", CHAT_B, plan_mode=True)
        assert await _listed(world) == {CHAT_A: True, CHAT_B: True}, "it was asked for, though it failed"
        await _send(client, world.ctx, "just do", CHAT_A, plan_mode=False)
    else:
        await _queue(world, "just do", plan_mode=False)
    assert _webapp._planning == {_webapp._planning_key(SESSION_KEY, CHAT_A)}


async def test_a_chat_that_moved_to_an_engine_without_plan_mode(aiohttp_client, world, no_wake, monkeypatch):
    """Its plan belongs to the engine it left. Recap and the cockpit's own compaction were refused with
    "turn Plan mode off", which nobody had turned on there. A message sent in Plan mode is still refused."""
    client = await _planning_chat(aiohttp_client, world)
    asked: list = []

    async def elsewhere(**kw):
        asked.append((kw["prompt"], kw["plan_mode"]))
        yield {"type": "result", "grok_session_id": "G"}
    spec = _webapp.providers.get("claude")
    monkeypatch.setitem(_webapp.providers._REGISTRY, "claude", dataclasses.replace(
        spec, capabilities=lambda: {**spec.capabilities(), "plan_mode": False}))
    monkeypatch.setitem(world.ctx, "run_engine", elsewhere)
    await _send(client, world.ctx, "recap please", CHAT_A)
    await _queue(world, "/compact", early=True)
    await _queue(world, "recap later")
    assert asked == [("recap please", False), ("/compact", False), ("recap later", False)] and _webapp._planning
    resp = await client.post(f"{URL}/chat", json={"prompt": "plan more", "chat_id": CHAT_A, "plan_mode": True},
                             headers=_auth(world.ctx))
    assert resp.status == 409
    await _queue(world, "plan later", plan_mode=True)
    await _queue(world, "[auto-continue] news")
    assert len(asked) == 3, "what the plan had started is not carried on without one"


async def test_an_urgent_command_keeps_its_toggles(aiohttp_client, world, no_wake):
    _seed(world.ctx, CHAT_A)
    client = await aiohttp_client(_app(world.ctx))
    world.ctx["running"][SESSION_KEY] = True
    body = {"text": "/goal clear", "chat_id": CHAT_A, "urgent": True, "plan_mode": True, "ask_mode": False}
    item = (await (await client.post(f"{URL}/chat/steer", json=body, headers=_auth(world.ctx))).json())["item"]
    assert (item["plan_mode"], item["ask_mode"]) == (True, False)
    world.ctx["running"].clear()


async def test_a_parked_turn_goes_by_the_chat_when_it_runs(world, monkeypatch):
    """Parked while the local model is away; the plan may be approved by then."""
    _seed(world.ctx, CHAT_A)
    _webapp._note_planning(SESSION_KEY, CHAT_A, True)

    async def away(*a):
        return None, "the local model is not running"
    monkeypatch.setattr(_webapp, "_resolve_run_backend", away)
    item = _webapp._chat_queue_enqueue(SESSION_KEY, "news", CHAT_A, PROJECT_ID,
                                       pinned_runtime={"provider": "claude", "model": "m", "backend": "ollama"})
    _webapp._CHAT_QUEUE[SESSION_KEY].clear()
    await _webapp._chat_queue_execute(world.ctx, SESSION_KEY, item)
    (parked,) = _webapp._chat_queue_get(SESSION_KEY)
    assert "plan_mode" not in parked
    _webapp._CHAT_QUEUE[SESSION_KEY].clear()


async def test_a_deleted_chat_leaves_nothing(world):
    _seed(world.ctx, CHAT_A, CHAT_B)
    for chat in (CHAT_A, CHAT_B):
        _webapp._note_planning(SESSION_KEY, chat, True)
    assert len(_webapp._plan_words) == 2
    request = _Request(world.ctx)
    request.match_info["chat_id"] = CHAT_B
    assert (await _webapp.api_project_chats_delete(request)).status == 200
    assert _webapp._planning == set(_webapp._plan_words) == {_webapp._planning_key(SESSION_KEY, CHAT_A)}


async def test_it_is_the_chats_own(aiohttp_client, world, no_wake):
    client = await _planning_chat(aiohttp_client, world)
    await _queue(world, "for B", CHAT_B)
    await _send(client, world.ctx, "B speaks", CHAT_B, plan_mode=False)
    await _queue(world, "for A")
    modes = _modes(world)
    assert (modes["for B"], modes["B speaks"], modes["for A"]) == ("bypassPermissions", "bypassPermissions", "plan")


async def test_an_approval_is_not_taken_back_by_the_rest_of_its_turn(aiohttp_client, world, no_wake):
    _seed(world.ctx, CHAT_A)
    client = await aiohttp_client(_app(world.ctx))
    world.cli.writes_for = 0.3
    turn = asyncio.create_task(_send(client, world.ctx, "plan it", CHAT_A, plan_mode=True))
    await _until(lambda: _webapp._planning)
    _approve(world.ctx)
    await turn
    assert _webapp._planning == set()


async def test_it_survives_a_restart(world, monkeypatch, tmp_path):
    monkeypatch.setattr(_webapp, "_CRASH_STATE_FILE", None)
    monkeypatch.setattr(_webapp, "_crash_state_dirty", False)
    _webapp._crash_state_init(world.ctx)
    _webapp._note_planning(SESSION_KEY, CHAT_A, True)
    assert _webapp._crash_state_dirty, "the snapshot loop writes only what is marked"
    said = dict(_webapp._plan_words)
    _webapp._save_crash_state()
    _webapp._planning.clear()
    _webapp._plan_words.clear()
    _webapp._crash_state_init(world.ctx)
    assert _webapp._plan_words == said and said
    await _queue_only(world, "[auto-continue] news")
    assert _modes(world)["[auto-continue] news"] == "plan"


async def _queue_only(world, text):
    _seed(world.ctx, CHAT_A)
    await _queue(world, text)


async def test_asking_for_each_step_gives_way_to_the_plan(aiohttp_client, world, no_wake):
    """"Ask me" is inherited from the project's last message, whichever chat it came from."""
    client = await _planning_chat(aiohttp_client, world)
    await _send(client, world.ctx, "careful there", CHAT_B, ask_mode=True)
    await _queue(world, "for A")
    assert _modes(world)["for A"] == "plan"
