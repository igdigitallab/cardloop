"""
A persistent Claude client belongs to one conversation (spec-102 review).

A project's chats share one session_key and so one live client. The CLI goes on from whatever
session it is on: a `resume` given to a connected client is ignored. The scripted CLI here behaves
the same way and answers with everything ITS conversation has been told, so a message that lands in
the wrong conversation shows up in the reply.

The real engine and the real cockpit handlers run; only the SDK client is scripted.
"""
import asyncio
import json
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).parent))

import engine as _engine
import webapp as _webapp
from claude_agent_sdk import (
    AssistantMessage, RateLimitEvent, ResultMessage, SystemMessage, TaskNotificationMessage, TaskStartedMessage,
    TextBlock,
)
from test_grok_wiring import (  # noqa: E402,F401 - fixtures used by name
    CHAT_ID, PROJECT_ID, SESSION_KEY, _auth, _sse_events, engines, fake_ctx, isolate,
)

URL = f"/api/projects/{PROJECT_ID}"
CHAT_A, CHAT_B = CHAT_ID, "bbbbbb"


class _Cli:
    """Every transcript on disk, and every client ever built."""

    def __init__(self, cwd):
        self.dir = Path.home() / ".claude" / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(cwd))
        self.dir.mkdir(parents=True, exist_ok=True)
        self.told: "dict[str, list[str]]" = {}
        self.built: list = []
        self.agents: list = []      # task ids the next turn starts
        self.ending: list = []      # task ids that end in the next turn
        self.asks_again = False     # ... and the model is asked once more before it answers
        self.writes_for = 0         # how long its final answer takes
        self.no_result = 0          # turns that end before the CLI says which session they were
        self.refusals: list = []    # turns the usage limit cuts off: what the CLI says about it, or None

    def __call__(self, options=None, **_):
        client = _Client(self, options)
        self.built.append(client)
        return client

    def queries(self, session):
        """The whole prompts written to clients of this conversation."""
        return [q for c in self.built if c.session == session for q in c.queries]

    def record(self, session, prompt):
        self.told.setdefault(session, []).append(prompt)
        line = {"type": "assistant", "message": {"role": "assistant",
                                                 "usage": {"input_tokens": 1000}}}
        with open(self.dir / f"{session}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")


class _Client:
    def __init__(self, cli, options):
        self.cli = cli
        self.options = options
        self.context: "list[str]" = []      # what the prompt hook told the model, per query
        self.session = getattr(options, "resume", None) or f"sess-{len(cli.built) + 1}"
        self.gone = False
        self.queries: list = []
        self.between = asyncio.Queue()      # what the test lets arrive while no turn runs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        self.gone = True
        return False

    async def connect(self):
        pass

    async def disconnect(self):
        self.gone = True

    async def interrupt(self):
        pass

    async def query(self, prompt):
        assert not self.gone, "a disconnected client was written to"
        self.queries.append(prompt)
        hook = self.options.hooks["UserPromptSubmit"][0].hooks[0]     # as the CLI does
        out = await hook({"session_id": self.session}, None, None)
        self.context.append(out.get("hookSpecificOutput", {}).get("additionalContext", ""))
        self.cli.record(self.session, prompt.strip().splitlines()[-1])

    async def receive_response(self):
        yield SystemMessage(subtype="init", data={"session_id": self.session, "model": "opus"})
        agents, self.cli.agents = self.cli.agents, []
        for task_id in agents:
            yield TaskStartedMessage(
                subtype="task_started", data={}, task_id=task_id, description=f"work {task_id}",
                uuid="u", session_id=self.session, tool_use_id=f"tool-{task_id}",
                task_type="local_workflow" if task_id.startswith("wf") else "local_agent")
        ending, self.cli.ending = self.cli.ending, []
        for task_id in ending:
            yield self.ended(task_id)
        if ending and self.cli.asks_again:
            yield self.wakes()[1]
        await asyncio.sleep(self.cli.writes_for)
        self.cli.writes_for = 0
        if self.cli.no_result:
            self.cli.no_result -= 1
            return
        if self.cli.refusals:
            for message in self.refused(self.cli.refusals.pop(0)):
                yield message
            return
        heard = "; ".join(self.cli.told[self.session])
        yield AssistantMessage(content=[TextBlock(text=f"heard: {heard}")], model="claude-opus-5-5",
                               usage={"input_tokens": 1000}, parent_tool_use_id=None)
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                            num_turns=1, session_id=self.session)

    async def receive_messages(self):
        while True:
            yield await self.between.get()

    async def arrives(self, *messages):
        for message in messages:
            self.between.put_nowait(message)
        await asyncio.sleep(0.03)

    def ended(self, task_id):
        return TaskNotificationMessage(
            subtype="task_notification", data={}, task_id=task_id, status="completed", output_file="",
            summary="", uuid="u", session_id=self.session, tool_use_id=f"tool-{task_id}")

    def wakes(self):
        """How a turn the CLI starts itself begins (recorded on CLI 2.1.358)."""
        return (SystemMessage(subtype="init", data={"session_id": self.session, "model": "opus"}),
                SystemMessage(subtype="status", data={"status": "requesting"}))

    def refused(self, limit=None):
        """A turn at a spent usage limit. The CLI reports the window when its state changes, so only
        the first refusal names it."""
        return (*([RateLimitEvent(rate_limit_info=limit, uuid="u", session_id=self.session)] if limit else []),
                AssistantMessage(content=[TextBlock(text="You've hit your 5-hour limit")], model="<synthetic>"),
                ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=True,
                              num_turns=1, session_id=self.session, api_error_status=429))

    def answers(self, text):
        # a grown context: the meter's last event goes out as the run is being closed
        return (AssistantMessage(content=[TextBlock(text=text)], model="claude-opus-5-5",
                                 usage={"input_tokens": 2000}, parent_tool_use_id=None),
                ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                              num_turns=1, session_id=self.session))


