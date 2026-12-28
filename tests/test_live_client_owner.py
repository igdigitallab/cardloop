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
    AssistantMessage, ResultMessage, SystemMessage, TaskStartedMessage, TextBlock,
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
        self.no_result = 0          # turns that end before the CLI says which session they were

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
        if self.cli.no_result:
            self.cli.no_result -= 1
            return
        heard = "; ".join(self.cli.told[self.session])
        yield AssistantMessage(content=[TextBlock(text=f"heard: {heard}")], model="claude-opus-5-5",
                               usage={"input_tokens": 1000}, parent_tool_use_id=None)
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                            num_turns=1, session_id=self.session)

    async def receive_messages(self):
        await asyncio.Event().wait()    # nothing arrives between turns
        yield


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
    app.router.add_post("/api/projects/{id}/agents/stop", _webapp.api_project_agents_stop)
    app.router.add_get("/api/projects/{id}/chat/queue", _webapp.api_chat_queue_list)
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


async def test_the_engine_refuses_rather_than_run_beside_or_inside_another_chat(aiohttp_client, world):
    client, first = await _busy_a(aiohttp_client, world)
    events = [e async for e in _engine.run_engine(
        project_name="t", cwd=world.cwd, prompt="banana", session_key=SESSION_KEY, model="opus",
        ctx=world.ctx, chat_id=CHAT_B)]
    assert [e["type"] for e in events] == ["error"]
    assert "background tasks of another chat" in str(events[0]["exc"])
    assert world.cli.built == [first] and not first.gone and first.queries == ["apple"]
    assert not world.ctx["running"]


async def test_a_deferred_run_waits_for_the_client_as_well(aiohttp_client, world):
    await _busy_a(aiohttp_client, world)
    other = {"session_key": SESSION_KEY, "resume_session_id": "sess-of-b"}
    assert _webapp._deferred_wait(world.ctx, other)
    own = {"session_key": SESSION_KEY, "resume_session_id": _record(world.ctx, CHAT_A)["session_id"]}
    assert not _webapp._deferred_wait(world.ctx, own)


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


async def test_stop_agents_asks_the_chat_that_started_them(aiohttp_client, world):
    _seed(world.ctx, CHAT_A, CHAT_B)
    client = await aiohttp_client(_app(world.ctx))
    world.cli.agents = ["a1"]
    await _say(client, world.ctx, "apple", CHAT_A)
    data = _webapp._load_chats(world.ctx)
    data[PROJECT_ID]["active"] = CHAT_B
    _webapp._save_chats(world.ctx, data)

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
