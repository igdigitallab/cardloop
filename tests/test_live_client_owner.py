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
        client = _Client(self, getattr(options, "resume", None))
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
    def __init__(self, cli, resume):
        self.cli = cli
        self.session = resume or f"sess-{len(cli.built) + 1}"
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
                        ("_bg_run_cb", _webapp._bg_run_event)):
        monkeypatch.setattr(_engine, name, value)
    for name in ("_monitors", "_live_chat", "_last_turn_options", "_bg_run_ids", "_bg_run_chat",
                 "_bg_continue_count", "_completion_wake_pending"):
        monkeypatch.setattr(_webapp, name, {})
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


async def test_another_chats_sub_agents_keep_their_client(aiohttp_client, world):
    _seed(world.ctx, CHAT_A, CHAT_B)
    client = await aiohttp_client(_app(world.ctx))
    world.cli.agents = ["a1"]
    await _say(client, world.ctx, "apple", CHAT_A)
    (first,) = world.cli.built

    assert await _say(client, world.ctx, "banana", CHAT_B) == "heard: banana"
    assert not first.gone, "the client running the sub-agent was disconnected"
    assert world.ctx["live_clients"][SESSION_KEY].client is first
    assert first.queries == ["apple"]
    assert _webapp._live_chat[SESSION_KEY] == (PROJECT_ID, CHAT_A), "the client is still chat A's"
    assert _webapp._monitors[SESSION_KEY]["a1"]["status"] == "running"

    assert await _say(client, world.ctx, "cherry", CHAT_A) == "heard: apple; cherry"
    assert len(world.cli.built) == 2, "chat A goes on with the client it had"


async def test_a_finished_task_wakes_the_chat_that_started_it(aiohttp_client, world):
    _seed(world.ctx, CHAT_A, CHAT_B)
    client = await aiohttp_client(_app(world.ctx))
    world.cli.agents = ["a1"]
    await _say(client, world.ctx, "apple", CHAT_A)
    await _say(client, world.ctx, "banana", CHAT_B)
    data = _webapp._load_chats(world.ctx)
    data[PROJECT_ID]["active"] = CHAT_B                    # the operator is on the other tab
    _webapp._save_chats(world.ctx, data)
    session_a = _record(world.ctx, CHAT_A)["session_id"]
    session_b = _record(world.ctx, CHAT_B)["session_id"]

    _finish("a1")
    await _settle(world.ctx)

    wake = world.cli.queries(session_a)[1:]
    assert len(wake) == 1 and wake[0].startswith(_webapp._BG_CONTINUE_PREFIX) and "work a1" in wake[0]
    assert world.cli.queries(session_b) == ["banana"], "chat B was told about chat A's work"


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


async def test_the_drain_does_not_drop_agents_of_a_fresh_client(world):
    """`background_tasks_changed` lists only the live client's own tasks."""
    await _turn(world, "apple", CHAT_A)
    world.cli.agents = ["wf0"]          # a workflow keeps the client pinned
    await _turn(world, "more", CHAT_A)
    _webapp._monitor_update(SESSION_KEY, {"id": "wf0", "kind": "workflow", "status": "running"})
    world.cli.agents = ["b1"]
    await _turn(world, "banana", CHAT_B)
    assert len(world.cli.built) == 2
    _webapp._monitors[SESSION_KEY]["b1"].update(status="running", started=0)
    listing = SystemMessage(subtype="background_tasks_changed", data={"tasks": []})
    assert [d["id"] for d in _engine._gone_agent_deltas(SESSION_KEY, listing)] == []
    _webapp._monitors.clear()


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