@pytest.fixture
async def world(fake_ctx, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name, value in (("PERSISTENT_CLIENT", True), ("CARD_LINGER_MAX_SEC", 0),
                        ("append_usage_ledger", lambda row: None), ("audit", lambda *a, **k: None),
                        ("_timeline_append_cb", None),
                        ("_has_live_subagents_cb", _webapp._has_live_agent_monitors),
                        ("_monitor_update_cb", _webapp._monitor_update),
                        ("_running_stream_agents_cb", _webapp._running_stream_agents),
                        ("_client_replaced_cb", _webapp._client_replaced),
                        ("_bg_run_cb", _webapp._bg_run_event)):
        monkeypatch.setattr(_engine, name, value)
    for name in ("_monitors", "_live_chat", "_last_turn_options", "_bg_run_ids", "_bg_run_chat",
                 "_bg_continue_count", "_completion_wake_pending", "_live_turns", "_CHAT_QUEUE"):
        monkeypatch.setattr(_webapp, name, {})
    for name, empty in (("_board_told", {}), ("_ultracode_told", set()), ("_turn_context", {}),
                        ("_turn_commit", {})):
        monkeypatch.setattr(_engine, name, empty)
    monkeypatch.setattr(_webapp, "_WEBAPP_CTX", fake_ctx)
    monkeypatch.setattr(_webapp, "_AUTO_CONTINUE_ON", True)
    monkeypatch.setattr(_webapp, "_AUTO_CONTINUE_DEBOUNCE_SEC", 0)
    monkeypatch.setattr(_webapp, "_secrets_read", lambda *a, **k: {})
    monkeypatch.setattr(_webapp, "_build_agents_kwargs", lambda *a, **k: {})
    project = _webapp._find_project_by_id(fake_ctx, PROJECT_ID)
    cli = _Cli(project["cwd"])
    monkeypatch.setattr(_engine, "ClaudeSDKClient", cli)
    fake_ctx["run_engine"] = _engine.run_engine
    fake_ctx["live_clients"] = {}
    fake_ctx["evict_live_client"] = _engine._evict_live_client
    yield SimpleNamespace(cli=cli, ctx=fake_ctx, cwd=project["cwd"])
    for key in list(fake_ctx["live_clients"]):
        await _engine._evict_live_client(key, fake_ctx)


@pytest.fixture
def no_wake(monkeypatch):
    """The cockpit's own completion wake comes 20 s after a task; here it would come at once."""
    monkeypatch.setattr(_webapp, "_AUTO_CONTINUE_ON", False)


def _seed(ctx, *ids, active=None):
    _webapp._save_chats(ctx, {PROJECT_ID: {"active": active or ids[0], "chats": [
        {"id": i, "name": i, "provider": "claude", "model": None} for i in ids]}})


def _record(ctx, chat_id):
    return next(c for c in _webapp._load_chats(ctx)[PROJECT_ID]["chats"] if c["id"] == chat_id)


def _app(ctx):
    from aiohttp import web

    app = web.Application(middlewares=[_webapp.auth_middleware])
    app["ctx"] = ctx
    app.router.add_post("/api/projects/{id}/chat", _webapp.api_project_chat)
    app.router.add_post("/api/projects/{id}/chat/steer", _webapp.api_chat_steer)
    app.router.add_post("/api/projects/{id}/rotate", _webapp.api_project_rotate)
    app.router.add_post("/api/projects/{id}/session", _webapp.api_project_set_session)
    app.router.add_post("/api/projects/{id}/rewind-conversation", _webapp.api_project_rewind_conversation)
    app.router.add_post("/api/projects/{id}/agents/stop", _webapp.api_project_agents_stop)
    app.router.add_get("/api/projects/{id}/chat/queue", _webapp.api_chat_queue_list)
    app.router.add_post("/api/projects/{id}/chat/queue", _webapp.api_chat_queue_add)
    app.router.add_get("/api/projects/{id}/live", _webapp.api_project_live)
    return app


async def _say(client, ctx, prompt, chat_id):
    resp = await client.post(f"{URL}/chat", json={"prompt": prompt, "chat_id": chat_id},
                             headers=_auth(ctx))
    assert resp.status == 200, await resp.text()
    events = await _sse_events(resp)
    assert not [e for e in events if e.get("type") == "error"], events
    return " ".join(e["text"] for e in events if e.get("type") == "text")


async def _settle(ctx):
    for _ in range(300):
        await asyncio.sleep(0.02)
        if (not ctx["running"].get(SESSION_KEY) and not _webapp._chat_queue_get(SESSION_KEY)
                and not _webapp._completion_wake_pending.get(SESSION_KEY)):
            return
    raise AssertionError("the session did not go idle")


def _finish(task_id):
    _webapp._monitor_update(SESSION_KEY, {"id": task_id, "status": "done"}, only_existing=True)


# ═════════════════════════ two chats ═════════════════════════


async def test_each_chat_is_answered_from_its_own_conversation(aiohttp_client, world):
    _seed(world.ctx, CHAT_A, CHAT_B)
    client = await aiohttp_client(_app(world.ctx))
    assert await _say(client, world.ctx, "apple", CHAT_A) == "heard: apple"
    assert await _say(client, world.ctx, "banana", CHAT_B) == "heard: banana"
    assert await _say(client, world.ctx, "cherry", CHAT_A) == "heard: apple; cherry"
    assert await _say(client, world.ctx, "damson", CHAT_B) == "heard: banana; damson"
    assert _record(world.ctx, CHAT_A)["session_id"] != _record(world.ctx, CHAT_B)["session_id"]
    assert [c.gone for c in world.cli.built] == [True, True, True, False]


async def _send(client, ctx, prompt, chat_id, **extra):
    resp = await client.post(f"{URL}/chat", json={"prompt": prompt, "chat_id": chat_id, **extra},
                             headers=_auth(ctx))
    assert resp.status == 200, await resp.text()
    return await _sse_events(resp)


async def _listed(client, ctx):
    resp = await client.get(f"{URL}/chat/queue", headers=_auth(ctx))
    return (await resp.json())["items"]


def _queued():
    return [(i["chat_id"], i["text"]) for i in _webapp._chat_queue_get(SESSION_KEY)]


async def _busy_a(aiohttp_client, world, *tasks):
    """Chat A has been answered and its background work (`tasks`) is still running."""
    _seed(world.ctx, CHAT_A, CHAT_B)
    client = await aiohttp_client(_app(world.ctx))
    world.cli.agents = list(tasks or ["a1"])
    await _say(client, world.ctx, "apple", CHAT_A)
    return client, world.cli.built[0]


async def test_a_turn_waits_while_another_chats_tasks_hold_the_client(aiohttp_client, world):
    client, first = await _busy_a(aiohttp_client, world, "a1", "wf1")
    _webapp._monitor_update(SESSION_KEY, {"id": "wf1", "kind": "workflow", "status": "running"})

    (ack,) = await _send(client, world.ctx, "banana", CHAT_B)
    reason = f"Waiting for 2 background tasks of chat «{CHAT_A}»"
    assert (ack["type"], ack["reason"], ack["item"]["blocked_reason"]) == ("queued", reason, reason)
    assert (await _send(client, world.ctx, "banana", CHAT_B))[0]["duplicate"] is True
    (listed,) = await _listed(client, world.ctx)
    assert listed["blocked_reason"] == reason
    assert "blocked_reason" not in _webapp._chat_queue_get(SESSION_KEY)[0], "computed, never stored"

    assert await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY) is False
    assert world.cli.built == [first] and not first.gone and first.queries == ["apple"]
    assert not world.ctx["running"]


async def test_the_owning_chat_goes_on_past_a_waiting_message(aiohttp_client, world):
    client, first = await _busy_a(aiohttp_client, world)
    await _send(client, world.ctx, "banana", CHAT_B)
    assert await _say(client, world.ctx, "cherry", CHAT_A) == "heard: apple; cherry"
    _webapp._chat_queue_enqueue(SESSION_KEY, "damson", CHAT_A, PROJECT_ID)
    _webapp._chat_queue_enqueue(SESSION_KEY, "/compact", CHAT_A, PROJECT_ID)
    await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY)
    for _ in range(100):
        await asyncio.sleep(0.02)
        if len(first.queries) == 4 and not world.ctx["running"]:
            break
    assert first.queries == ["apple", "cherry", "damson", "/compact"]
    assert _queued() == [(CHAT_B, "banana")] and len(world.cli.built) == 1


async def test_the_waiting_message_runs_as_soon_as_the_last_task_ends(aiohttp_client, world, monkeypatch):
    monkeypatch.setattr(_webapp, "_AUTO_CONTINUE_ON", False)
    client, first = await _busy_a(aiohttp_client, world, "a1", "a2")
    await _send(client, world.ctx, "banana", CHAT_B)
    _finish("a1")
    await asyncio.sleep(0.6)
    assert _queued() == [(CHAT_B, "banana")]
    _finish("a2")
    for _ in range(100):                       # no backstop loop here: the flip itself redrains
        await asyncio.sleep(0.02)
        if len(world.cli.built) == 2 and not world.ctx["running"]:
            break
    assert first.gone and world.cli.queries(world.cli.built[1].session) == ["banana"]


async def _until(condition, seconds=5):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "it never happened"
        await asyncio.sleep(0.02)


async def test_the_other_chat_answers_its_finished_agent_before_anyone_takes_the_client(
        aiohttp_client, world, no_wake, monkeypatch):
    """The CLI reports the last agent and starts a turn on it by itself. Until the model has spoken
    nothing of that turn is on screen, and a waiting message used to close the client under it."""
    said: list = []
    real = _webapp._bus_publish
    monkeypatch.setattr(_webapp, "_bus_publish",
                        lambda sk, ev, persist=True: (said.append(ev), real(sk, ev, persist=persist))[1])
    client, first = await _busy_a(aiohttp_client, world)
    await _send(client, world.ctx, "banana", CHAT_B)

    await first.arrives(first.ended("a1"))                  # `init` is ~30 ms away
    assert _webapp._monitors[SESSION_KEY]["a1"]["status"] == "done"
    await asyncio.sleep(0.5)                                # past the redrain of the flip
    assert (await _listed(client, world.ctx))[0]["blocked_reason"] == (
        f"Waiting for chat «{CHAT_A}» to finish its answer")
    await first.arrives(*first.wakes())                     # the model is thinking
    assert "run_start" in [e.get("kind") for e in said if e.get("source") == "bg"], "it is on screen already"
    assert await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY) is False
    assert _queued() == [(CHAT_B, "banana")] and not first.gone

    await first.arrives(*first.answers("the agent found X"))
    await _until(lambda: not _queued() and not world.ctx["running"])
    assert "the agent found X" in [e.get("text") for e in said]
    assert first.gone and world.cli.built[1].queries == ["banana"]


async def test_the_operator_can_talk_to_a_turn_the_cli_started_itself(aiohttp_client, world, no_wake, monkeypatch):
    """It can last for hours. A message to its chat goes in, as into the operator's own turn."""
    said: list = []
    real = _webapp._bus_publish
    monkeypatch.setattr(_webapp, "_bus_publish",
                        lambda sk, ev, persist=True: (said.append(ev), real(sk, ev, persist=persist))[1])
    client, first = await _busy_a(aiohttp_client, world)
    _webapp._bg_continue_count[SESSION_KEY] = 12        # a spent budget
    speaks, ends = first.answers("looking into it")
    await first.arrives(first.ended("a1"), *first.wakes(), speaks)
    assert await _send(client, world.ctx, "cherry", CHAT_A) == [{"type": "steered"}]
    assert first.queries == ["apple", "cherry"] and _queued() == []
    assert SESSION_KEY not in _webapp._bg_continue_count, "the operator has spoken: a new episode"
    (steer,) = [e for e in said if e.get("kind") == "steer"]
    assert (steer["text"], steer["chat_id"]) == ("cherry", CHAT_A) and steer.get("seq")

    # what does not belong in that turn waits for its end
    for text, chat, extra in (("banana", CHAT_B, {}), ("plan it", CHAT_A, {"plan_mode": True}),
                              ("/compact", CHAT_A, {})):
        assert (await _send(client, world.ctx, text, chat, **extra))[0]["type"] == "queued"
    assert [t for _, t in _queued()] == ["banana", "plan it", "/compact"] and len(first.queries) == 2

    # read too late, "cherry" opens a turn of its own: the other chat does not slip in before it
    del _webapp._CHAT_QUEUE[SESSION_KEY][1:]
    await first.arrives(ends)
    await asyncio.sleep(0.5)
    assert (CHAT_B, "banana") in _queued() and not first.gone


@pytest.mark.parametrize("provider", ["codex", "claude"])
async def test_no_message_goes_into_another_chats_own_turn(
        aiohttp_client, world, no_wake, engines, monkeypatch, provider):
    """Chat A's turn begins while chat B is being answered, so the live buffer still names B: B's next
    message was written into A's Claude session, and B never answered."""
    monkeypatch.setenv("CODEX_ENABLED", "true")
    client, first = await _busy_a(aiohttp_client, world)
    data = _webapp._load_chats(world.ctx)
    data[PROJECT_ID]["chats"][1]["provider"] = provider
    _webapp._save_chats(world.ctx, data)
    _webapp._live_turn_create(SESSION_KEY, "m", "b's turn")["chat_id"] = CHAT_B
    world.ctx["running"][SESSION_KEY] = True
    await first.arrives(first.ended("a1"), *first.wakes())
    world.ctx["running"].clear()
    _webapp._live_turn_finish(SESSION_KEY, "done")

    (ack,) = await _send(client, world.ctx, "for b only", CHAT_B)
    resp = await client.post(f"{URL}/chat/steer", json={"text": "b again", "chat_id": CHAT_B},
                             headers=_auth(world.ctx))
    assert ack["type"] == "queued" and (await resp.json())["steered"] is False
    assert first.queries == ["apple"] and [t for _, t in _queued()] == ["for b only", "b again"]
    assert {i["blocked_reason"] for i in await _listed(client, world.ctx)} == {
        f"Waiting for chat «{CHAT_A}» to finish its answer"}
    # chat A itself is heard, with the cockpit's own wake for it in the queue too
    _webapp._chat_queue_enqueue(SESSION_KEY, f"{_webapp._BG_CONTINUE_PREFIX} a1 is done", CHAT_A, PROJECT_ID)
    assert await _send(client, world.ctx, "for a", CHAT_A) == [{"type": "steered"}]
    assert first.queries == ["apple", "for a"]


async def test_no_message_goes_into_an_own_turn_that_compacts(aiohttp_client, world, no_wake):
    client, first = await _busy_a(aiohttp_client, world)
    world.ctx["running"][SESSION_KEY] = True        # so the turn has no buffer of its own to look into
    await first.arrives(first.ended("a1"), *first.wakes(),
                        SystemMessage(subtype="status", data={"status": "compacting"}))
    world.ctx["running"].clear()
    assert (await _send(client, world.ctx, "cherry", CHAT_A))[0]["type"] == "queued"
    assert first.queries == ["apple"]


async def test_a_later_message_does_not_overtake_one_that_was_put_back(aiohttp_client, world, no_wake):
    client, first = await _busy_a(aiohttp_client, world)
    _webapp._chat_queue_enqueue(SESSION_KEY, "one", CHAT_A, PROJECT_ID)
    await first.arrives(first.ended("a1"), *first.wakes())
    assert (await _send(client, world.ctx, "two", CHAT_A))[0]["type"] == "queued"
    assert first.queries == ["apple"] and [t for _, t in _queued()] == ["one", "two"]


async def test_two_waiting_plan_messages_keep_their_order(aiohttp_client, world, no_wake, monkeypatch):
    monkeypatch.setattr(_webapp, "_MUST_WAIT_RETRY_SEC", 0)
    client, first = await _busy_a(aiohttp_client, world)
    _webapp._chat_queue_enqueue(SESSION_KEY, "banana", CHAT_B, PROJECT_ID)
    for text in ("plan one", "plan two"):
        await _send(client, world.ctx, text, CHAT_A, plan_mode=True)
        await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY)
        await _until(lambda: not world.ctx["running"])
    assert _queued() == [(CHAT_A, "plan one"), (CHAT_A, "plan two"), (CHAT_B, "banana")]


async def test_a_task_that_ends_with_the_turn_gets_its_answer_too(aiohttp_client, world, no_wake):
    """The last agent finishes while chat A is still being answered, too late for that answer."""
    client, first = await _busy_a(aiohttp_client, world)
    await _send(client, world.ctx, "banana", CHAT_B)
    world.cli.ending = ["a1"]
    await _say(client, world.ctx, "cherry", CHAT_A)
    assert _webapp._monitors[SESSION_KEY]["a1"]["status"] == "done"
    await asyncio.sleep(0.5)
    assert not first.gone and _queued() == [(CHAT_B, "banana")]
    await first.arrives(*first.wakes(), *first.answers("the agent found X"))
    await _until(lambda: not _queued() and not world.ctx["running"])
    assert first.gone


async def test_a_message_like_the_last_one_is_not_a_double_send(aiohttp_client, world, no_wake):
    """The same words again, right after the CLI has started a turn of its own."""
    client, first = await _busy_a(aiohttp_client, world)
    await first.arrives(first.ended("a1"), *first.wakes())
    assert await _send(client, world.ctx, "apple", CHAT_A) == [{"type": "steered"}]


async def test_an_init_that_no_request_follows_blocks_nobody(aiohttp_client, world, no_wake):
    client, first = await _busy_a(aiohttp_client, world)
    _finish("a1")
    await first.arrives(first.wakes()[0])
    assert not _webapp._cli_taken(SESSION_KEY)
    assert await _say(client, world.ctx, "cherry", CHAT_A) == "heard: apple; cherry"


async def test_a_task_that_starts_no_turn_holds_nobody_for_long(aiohttp_client, world, no_wake, monkeypatch):
    monkeypatch.setattr(_engine, "OWN_TURN_DUE_SEC", 0.2)
    client, first = await _busy_a(aiohttp_client, world)
    await _send(client, world.ctx, "banana", CHAT_B)
    await first.arrives(first.ended("a1"))
    assert _webapp._on_own_turn(world.ctx["live_clients"][SESSION_KEY])
    assert not _webapp._own_turn(SESSION_KEY), "the owning chat is not held back by a mere maybe"
    await _until(lambda: len(world.cli.built) == 2 and not world.ctx["running"])
    assert first.gone and world.cli.built[1].queries == ["banana"]


async def _killed(client, world, first):
    world.ctx["live_clients"][SESSION_KEY].gone = "CLI process exited (code 137)"


async def _new_session(client, world, first):
    resp = await client.post(f"{URL}/session", json={"action": "new"}, headers=_auth(world.ctx))
    assert resp.status == 200, await resp.text()


async def _rewound(client, world, first):
    await _engine._evict_live_client(SESSION_KEY, world.ctx)


@pytest.mark.parametrize("ends", [_killed, _new_session, _rewound])
async def test_work_of_a_client_that_is_gone_holds_nobody(aiohttp_client, world, ends):
    """Its rows read `running` until the sweeper gives them up, 15 to 60 minutes later."""
    client, first = await _busy_a(aiohttp_client, world, "a1", "wf1")
    _webapp._monitor_update(SESSION_KEY, {"id": "wf1", "kind": "workflow", "status": "running"})
    await ends(client, world, first)
    assert await _say(client, world.ctx, "banana", CHAT_B) == "heard: banana"
    assert (await _say(client, world.ctx, "cherry", CHAT_A)).endswith("cherry")
    assert (await _say(client, world.ctx, "damson", CHAT_B)) == "heard: banana; damson"
    assert _webapp._monitors[SESSION_KEY]["a1"]["status"] == "running"


async def test_a_cards_task_is_not_on_the_chats_client(aiohttp_client, world):
    _seed(world.ctx, CHAT_A, CHAT_B)
    client = await aiohttp_client(_app(world.ctx))
    await _say(client, world.ctx, "apple", CHAT_A)
    async for event in _engine.run_engine(project_name="t", cwd=world.cwd, prompt="card", model="opus",
                                          session_key=SESSION_KEY, ctx=world.ctx, ephemeral=True):
        if event["type"] == "text":
            card = world.cli.built[-1]
            for hook in card.options.hooks["PostToolUse"][0].hooks:
                await hook({"tool_name": "Monitor", "tool_input": {"description": "tail log"},
                            "tool_response": {"taskId": "cm1", "persistent": True},
                            "session_id": card.session}, "t9", None)
    world.ctx["running"].clear()
    assert _webapp._monitors[SESSION_KEY]["cm1"]["status"] == "running"
    assert await _say(client, world.ctx, "banana", CHAT_B) == "heard: banana"


async def test_a_resumed_agent_counts_on_the_client_it_was_resumed_on(aiohttp_client, world, no_wake):
    client, first = await _busy_a(aiohttp_client, world)
    _finish("a1")
    await _engine._evict_live_client(SESSION_KEY, world.ctx)
    world.cli.agents = ["a1"]       # a wake, not the operator: that would have dropped the ended row
    _webapp._chat_queue_enqueue(SESSION_KEY, f"{_webapp._BG_CONTINUE_PREFIX} go on", CHAT_A, PROJECT_ID)
    await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY)
    await _until(lambda: len(world.cli.built) == 2 and not world.ctx["running"])
    (ack,) = await _send(client, world.ctx, "cherry", CHAT_B)
    assert ack.get("reason") == f"Waiting for 1 background task of chat «{CHAT_A}»"


async def test_another_session_of_the_same_chat_is_named_as_such(aiohttp_client, world):
    await _busy_a(aiohttp_client, world)
    assert _webapp._live_client_wait(world.ctx, SESSION_KEY, CHAT_A, "sess-old") == (
        "Waiting for 1 background task of this chat's other session")


async def test_other_engines_do_not_wait_for_the_claude_client(aiohttp_client, world, engines, monkeypatch):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    client, first = await _busy_a(aiohttp_client, world)
    data = _webapp._load_chats(world.ctx)
    data[PROJECT_ID]["chats"].append({"id": "cccccc", "name": "codex", "provider": "codex", "model": "gpt"})
    _webapp._save_chats(world.ctx, data)
    assert await _say(client, world.ctx, "banana", "cccccc") == "answer"
    _webapp._chat_queue_enqueue(SESSION_KEY, "cherry", "cccccc", PROJECT_ID)
    assert await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY) is True
    await _until(lambda: len(engines["codex"]) == 2 and not world.ctx["running"])
    assert not first.gone


async def test_a_full_queue_says_so(aiohttp_client, world, monkeypatch):
    client, first = await _busy_a(aiohttp_client, world)
    monkeypatch.setattr(_webapp, "_CHAT_QUEUE_MAX", 1)
    await _send(client, world.ctx, "banana", CHAT_B)
    assert await _send(client, world.ctx, "cherry", CHAT_B) == [{"type": "error", "error": "queue full"}]


async def test_the_same_words_in_two_chats_are_two_messages(aiohttp_client, world):
    client, first = await _busy_a(aiohttp_client, world)
    await _send(client, world.ctx, "continue", CHAT_B)
    world.ctx["running"][SESSION_KEY] = True                # chat A is being answered
    (ack,) = await _send(client, world.ctx, "continue", CHAT_A)
    assert "duplicate" not in ack
    assert _queued() == [(CHAT_B, "continue"), (CHAT_A, "continue")]
    assert (await _send(client, world.ctx, "continue", CHAT_A))[0]["duplicate"] is True


async def test_a_waiting_plan_message_does_not_hold_its_chat(aiohttp_client, world, no_wake, monkeypatch):
    """It waits for the chat's own agents. The wake about one of them came behind it, and every
    message after that: a chat that takes messages and never answers."""
    monkeypatch.setattr(_webapp, "_MUST_WAIT_RETRY_SEC", 0)
    client, first = await _busy_a(aiohttp_client, world, "a1", "a2")
    await _send(client, world.ctx, "plan it", CHAT_A, plan_mode=True)
    await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY)
    await _until(lambda: not world.ctx["running"])
    _webapp._chat_queue_enqueue(SESSION_KEY, "a1 has finished", CHAT_A, PROJECT_ID)
    assert await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY) is True
    await _until(lambda: not world.ctx["running"])
    assert (await _say(client, world.ctx, "are you there?", CHAT_A)).endswith("are you there?")
    assert first.queries == ["apple", "a1 has finished", "are you there?"]
    assert _queued() == [(CHAT_A, "plan it")]


async def test_a_plan_message_does_not_wait_for_a_dead_workflow(aiohttp_client, world, no_wake):
    client, first = await _busy_a(aiohttp_client, world, "wf1")
    _webapp._monitor_update(SESSION_KEY, {"id": "wf1", "kind": "workflow", "status": "running"})
    world.ctx["live_clients"][SESSION_KEY].gone = "CLI process exited (code 137)"
    await _say(client, world.ctx, "after the crash", CHAT_A)
    events = await _send(client, world.ctx, "plan it", CHAT_A, plan_mode=True)
    assert not [e for e in events if e["type"] in ("queued", "error")]
    assert "plan it" in world.cli.built[-1].queries[-1]


@pytest.mark.parametrize("lane", ["queue", "direct"])
async def test_a_refused_turn_keeps_its_handoff_summary(aiohttp_client, world, no_wake, monkeypatch, lane):
    monkeypatch.setattr(_webapp, "_MUST_WAIT_RETRY_SEC", 0)
    client, first = await _busy_a(aiohttp_client, world)
    _finish("a1")
    data = _webapp._load_chats(world.ctx)
    data[PROJECT_ID]["chats"][1]["handoff_pending"] = True
    _webapp._save_chats(world.ctx, data)
    world.ctx["pending_handoff"] = {SESSION_KEY: "SUMMARY-OF-B"}

    async def refs(secrets):        # chat A's work starts again before the engine is asked
        if "a2" not in _webapp._monitors.get(SESSION_KEY, {}):
            _webapp._monitor_update(SESSION_KEY, {"id": "a2", "kind": "agent", "status": "running",
                                                  "chat_id": CHAT_A})
        return {}
    monkeypatch.setattr(_webapp, "_resolve_secret_refs", refs)
    if lane == "queue":
        _webapp._chat_queue_enqueue(SESSION_KEY, "banana", CHAT_B, PROJECT_ID)
        await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY)
    else:
        events = await _send(client, world.ctx, "banana", CHAT_B, msg_id="m1", think_mode="low")
        (ack,) = [e for e in events if e["type"] == "queued"]
        assert ack["item"]["msg_id"] == "m1" and not [e for e in events if e["type"] == "error"]
    await _until(lambda: not world.ctx["running"])
    assert _queued() == [(CHAT_B, "banana")]
    assert world.ctx["pending_handoff"] == {SESSION_KEY: "SUMMARY-OF-B"}
    assert _record(world.ctx, CHAT_B)["handoff_pending"] is True

    _finish("a2")
    await _until(lambda: len(world.cli.built) == 2 and not world.ctx["running"])
    (query,) = world.cli.built[1].queries
    assert "SUMMARY-OF-B" in query and query.endswith("banana")


@pytest.mark.parametrize("lane", ["queue", "direct"])
async def test_a_message_is_not_written_into_a_turn_that_began_meanwhile(
        aiohttp_client, world, no_wake, monkeypatch, lane):
    """The CLI's own turn starts between the cockpit's look and the engine's: its result would end the
    operator's turn with its own tail, and the real answer would come later as a background run."""
    monkeypatch.setattr(_webapp, "_MUST_WAIT_RETRY_SEC", 0)
    client, first = await _busy_a(aiohttp_client, world, "a1", "a2")     # a2 goes on and holds nobody here
    begun: list = []

    async def refs(secrets):
        if not begun:
            begun.append(1)
            await first.arrives(first.ended("a1"), *first.wakes())
        return {}
    monkeypatch.setattr(_webapp, "_resolve_secret_refs", refs)
    if lane == "queue":
        _webapp._chat_queue_enqueue(SESSION_KEY, "cherry", CHAT_A, PROJECT_ID)
        await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY)
    else:
        assert [e["type"] for e in await _send(client, world.ctx, "cherry", CHAT_A)][0] == "queued"
    await _until(lambda: not world.ctx["running"])
    assert _queued() == [(CHAT_A, "cherry")] and first.queries == ["apple"]
    await first.arrives(*first.answers("the agent found X"))
    await _until(lambda: not _queued() and not world.ctx["running"])
    assert first.queries == ["apple", "cherry"] and not first.gone


async def test_an_agent_resumed_after_a_crash_counts_on_the_new_client(aiohttp_client, world, no_wake):
    client, first = await _busy_a(aiohttp_client, world)
    world.ctx["live_clients"][SESSION_KEY].gone = "CLI process exited (code 137)"
    world.cli.agents = ["a1"]       # its row still reads `running`
    await _say(client, world.ctx, "resume it", CHAT_A)
    (ack,) = await _send(client, world.ctx, "banana", CHAT_B)
    assert ack.get("reason") == f"Waiting for 1 background task of chat «{CHAT_A}»"


async def test_an_answer_longer_than_the_grace_does_not_lose_the_agents_result(
        aiohttp_client, world, no_wake, monkeypatch):
    monkeypatch.setattr(_engine, "OWN_TURN_DUE_SEC", 0.6)
    client, first = await _busy_a(aiohttp_client, world)
    await _send(client, world.ctx, "banana", CHAT_B)
    world.cli.ending, world.cli.writes_for = ["a1"], 0.8    # it ends early in a long final answer
    await _say(client, world.ctx, "cherry", CHAT_A)
    await asyncio.sleep(0.03)
    assert await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY) is False
    await first.arrives(*first.wakes())
    assert not first.gone


async def test_a_task_the_answer_has_taken_in_holds_nobody(aiohttp_client, world, no_wake):
    client, first = await _busy_a(aiohttp_client, world)
    await _send(client, world.ctx, "banana", CHAT_B)
    world.cli.ending, world.cli.asks_again = ["a1"], True
    await _say(client, world.ctx, "cherry", CHAT_A)
    await _until(lambda: len(world.cli.built) == 2 and not world.ctx["running"], 2)
    assert first.gone and world.cli.built[1].queries == ["banana"]


async def test_a_stream_that_ends_inside_an_own_turn_leaves_nobody_busy(aiohttp_client, world, no_wake, monkeypatch):
    client, first = await _busy_a(aiohttp_client, world)
    entry = world.ctx["live_clients"][SESSION_KEY]
    await _engine._stop_drain(entry)

    async def ends():
        for message in (first.ended("a1"), *first.wakes(), first.answers("half")[0]):
            yield message
    monkeypatch.setattr(first, "receive_messages", ends)
    _engine._start_drain(entry, world.ctx)
    await _until(entry.drain_task.done)
    assert not _webapp._cli_taken(SESSION_KEY)


@pytest.mark.parametrize("path, body", [("rotate", {"handoff": False}), ("session", {"action": "new"}),
                                        ("rewind-conversation", {"message_uuid": "u2"})])
async def test_a_reset_does_not_cut_the_answer_the_cli_is_on(aiohttp_client, world, no_wake, path, body):
    client, first = await _busy_a(aiohttp_client, world)
    await first.arrives(first.ended("a1"), *first.wakes())
    resp = await client.post(f"{URL}/{path}", json=body, headers=_auth(world.ctx))
    assert resp.status == 409 and "press Stop first" in (await resp.json())["error"]
    assert not first.gone
    data = _webapp._load_chats(world.ctx)       # another chat's reset is not its business
    data[PROJECT_ID]["active"] = CHAT_B
    _webapp._save_chats(world.ctx, data)
    if path == "rotate":
        resp = await client.post(f"{URL}/{path}", json={**body, "chat_id": CHAT_B}, headers=_auth(world.ctx))
        assert resp.status == 200 and not first.gone
        resp = await client.post(f"{URL}/{path}", json={**body, "chat_id": CHAT_A, "force": True},
                                 headers=_auth(world.ctx))
        assert resp.status == 200 and first.gone


async def test_a_chats_messages_keep_their_order(aiohttp_client, world, no_wake):
    client, first = await _busy_a(aiohttp_client, world)
    await _send(client, world.ctx, "one", CHAT_B)
    _finish("a1")
    (ack,) = await _send(client, world.ctx, "two", CHAT_B)  # "one" goes in a moment
    assert ack["type"] == "queued" and "reason" not in ack
    await _until(lambda: len(world.cli.built) == 2 and len(world.cli.built[1].queries) == 2)
    assert world.cli.built[1].queries == ["one", "two"]


@pytest.mark.parametrize("why", ["another chat's agent started meanwhile", "a plan turn, own agents alive"])
async def test_a_turn_the_client_cannot_take_goes_back_to_the_queue(aiohttp_client, world, no_wake, monkeypatch, why):
    pushed: list = []
    monkeypatch.setattr(_webapp, "_awaiting", {})
    monkeypatch.setattr(_webapp, "_MUST_WAIT_RETRY_SEC", 0)
    real = _webapp._bus_publish
    monkeypatch.setattr(_webapp, "_bus_publish",
                        lambda sk, ev, persist=True: (pushed.append(ev), real(sk, ev, persist=persist))[1])
    client, first = await _busy_a(aiohttp_client, world)
    if why.startswith("a plan"):
        task, chat, text = "a1", CHAT_A, "plan it"
        (ack,) = await _send(client, world.ctx, text, chat, plan_mode=True)
        assert ack["type"] == "queued"
    else:
        task, chat, text = "a2", CHAT_B, "banana"
        _finish("a1")
        _webapp._chat_queue_enqueue(SESSION_KEY, text, chat, PROJECT_ID)

        async def refs(secrets):    # after the queue let it go, before the engine is asked
            if task not in _webapp._monitors[SESSION_KEY]:
                _webapp._monitor_update(SESSION_KEY, {"id": task, "kind": "agent", "status": "running",
                                                      "chat_id": CHAT_A})
            return {}
        monkeypatch.setattr(_webapp, "_resolve_secret_refs", refs)

    assert await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY) is True
    await _until(lambda: not world.ctx["running"])
    assert _queued() == [(chat, text)] and first.queries == ["apple"] and not first.gone
    assert [e.get("outcome") for e in pushed if e.get("kind") == "run_end"][-1] == "requeued"
    assert not [e for e in pushed if e.get("type") == "error"] and not _webapp._awaiting
    assert (await _listed(client, world.ctx))[0]["blocked_reason"].startswith("Waiting for 1 background task")
    assert await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY) is False, "tried again for nothing"

    _finish(task)
    await _until(lambda: not _queued() and not world.ctx["running"])
    assert text in world.cli.built[-1].queries[-1]


async def test_a_monitor_that_speaks_is_alive_and_one_given_up_is_named(aiohttp_client, world, no_wake, monkeypatch):
    notices: list = []
    client, first = await _busy_a(aiohttp_client, world)
    _finish("a1")
    _webapp._monitor_update(SESSION_KEY, {"id": "m1", "kind": "monitor", "status": "running",
                                          "label": "deploy log", "chat_id": CHAT_A})
    row = _webapp._monitors[SESSION_KEY]["m1"]
    row["ts"] -= 3500
    await first.arrives(*first.wakes(), *first.answers("a line of the log"))
    _webapp._sweep_stale_monitors(time.time() + 3000)
    assert row["status"] == "running", "its event was a sign of life"

    monkeypatch.setattr(_webapp, "_bus_publish", lambda sk, ev, persist=True: notices.append((sk, ev)))
    await _send(client, world.ctx, "banana", CHAT_B)
    _webapp._sweep_stale_monitors(time.time() + 3601)

    def told():
        return [e["text"] for sk, e in notices if sk == "__notify__" and "stopped in" in e.get("text", "")]
    await _until(told)
    (text,) = told()
    assert first.gone
    assert "deploy log (no sign of life)" in text and f"«{CHAT_A}»" in text


async def test_a_completion_is_found_in_the_transcript_of_the_chat_it_belongs_to(aiohttp_client, world):
    client, first = await _busy_a(aiohttp_client, world)
    data = _webapp._load_chats(world.ctx)
    data[PROJECT_ID]["active"] = CHAT_B
    data[PROJECT_ID]["chats"][1]["session_id"] = "sess-b"
    _webapp._save_chats(world.ctx, data)
    with open(world.cli.dir / f"{first.session}.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "queue-operation", "content": (
            "<task-notification><task-id>a1</task-id><status>completed</status></task-notification>")}) + "\n")
    _webapp._reconcile_monitors_from_transcript(world.ctx, SESSION_KEY, PROJECT_ID)
    assert _webapp._monitors[SESSION_KEY]["a1"]["status"] == "done"


async def test_a_wake_for_a_waiting_chat_waits_too(aiohttp_client, world):
    client, first = await _busy_a(aiohttp_client, world)
    for n in ("b1", "b2"):      # chat B's work, finished while A has the client
        _webapp._schedule_completion_wake(SESSION_KEY, {
            "id": n, "kind": "agent", "status": "done", "label": f"work {n}", "chat_id": CHAT_B,
            "ts": time.time()})
        await asyncio.sleep(0.1)
    for _ in range(3):
        assert await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY) is False
    ((chat, text),) = _queued()
    assert chat == CHAT_B and "work b1" in text and "work b2" in text
    assert _webapp._bg_continue_count[SESSION_KEY] == 1
    assert not _webapp._completion_wake_pending and world.cli.built == [first]


@pytest.mark.parametrize("busy_with", ["its agents", "its own turn"])
async def test_the_engine_refuses_rather_than_run_beside_or_inside_another_chat(
        aiohttp_client, world, no_wake, busy_with):
    client, first = await _busy_a(aiohttp_client, world)
    if busy_with == "its own turn":
        await first.arrives(first.ended("a1"), *first.wakes())
    world.ctx["running"][SESSION_KEY] = True        # the caller's reservation
    events = [e async for e in _engine.run_engine(
        project_name="t", cwd=world.cwd, prompt="banana", session_key=SESSION_KEY, model="opus",
        ctx=world.ctx, chat_id=CHAT_B)]
    assert [e["type"] for e in events] == ["error"]
    assert isinstance(events[0]["exc"], _engine.TurnMustWait)
    assert "working for another chat" in str(events[0]["exc"])
    assert world.cli.built == [first] and not first.gone and first.queries == ["apple"]
    assert not world.ctx["running"]


@pytest.mark.parametrize("busy_with", ["agents of another chat", "its own turn", "nothing"])
async def test_a_deferred_run_waits_for_the_client_as_well(aiohttp_client, world, no_wake, monkeypatch, busy_with):
    client, first = await _busy_a(aiohttp_client, world)
    resume = "sess-of-b"
    if busy_with != "agents of another chat":
        _finish("a1")
        resume = _record(world.ctx, CHAT_A)["session_id"]
    if busy_with == "its own turn":
        await first.arrives(*first.wakes())
    monkeypatch.setattr(_webapp, "_DEFERRED_FILE", world.ctx["DATA"] / "deferred.json")
    _webapp._save_deferred([{
        "id": "d1", "status": "pending", "session_key": SESSION_KEY, "prompt": "later",
        "resume_session_id": resume, "fire_at": _webapp._unix_to_iso(time.time() - 60), "attempts": 0}])
    monkeypatch.setattr(_webapp, "_execute_deferred", AsyncMock())
    calls: list = []

    async def one_pass(_sec):       # the start-up delay, one look at the records, then out
        calls.append(_sec)
        if len(calls) > 1:
            raise asyncio.CancelledError
    with monkeypatch.context() as patch, pytest.raises(asyncio.CancelledError):
        patch.setattr(asyncio, "sleep", one_pass)
        await _webapp._deferred_loop(world.ctx)
    (record,) = _webapp._load_deferred()
    assert (record["status"], record["attempts"]) == ("fired" if busy_with == "nothing" else "pending", 0)


async def test_a_finished_task_wakes_the_chat_that_started_it(aiohttp_client, world):
    client, first = await _busy_a(aiohttp_client, world)
    data = _webapp._load_chats(world.ctx)
    data[PROJECT_ID]["active"] = CHAT_B                    # the operator is on the other tab
    _webapp._save_chats(world.ctx, data)

    _finish("a1")
    await _settle(world.ctx)

    wake = world.cli.queries(first.session)[1:]
    assert len(wake) == 1 and wake[0].startswith(_webapp._BG_CONTINUE_PREFIX) and "work a1" in wake[0]


# ═════════════════════════ background shells of the other chat ═════════════════════════


async def test_a_shell_of_the_replaced_client_is_stopped_and_said_so(aiohttp_client, world, monkeypatch):
    notices: list = []
    monkeypatch.setattr(_webapp, "_bus_publish",
                        lambda sk, ev, persist=True: notices.append((sk, ev)))
    _seed(world.ctx, CHAT_A, CHAT_B)
    client = await aiohttp_client(_app(world.ctx))
    await _say(client, world.ctx, "apple", CHAT_A)
    for mid, command, chat in (("sh1", "npm run dev", CHAT_A), ("sh2", "sleep 99", None)):
        _webapp._monitor_update(SESSION_KEY, _engine._owned(_engine._monitor_delta(
            "Bash", {"run_in_background": True, "command": command}, {"backgroundTaskId": mid}, None),
            chat, None))
    await _say(client, world.ctx, "banana", CHAT_B)

    assert world.cli.built[0].gone
    rows = _webapp._monitors[SESSION_KEY]
    assert [rows[i]["status"] for i in ("sh1", "sh2")] == ["stopped", "stopped"]
    texts = [e["text"] for sk, e in notices if sk == "__notify__"]
    assert any("npm run dev" in t and f"«{CHAT_A}»" in t and f"«{CHAT_B}»" in t for t in texts), texts
    assert not _webapp._completion_wake_pending


async def test_a_wake_for_a_deleted_chat_goes_nowhere_and_says_so(aiohttp_client, world, monkeypatch):
    said: list = []
    monkeypatch.setattr(_webapp, "_notify_wake_suppressed", lambda sk, labels, why: said.append(why))
    _seed(world.ctx, CHAT_A, CHAT_B)
    client = await aiohttp_client(_app(world.ctx))
    world.cli.agents = ["a1"]
    await _say(client, world.ctx, "apple", CHAT_A)
    _seed(world.ctx, CHAT_B)                               # chat A is deleted

    _finish("a1")
    await _settle(world.ctx)

    assert said and "deleted" in said[0]
    assert [p for told in world.cli.told.values() for p in told] == ["apple"]


@pytest.mark.parametrize("known", [True, False])
async def test_stop_agents_asks_the_chat_that_started_them(aiohttp_client, world, known):
    _seed(world.ctx, CHAT_A, CHAT_B)
    client = await aiohttp_client(_app(world.ctx))
    world.cli.agents = ["a1"]
    await _say(client, world.ctx, "apple", CHAT_A)
    data = _webapp._load_chats(world.ctx)
    data[PROJECT_ID]["active"] = CHAT_B
    _webapp._save_chats(world.ctx, data)
    if not known:       # it goes to the client's chat: the active one could wait for this very task
        _webapp._monitors[SESSION_KEY]["a1"]["chat_id"] = None

    resp = await client.post(f"{URL}/agents/stop", headers=_auth(world.ctx))
    assert resp.status == 200
    await _settle(world.ctx)

    session_a = _record(world.ctx, CHAT_A)["session_id"]
    assert [p.split()[0] for p in world.cli.told[session_a][1:]] == [_webapp._AGENT_STOP_PREFIX]


# ═════════════════════════ one chat ═════════════════════════


async def test_one_chat_keeps_one_client(aiohttp_client, world):
    """No extra reconnect for a project with a single chat: a first turn that ended before its
    session id was written back, more turns, a /compact and a background wake."""
    _seed(world.ctx, CHAT_A)
    client = await aiohttp_client(_app(world.ctx))
    world.cli.no_result = 1
    assert await _say(client, world.ctx, "stopped early", CHAT_A) == ""
    assert not _record(world.ctx, CHAT_A).get("session_id")

    await _say(client, world.ctx, "apple", CHAT_A)
    world.cli.agents = ["a1"]
    await _say(client, world.ctx, "banana", CHAT_A)
    _finish("a1")
    await _settle(world.ctx)
    await _say(client, world.ctx, "/compact", CHAT_A)
    assert await _say(client, world.ctx, "cherry", CHAT_A)

    assert len(world.cli.built) == 1, [c.session for c in world.cli.built]
    (only,) = world.cli.built
    assert len(only.queries) == 6     # five sends and the wake


# ═════════════════════════ the engine's own rule ═════════════════════════


async def _turn(world, prompt, chat_id=None, resume=None):
    async for _ in _engine.run_engine(
            project_name="t", cwd=world.cwd, prompt=prompt, session_key=SESSION_KEY, model="opus",
            resume_session_id=resume, ctx=world.ctx, chat_id=chat_id):
        pass


async def test_the_same_chat_on_another_session_gets_a_new_client(world):
    await _turn(world, "apple", CHAT_A)
    for name in ("sess-x",):
        world.cli.record(name, "an older conversation")
    await _turn(world, "banana", CHAT_A, resume="sess-x")
    assert [c.session for c in world.cli.built] == ["sess-1", "sess-x"]
    assert world.cli.told["sess-x"] == ["an older conversation", "banana"]


@pytest.mark.parametrize("second", [
    {"chat_id": None, "resume": None}, {"chat_id": CHAT_A, "resume": None},
    {"chat_id": None, "resume": "sess-1"},
], ids=["nothing known", "same chat, id not written back", "no chat, same session"])
async def test_unknown_ids_reuse_the_client(world, second):
    await _turn(world, "apple", CHAT_A)
    await _turn(world, "banana", **second)
    await _turn(world, "cherry", CHAT_A, resume="sess-1")
    assert len(world.cli.built) == 1


# ═════════════════════════ who else takes the client for theirs ═════════════════════════


async def test_a_message_without_a_chat_is_not_steered_past_the_clients_owner(world):
    live = SimpleNamespace(query=AsyncMock(), interrupt=AsyncMock())
    world.ctx["running"][SESSION_KEY] = live
    world.ctx["live_clients"][SESSION_KEY] = SimpleNamespace(client=live, chat_id=CHAT_A)
    _webapp._live_turn_create(SESSION_KEY, "opus", "a deferred run")      # a turn with no chat
    assert await _webapp._try_steer_mid_turn(world.ctx, SESSION_KEY, "for B", CHAT_B) is False
    live.query.assert_not_awaited()
    world.ctx["live_clients"].clear()


async def test_resetting_the_active_chat_keeps_the_client_of_another_chat(aiohttp_client, world):
    _seed(world.ctx, CHAT_A, CHAT_B, active=CHAT_B)
    client = await aiohttp_client(_app(world.ctx))
    await _say(client, world.ctx, "banana", CHAT_B)
    await _say(client, world.ctx, "apple", CHAT_A)
    world.ctx["pending_handoff"] = {}
    resp = await client.post(f"{URL}/rotate", json={"chat_id": CHAT_B}, headers=_auth(world.ctx))
    assert (await resp.json())["reset"] is True
    assert not world.cli.built[-1].gone
    assert await _say(client, world.ctx, "banana again", CHAT_B) == "heard: banana again"


# ═════════════════════════ a chat that is gone ═════════════════════════


async def test_a_send_to_a_chat_that_no_longer_exists_runs_nowhere(aiohttp_client, world):
    _seed(world.ctx, CHAT_A)
    world.ctx["sessions"][SESSION_KEY] = "sess-of-chat-a"
    client = await aiohttp_client(_app(world.ctx))
    resp = await client.post(f"{URL}/chat", json={"prompt": "hi", "chat_id": CHAT_B},
                             headers=_auth(world.ctx))
    assert resp.status == 404 and "no longer exists" in (await resp.json())["error"]
    assert not world.cli.built and not world.ctx["running"]
    assert _webapp._chat_queue_get(SESSION_KEY) == []
    assert world.ctx["sessions"][SESSION_KEY] == "sess-of-chat-a"


async def test_a_chat_deleted_while_its_message_is_accepted_runs_nowhere(
        aiohttp_client, world, monkeypatch):
    _seed(world.ctx, CHAT_A, CHAT_B)
    world.ctx["sessions"][SESSION_KEY] = "sess-of-chat-a"
    real = _webapp._resolve_run_backend

    async def delete_meanwhile(*args, **kwargs):
        _seed(world.ctx, CHAT_A)
        return await real(*args, **kwargs)

    monkeypatch.setattr(_webapp, "_resolve_run_backend", delete_meanwhile)
    client = await aiohttp_client(_app(world.ctx))
    resp = await client.post(f"{URL}/chat", json={"prompt": "hi", "chat_id": CHAT_B},
                             headers=_auth(world.ctx))
    events = await _sse_events(resp)
    assert [e.get("code") for e in events if e.get("type") == "error"] == ["chat_not_found"]
    assert not world.cli.built


async def test_a_new_session_from_the_selector_keeps_the_client_of_another_chat(aiohttp_client, world):
    _seed(world.ctx, CHAT_A, CHAT_B, active=CHAT_B)
    app = _app(world.ctx)
    app.router.add_post("/api/projects/{id}/session", _webapp.api_project_set_session)
    client = await aiohttp_client(app)
    await _say(client, world.ctx, "banana", CHAT_B)
    await _say(client, world.ctx, "apple", CHAT_A)
    resp = await client.post(f"{URL}/session", json={"action": "new"}, headers=_auth(world.ctx))
    assert resp.status == 200, await resp.text()
    assert not world.cli.built[-1].gone


async def test_resetting_an_adapter_chat_keeps_the_claude_chats_tasks(aiohttp_client, world):
    """The monitors are the live client's work; wiping them would also unpin that client."""
    _seed(world.ctx, CHAT_A)
    client = await aiohttp_client(_app(world.ctx))
    world.cli.agents = ["a1"]
    await _say(client, world.ctx, "apple", CHAT_A)
    data = _webapp._load_chats(world.ctx)
    data[PROJECT_ID]["chats"].append({"id": CHAT_B, "name": "x", "provider": "codex", "model": None,
                                      "codex_thread_id": "thread-12345678"})
    data[PROJECT_ID]["active"] = CHAT_B
    _webapp._save_chats(world.ctx, data)
    resp = await client.post(f"{URL}/rotate", json={"chat_id": CHAT_B}, headers=_auth(world.ctx))
    assert (await resp.json())["reset"] is True
    assert _webapp._monitors[SESSION_KEY]["a1"]["status"] == "running"
    assert not world.cli.built[0].gone


async def test_a_hooks_task_belongs_to_the_chat_of_its_session(world, monkeypatch):
    """A sub-agent's tool call can start a task while another chat's turn is running."""
    _seed(world.ctx, CHAT_A, CHAT_B)
    data = _webapp._load_chats(world.ctx)
    data[PROJECT_ID]["chats"][0]["session_id"] = "sess-a"
    _webapp._save_chats(world.ctx, data)
    world.ctx["running"][SESSION_KEY] = True
    _webapp._live_turn_create(SESSION_KEY, "opus", "chat B's turn")["chat_id"] = CHAT_B
    monkeypatch.setattr(_engine, "_monitor_delta",
                        lambda *a, **k: {"id": "sh1", "kind": "monitor", "status": "running"})
    hook = _engine._make_post_tool_use_hook("t", SESSION_KEY)
    await hook({"tool_name": "Monitor", "tool_input": {}, "tool_response": "", "session_id": "sess-a"},
               "tool-1", None)
    assert _webapp._monitors[SESSION_KEY]["sh1"]["chat_id"] == CHAT_A
    world.ctx["running"].clear()


# ═════════════════════════ what each chat was told ═════════════════════════


def _board(world, *cards):
    rows = "".join(f"- [ ] {text} <!-- id=aaaa0{i} -->\n" for i, text in enumerate(cards))
    path = Path(world.cwd)
    path.mkdir(parents=True, exist_ok=True)
    (path / "TASKS.md").write_text(f"# Tasks\n\n## Backlog\n{rows}\n## In Progress\n\n## Done\n")


async def test_each_chat_hears_of_a_new_card(world):
    _board(world, "first card")
    await _turn(world, "a1", CHAT_A)
    await _turn(world, "b1", CHAT_B)
    session_a, session_b = (c.session for c in world.cli.built)
    _board(world, "first card", "second card")
    await _turn(world, "a2", CHAT_A, resume=session_a)
    await _turn(world, "b2", CHAT_B, resume=session_b)
    told = [c.context[-1] for c in world.cli.built[-2:]]
    assert all("second card" in text for text in told), told
    await _turn(world, "b3", CHAT_B, resume=session_b)
    assert world.cli.built[-1].context[-1] == "", "told once"
    _engine.reset_turn_context(SESSION_KEY)
    assert not _engine._board_told


async def test_a_client_connected_without_a_chat_still_hands_over_the_context(world):
    _board(world, "first card")
    await _turn(world, "deferred")                       # no chat: the hook is bound now
    _board(world, "first card", "second card")
    await _turn(world, "a1", CHAT_A, resume="sess-1")
    assert len(world.cli.built) == 1 and "second card" in world.cli.built[0].context[-1]


# ═════════════════════════ ids, run ids, the handoff card ═════════════════════════


async def test_the_run_start_of_a_queued_message_names_it(aiohttp_client, world):
    _seed(world.ctx, CHAT_A)
    client = await aiohttp_client(_app(world.ctx))
    world.ctx["running"][SESSION_KEY] = True
    await _send(client, world.ctx, "apple", CHAT_A, msg_id="m-1")
    world.ctx["running"].clear()
    await _webapp._chat_queue_drain_one(world.ctx, SESSION_KEY)
    await _settle(world.ctx)
    (start,) = [e for e in _webapp._live_turns[SESSION_KEY]["events"] if e.get("kind") == "run_start"]
    assert start["msg_id"] == "m-1"
    await _send(client, world.ctx, "banana", CHAT_A, msg_id="m-2")
    (start,) = [e for e in _webapp._live_turns[SESSION_KEY]["events"] if e.get("kind") == "run_start"]
    assert start["msg_id"] == "m-2"


@pytest.mark.parametrize("operator_turn", [True, False])
async def test_a_background_run_takes_the_run_id_only_while_nobody_else_runs(
        fake_ctx, monkeypatch, operator_turn):
    rows: list = []
    monkeypatch.setattr(_webapp, "_WEBAPP_CTX", fake_ctx)
    monkeypatch.setattr(_webapp, "_timeline_append", lambda sk, ev: rows.append(ev))
    monkeypatch.setattr(_webapp, "_bg_run_ids", {})
    _engine.set_current_run(SESSION_KEY, "operators-run")
    if operator_turn:
        fake_ctx["running"][SESSION_KEY] = True
    _webapp._bg_run_event(SESSION_KEY, "start")
    background = _webapp._bg_run_ids[SESSION_KEY]
    _webapp._bg_run_event(SESSION_KEY, "text", "woke")
    assert _engine.current_run(SESSION_KEY) == ("operators-run" if operator_turn else background)
    assert [r["run_id"] for r in rows if r.get("kind") == "text"] == [background]
    _webapp._bg_run_event(SESSION_KEY, "end")


async def test_live_says_whose_handoff_summary_waits(aiohttp_client, world):
    _seed(world.ctx, CHAT_A, CHAT_B)
    data = _webapp._load_chats(world.ctx)
    data[PROJECT_ID]["chats"][0]["handoff_pending"] = True
    _webapp._save_chats(world.ctx, data)
    world.ctx["pending_handoff"] = {SESSION_KEY: "SUMMARY OF A"}
    client = await aiohttp_client(_app(world.ctx))

    async def live():
        return await (await client.get(f"{URL}/live", headers=_auth(world.ctx))).json()

    for turn in (False, True):
        if turn:
            _webapp._live_turn_create(SESSION_KEY, "opus", "x")
        body = await live()
        assert (body["pending_handoff"], body["pending_handoff_chat_id"]) == ("SUMMARY OF A", CHAT_A)
