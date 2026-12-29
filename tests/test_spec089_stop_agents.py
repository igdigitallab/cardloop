"""
Tests for spec-089 §1: POST /api/projects/{id}/agents/stop ("⏹ Stop agents").

The endpoint flips every running agent/workflow monitor row to 'stopping', then stops the
tasks by the most direct route there is: the SDK's stop_task control request on the session's
live client (no model turn involved), and — for ids that route cannot take, or when the client
has no such method — the older synthetic TaskStop instruction, steered into the in-flight turn
or enqueued+drained like the auto-continue wake-up. A 60s follow-up resolves any row the CLI
never confirms, without waking the orchestrator (a stop is not a completion).

Covers:
- a live client with stop_task -> every id goes through it, via "sdk", nothing is queued or
  steered; an id it refuses falls back to the instruction ("sdk+queue"), and only that id
- no running rows -> {"ok": true, "stopped": [], "via": "none"} (second click is a no-op)
- a running turn on the live client -> rows flip to 'stopping', the steer receives the ids
  and the _AGENT_STOP_PREFIX text
- no running turn -> the instruction is enqueued (_AGENT_STOP_PREFIX-prefixed) and
  _chat_queue_drain_one is awaited
- the instruction id list is bounded to 40 in the text, but every row is still flipped/returned
- _display_prompt hides a _AGENT_STOP_PREFIX prompt whole (never a human bubble)
- _agents_stop_followup resolves a leftover 'stopping' row to 'stopped' with NO 'stale' flag
- _sweep_stale_monitors leaves a fresh 'stopping' row alone (but still catches one gone stale)
- _monitor_update: stopping -> done schedules a completion wake; stopping -> stopped does not

And POST /api/projects/{id}/monitors/{mid}/stop, the × of one running row: stop_task on the
running client, else the live one; a refused shell ends 'stopped' without a model turn, a refused
agent goes the instruction route, no answer puts the row back (504).
"""
import asyncio
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import webapp as _webapp
from webapp import _derive_token


# ─────────────────────────── Fakes ────────────────────────────────────────────


class _FakeClient:
    """Stands in for a connected ClaudeSDKClient: records query() calls."""

    def __init__(self):
        self.queries: list = []

    async def query(self, prompt, session_id="default"):
        self.queries.append(prompt)


class _FakeEntry:
    """Stands in for engine._LiveEntry — only .client is read by the steer guard."""

    def __init__(self, client):
        self.client = client


def _row(mid: str, kind: str = "agent", status: str = "running") -> dict:
    return {"id": mid, "kind": kind, "label": mid, "status": status,
            "started": 0.0, "ts": 0.0, "tail": "", "agent": None}


# ─────────────────────────── Fixtures ─────────────────────────────────────────


@pytest.fixture(autouse=True)
def reset_state(tmp_path, monkeypatch):
    """Isolate the chat queue / live turns / monitor registry between tests, and silence the
    side-effect hooks _monitor_update fans out to (mirrors quiet_registry in
    tests/test_spec088_p1_agent_rows.py + reset_state in tests/test_chat_steer.py)."""
    old_file = _webapp._CHAT_QUEUE_FILE
    old_queue = dict(_webapp._CHAT_QUEUE)
    old_turns = dict(_webapp._live_turns)
    old_monitors = dict(_webapp._monitors)
    _webapp._CHAT_QUEUE.clear()
    _webapp._CHAT_QUEUE_FILE = tmp_path / "chat-queue.json"
    _webapp._live_turns.clear()
    _webapp._monitors.clear()
    monkeypatch.setattr(_webapp, "_bus_publish", lambda *a, **k: None)
    monkeypatch.setattr(_webapp, "_crash_state_mark_dirty", lambda: None)
    monkeypatch.setattr(_webapp, "_schedule_completion_wake", lambda *a, **k: None)
    monkeypatch.setattr(_webapp, "_timeline_append", lambda sk, ev: None)
    yield
    _webapp._CHAT_QUEUE.clear()
    _webapp._CHAT_QUEUE.update(old_queue)
    _webapp._CHAT_QUEUE_FILE = old_file
    _webapp._live_turns.clear()
    _webapp._live_turns.update(old_turns)
    _webapp._monitors.clear()
    _webapp._monitors.update(old_monitors)


@pytest.fixture
def fake_ctx(tmp_path):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    (tmp_path / "myproject").mkdir(exist_ok=True)
    ctx = {
        "topics": {
            "1001:42": {
                "project": "myproject",
                "cwd": str(tmp_path / "myproject"),
                "model": "sonnet",
            }
        },
        "sessions": {},
        "running": {},
        "live_clients": {},
        "password": "testpass",
        "DATA": data,
        "HERE": ROOT,
        "VAULT_PROJECTS": None,
        "DEFAULT_MODEL": "sonnet",
        "save_sessions": lambda: None,
        "save_topics": lambda: None,
        "run_engine": None,
        "ptb_app": None,
        "rate_limits": {},
    }
    ctx["_auth_token"] = _derive_token("testpass")
    return ctx


@pytest.fixture
def stop_app(fake_ctx):
    from aiohttp import web

    app = web.Application(middlewares=[_webapp.auth_middleware])
    app["ctx"] = fake_ctx
    app.router.add_post("/api/projects/{id}/agents/stop", _webapp.api_project_agents_stop)
    app.router.add_post("/api/projects/{id}/monitors/{mid}/stop", _webapp.api_project_monitor_stop)
    return app


def _auth_headers(ctx):
    return {"Cookie": f"cops_auth={ctx['_auth_token']}"}


def _arm_live_turn(fake_ctx, session_key="1001:42"):
    """Puts the session into 'running on the live client' state. Returns the fake client."""
    client = _FakeClient()
    fake_ctx["running"][session_key] = client
    fake_ctx["live_clients"][session_key] = _FakeEntry(client)
    return client


# ─────────────────────────── POST /api/projects/{id}/agents/stop ──────────────


class _SdkClient(_FakeClient):
    """A live client that has the SDK's stop_task control request."""

    def __init__(self, refuse=()):
        super().__init__()
        self.stopped: list = []
        self._refuse = set(refuse)

    async def stop_task(self, task_id):
        if task_id in self._refuse:
            raise RuntimeError(f"unknown task {task_id}")
        self.stopped.append(task_id)


@pytest.mark.asyncio
async def test_live_client_stops_tasks_directly_without_a_model_turn(aiohttp_client, fake_ctx, stop_app, monkeypatch):
    monkeypatch.setattr(_webapp, "_spawn_bg", lambda coro: coro.close())
    client = _SdkClient()
    fake_ctx["live_clients"]["1001:42"] = _FakeEntry(client)          # idle live client
    _webapp._monitors["1001:42"] = {"a1": _row("a1"), "w1": _row("w1", kind="workflow"),
                                    "b1": _row("b1", kind="bash")}
    http = await aiohttp_client(stop_app)
    resp = await http.post("/api/projects/myproject/agents/stop", headers=_auth_headers(fake_ctx))
    body = await resp.json()
    assert body == {"ok": True, "stopped": ["a1", "w1"], "via": "sdk"}
    assert client.stopped == ["a1", "w1"]
    assert client.queries == [], "no instruction is sent when the SDK stopped everything"
    assert _webapp._CHAT_QUEUE.get("1001:42", []) == []
    assert _webapp._monitors["1001:42"]["a1"]["status"] == "stopping"
    assert _webapp._monitors["1001:42"]["b1"]["status"] == "running", "a bash row is not an agent"


@pytest.mark.asyncio
async def test_an_id_the_cli_refuses_falls_back_to_the_instruction(aiohttp_client, fake_ctx, stop_app, monkeypatch):
    monkeypatch.setattr(_webapp, "_spawn_bg", lambda coro: coro.close())
    drained = []

    async def _drain(ctx, sk):
        drained.append(sk)

    monkeypatch.setattr(_webapp, "_chat_queue_drain_one", _drain)
    client = _SdkClient(refuse={"w1"})
    fake_ctx["live_clients"]["1001:42"] = _FakeEntry(client)
    _webapp._monitors["1001:42"] = {"a1": _row("a1"), "w1": _row("w1", kind="workflow")}
    http = await aiohttp_client(stop_app)
    resp = await http.post("/api/projects/myproject/agents/stop", headers=_auth_headers(fake_ctx))
    body = await resp.json()
    assert body["stopped"] == ["a1", "w1"] and body["via"] == "sdk+queue"
    assert client.stopped == ["a1"]
    queued = _webapp._CHAT_QUEUE["1001:42"]
    assert len(queued) == 1 and queued[0]["text"].startswith(_webapp._AGENT_STOP_PREFIX)
    assert "w1" in queued[0]["text"] and "a1" not in queued[0]["text"]
    assert drained == ["1001:42"]


@pytest.mark.asyncio
@pytest.mark.parametrize("client", ["running", "closing", None])
async def test_a_cards_task_is_no_business_of_the_chat(aiohttp_client, fake_ctx, stop_app, monkeypatch, client):
    """The instruction was queued for the chat, whose Claude has never known that task."""
    monkeypatch.setattr(_webapp, "_spawn_bg", lambda coro: coro.close())
    card = _SdkClient(refuse={"w1"})
    if client:
        fake_ctx["running"]["1001:42"] = card
    if client == "closing":
        async def closed(prompt, session_id="default"):
            raise RuntimeError("not connected")
        card.query = closed
    _webapp._monitors["1001:42"] = {"w1": {**_row("w1", kind="workflow"), "card": True}}
    http = await aiohttp_client(stop_app)
    resp = await http.post("/api/projects/myproject/agents/stop", headers=_auth_headers(fake_ctx))
    assert resp.status == 200 and not _webapp._CHAT_QUEUE.get("1001:42")
    status = _webapp._monitors["1001:42"]["w1"]["status"]
    if client == "running":
        assert "w1" in card.queries[0] and "go on without them" in card.queries[0] and status == "stopping"
    else:
        assert card.queries == [] and status == "stopped"


@pytest.mark.asyncio
async def test_no_running_rows_is_noop(aiohttp_client, fake_ctx, stop_app):
    client = await aiohttp_client(stop_app)
    resp = await client.post("/api/projects/myproject/agents/stop", headers=_auth_headers(fake_ctx))
    assert resp.status == 200
    body = await resp.json()
    assert body == {"ok": True, "stopped": [], "via": "none"}


@pytest.mark.asyncio
async def test_unknown_project_404(aiohttp_client, fake_ctx, stop_app):
    client = await aiohttp_client(stop_app)
    resp = await client.post("/api/projects/nope/agents/stop", headers=_auth_headers(fake_ctx))
    assert resp.status == 404


@pytest.mark.asyncio
async def test_busy_turn_steers_stop_instruction(aiohttp_client, fake_ctx, stop_app, monkeypatch):
    """A running turn on the live client -> rows flip to 'stopping', the steer carries the
    ids and the _AGENT_STOP_PREFIX text (spec-089 §1 step 5)."""
    monkeypatch.setattr(_webapp, "_spawn_bg", lambda c: c.close())  # follow-up not under test here
    sk = "1001:42"
    _webapp._monitors[sk] = {"a1": _row("a1", kind="agent"), "wf1": _row("wf1", kind="workflow")}
    fake_client = _arm_live_turn(fake_ctx, sk)

    client = await aiohttp_client(stop_app)
    resp = await client.post("/api/projects/myproject/agents/stop", headers=_auth_headers(fake_ctx))
    assert resp.status == 200
    body = await resp.json()
    assert body["via"] == "steer"
    assert sorted(body["stopped"]) == ["a1", "wf1"]
    assert _webapp._monitors[sk]["a1"]["status"] == "stopping"
    assert _webapp._monitors[sk]["wf1"]["status"] == "stopping"
    assert len(fake_client.queries) == 1
    steered = fake_client.queries[0]
    assert steered.startswith(_webapp._AGENT_STOP_PREFIX)
    assert "a1" in steered and "wf1" in steered
    assert "TaskStop" in steered


@pytest.mark.asyncio
async def test_bg_turn_injects_into_live_client_directly(aiohttp_client, fake_ctx, stop_app, monkeypatch):
    """A drain-surfaced autonomous turn (wake / Stop-hook loop) holds no ctx["running"], so the
    steer guard refuses it; the endpoint must feed the live client directly instead of queueing
    behind the very turn it is trying to stop."""
    monkeypatch.setattr(_webapp, "_spawn_bg", lambda c: c.close())
    monkeypatch.setattr(_webapp, "_bg_turn_active", lambda sk: True)
    sk = "1001:42"
    _webapp._monitors[sk] = {"a1": _row("a1", kind="agent")}
    fake_client = _FakeClient()
    fake_ctx["live_clients"][sk] = _FakeEntry(fake_client)  # no ctx["running"] entry

    client = await aiohttp_client(stop_app)
    resp = await client.post("/api/projects/myproject/agents/stop", headers=_auth_headers(fake_ctx))
    assert resp.status == 200
    body = await resp.json()
    assert body["via"] == "steer-bg"
    assert fake_client.queries and fake_client.queries[0].startswith(_webapp._AGENT_STOP_PREFIX)
    assert _webapp._chat_queue_get(sk) == []
    assert _webapp._monitors[sk]["a1"]["status"] == "stopping"


@pytest.mark.asyncio
async def test_idle_enqueues_and_drains(aiohttp_client, fake_ctx, stop_app, monkeypatch):
    """No running turn -> the instruction is enqueued and _chat_queue_drain_one is awaited
    (spec-089 §1 step 6, the idle path _completion_wake_fire also uses)."""
    monkeypatch.setattr(_webapp, "_spawn_bg", lambda c: c.close())
    sk = "1001:42"
    _webapp._monitors[sk] = {"a1": _row("a1", kind="agent")}
    drained = []

    async def _fake_drain(ctx, session_key):
        drained.append(session_key)
        return False

    monkeypatch.setattr(_webapp, "_chat_queue_drain_one", _fake_drain)

    client = await aiohttp_client(stop_app)
    resp = await client.post("/api/projects/myproject/agents/stop", headers=_auth_headers(fake_ctx))
    assert resp.status == 200
    body = await resp.json()
    assert body["via"] == "queue"
    assert body["stopped"] == ["a1"]
    assert drained == [sk]
    items = _webapp._chat_queue_get(sk)
    assert len(items) == 1
    assert items[0]["text"].startswith(_webapp._AGENT_STOP_PREFIX)
    assert "a1" in items[0]["text"]
    assert _webapp._monitors[sk]["a1"]["status"] == "stopping"


@pytest.mark.asyncio
async def test_instruction_text_bounded_to_40_ids(aiohttp_client, fake_ctx, stop_app, monkeypatch):
    """Every target row is flipped/returned regardless of count, but the model-facing
    instruction text names at most 40 ids (spec-089 §1 step 4)."""
    monkeypatch.setattr(_webapp, "_spawn_bg", lambda c: c.close())
    sk = "1001:42"
    ids = [f"a{i}" for i in range(45)]
    _webapp._monitors[sk] = {i: _row(i, kind="agent") for i in ids}

    async def _fake_drain(ctx, session_key):
        return False

    monkeypatch.setattr(_webapp, "_chat_queue_drain_one", _fake_drain)

    client = await aiohttp_client(stop_app)
    resp = await client.post("/api/projects/myproject/agents/stop", headers=_auth_headers(fake_ctx))
    body = await resp.json()
    assert sorted(body["stopped"]) == sorted(ids)
    assert all(_webapp._monitors[sk][i]["status"] == "stopping" for i in ids)
    items = _webapp._chat_queue_get(sk)
    text = items[0]["text"]
    named = sum(1 for i in ids if i in text.split(": ", 1)[1].split(", "))
    assert named == 40


# ─────────────────────────── POST /api/projects/{id}/monitors/{mid}/stop ──────


@pytest.fixture
def spawned(monkeypatch):
    """Records which background coroutines were asked for, without running them."""
    names: list = []

    def _spawn(coro):
        names.append(coro.__name__)
        coro.close()

    monkeypatch.setattr(_webapp, "_spawn_bg", _spawn)
    return names


async def _stop_row(aiohttp_client, fake_ctx, stop_app, mid, project="myproject"):
    http = await aiohttp_client(stop_app)
    resp = await http.post(f"/api/projects/{project}/monitors/{mid}/stop", headers=_auth_headers(fake_ctx))
    return resp.status, await resp.json()


@pytest.mark.asyncio
async def test_row_stop_asks_the_running_client_first(aiohttp_client, fake_ctx, stop_app, spawned):
    """A board card runs on a client of its own: the live one does not know its tasks."""
    card, live = _SdkClient(), _SdkClient()
    fake_ctx["running"]["1001:42"] = card
    fake_ctx["live_clients"]["1001:42"] = _FakeEntry(live)
    _webapp._monitors["1001:42"] = {"m1": _row("m1", kind="monitor")}
    status, body = await _stop_row(aiohttp_client, fake_ctx, stop_app, "m1")
    assert status == 200 and body == {"ok": True, "stopped": True, "via": "sdk"}
    assert card.stopped == ["m1"] and live.stopped == []
    row = _webapp._monitors["1001:42"]["m1"]
    assert row["status"] == "stopping" and row["tail"] == "⏹ stop requested"
    assert spawned == ["_agents_stop_followup"]


@pytest.mark.asyncio
async def test_row_stop_goes_on_to_the_live_client(aiohttp_client, fake_ctx, stop_app, spawned):
    card, live = _SdkClient(refuse={"b1"}), _SdkClient()
    fake_ctx["running"]["1001:42"] = card
    fake_ctx["live_clients"]["1001:42"] = _FakeEntry(live)
    _webapp._monitors["1001:42"] = {"b1": _row("b1", kind="bash")}
    status, body = await _stop_row(aiohttp_client, fake_ctx, stop_app, "b1")
    assert status == 200 and body["via"] == "sdk"
    assert live.stopped == ["b1"]


@pytest.mark.asyncio
async def test_row_stop_through_the_idle_live_client(aiohttp_client, fake_ctx, stop_app, spawned):
    live = _SdkClient()
    fake_ctx["live_clients"]["1001:42"] = _FakeEntry(live)
    _webapp._monitors["1001:42"] = {"b1": _row("b1", kind="bash"), "b2": _row("b2", kind="bash")}
    status, body = await _stop_row(aiohttp_client, fake_ctx, stop_app, "b1")
    assert status == 200 and body == {"ok": True, "stopped": True, "via": "sdk"}
    assert live.stopped == ["b1"]
    assert _webapp._monitors["1001:42"]["b2"]["status"] == "running", "only the row asked for"


@pytest.mark.parametrize("with_client", [True, False])
@pytest.mark.asyncio
async def test_row_stop_of_a_shell_nobody_runs_marks_it_stopped(
        aiohttp_client, fake_ctx, stop_app, spawned, with_client):
    live = _SdkClient(refuse={"b1"})
    if with_client:
        fake_ctx["live_clients"]["1001:42"] = _FakeEntry(live)
    _webapp._monitors["1001:42"] = {"b1": _row("b1", kind="bash")}
    status, body = await _stop_row(aiohttp_client, fake_ctx, stop_app, "b1")
    assert status == 200 and body == {"ok": True, "stopped": True, "via": "none"}
    row = _webapp._monitors["1001:42"]["b1"]
    assert row["status"] == "stopped" and row["tail"] == "(was not running any more)"
    assert live.queries == [] and _webapp._chat_queue_get("1001:42") == [], "no model turn"


@pytest.mark.asyncio
async def test_row_stop_refused_for_an_agent_asks_the_model(
        aiohttp_client, fake_ctx, stop_app, spawned, monkeypatch):
    drained = []

    async def _drain(ctx, sk):
        drained.append(sk)

    monkeypatch.setattr(_webapp, "_chat_queue_drain_one", _drain)
    fake_ctx["live_clients"]["1001:42"] = _FakeEntry(_SdkClient(refuse={"w1"}))
    _webapp._monitors["1001:42"] = {"w1": _row("w1", kind="workflow"), "a1": _row("a1")}
    status, body = await _stop_row(aiohttp_client, fake_ctx, stop_app, "w1")
    assert status == 200 and body == {"ok": True, "stopped": True, "via": "queue"}
    queued = _webapp._chat_queue_get("1001:42")
    assert len(queued) == 1 and queued[0]["text"].startswith(_webapp._AGENT_STOP_PREFIX)
    assert queued[0]["text"].endswith(": w1"), "the instruction names this task only"
    assert drained == ["1001:42"]
    assert _webapp._monitors["1001:42"]["w1"]["status"] == "stopping"
    assert spawned == ["_agents_stop_followup"]


class _HungClient(_FakeClient):
    """A CLI that never answers the control request."""

    async def stop_task(self, task_id):
        await asyncio.sleep(3600)


@pytest.mark.asyncio
async def test_row_stop_without_an_answer_puts_the_row_back(
        aiohttp_client, fake_ctx, stop_app, spawned, monkeypatch):
    monkeypatch.setattr(_webapp, "_STOP_TASK_TIMEOUT_SEC", 0.05)
    fake_ctx["live_clients"]["1001:42"] = _FakeEntry(_HungClient())
    _webapp._monitors["1001:42"] = {"m1": _row("m1", kind="monitor")}
    status, body = await asyncio.wait_for(_stop_row(aiohttp_client, fake_ctx, stop_app, "m1"), 5)
    assert status == 504 and body == {"error": "Claude did not confirm the stop"}
    assert _webapp._monitors["1001:42"]["m1"]["status"] == "running"
    assert spawned == []


@pytest.mark.asyncio
async def test_row_stop_keeps_an_end_the_cli_reported_meanwhile(
        aiohttp_client, fake_ctx, stop_app, spawned):
    """The task finished on its own while stop_task was on its way: 'done' is the truth."""

    class _Finished(_FakeClient):
        async def stop_task(self, task_id):
            _webapp._monitor_update("1001:42", {"id": task_id, "status": "done"}, only_existing=True)
            raise RuntimeError("unknown task")

    fake_ctx["live_clients"]["1001:42"] = _FakeEntry(_Finished())
    _webapp._monitors["1001:42"] = {"b1": _row("b1", kind="bash")}
    await _stop_row(aiohttp_client, fake_ctx, stop_app, "b1")
    assert _webapp._monitors["1001:42"]["b1"]["status"] == "done"


@pytest.mark.asyncio
async def test_row_stop_of_a_finished_row_does_nothing(aiohttp_client, fake_ctx, stop_app, spawned):
    live = _SdkClient()
    fake_ctx["live_clients"]["1001:42"] = _FakeEntry(live)
    _webapp._monitors["1001:42"] = {"a1": _row("a1", status="done")}
    status, body = await _stop_row(aiohttp_client, fake_ctx, stop_app, "a1")
    assert status == 200 and body == {"ok": True, "stopped": False}
    assert live.stopped == []
    assert _webapp._monitors["1001:42"]["a1"]["status"] == "done"


@pytest.mark.parametrize("project,mid,error", [
    ("myproject", "zz", "monitor not found"), ("nope", "a1", "project not found")])
@pytest.mark.asyncio
async def test_row_stop_unknown_404(aiohttp_client, fake_ctx, stop_app, project, mid, error):
    _webapp._monitors["1001:42"] = {"a1": _row("a1")}
    status, body = await _stop_row(aiohttp_client, fake_ctx, stop_app, mid, project)
    assert status == 404 and body == {"error": error}


# ─────────────────────────── Stop agents: monitors and a card's client ────────


@pytest.mark.asyncio
async def test_stop_agents_takes_monitors_but_not_shells(aiohttp_client, fake_ctx, stop_app, spawned):
    live = _SdkClient(refuse={"m2"})
    fake_ctx["live_clients"]["1001:42"] = _FakeEntry(live)
    _webapp._monitors["1001:42"] = {"m1": _row("m1", kind="monitor"), "m2": _row("m2", kind="monitor"),
                                    "b1": _row("b1", kind="bash")}
    http = await aiohttp_client(stop_app)
    resp = await http.post("/api/projects/myproject/agents/stop", headers=_auth_headers(fake_ctx))
    assert await resp.json() == {"ok": True, "stopped": ["m1", "m2"], "via": "sdk"}
    assert live.stopped == ["m1"]
    rows = _webapp._monitors["1001:42"]
    assert rows["m1"]["status"] == "stopping"
    # a monitor nobody runs has no TaskStop to ask for
    assert rows["m2"]["status"] == "stopped" and live.queries == []
    assert _webapp._chat_queue_get("1001:42") == []
    assert rows["b1"]["status"] == "running"


@pytest.mark.asyncio
async def test_stop_agents_reaches_a_cards_own_client(aiohttp_client, fake_ctx, stop_app, spawned):
    card = _SdkClient()
    fake_ctx["running"]["1001:42"] = card
    _webapp._monitors["1001:42"] = {"a1": _row("a1")}
    http = await aiohttp_client(stop_app)
    resp = await http.post("/api/projects/myproject/agents/stop", headers=_auth_headers(fake_ctx))
    assert await resp.json() == {"ok": True, "stopped": ["a1"], "via": "sdk"}
    assert card.stopped == ["a1"] and card.queries == []


@pytest.mark.asyncio
async def test_stop_agents_does_not_claim_an_unanswered_monitor(
        aiohttp_client, fake_ctx, stop_app, spawned, monkeypatch):
    monkeypatch.setattr(_webapp, "_STOP_TASK_TIMEOUT_SEC", 0.05)
    fake_ctx["live_clients"]["1001:42"] = _FakeEntry(_HungClient())
    _webapp._monitors["1001:42"] = {"m1": _row("m1", kind="monitor")}
    http = await aiohttp_client(stop_app)
    resp = await asyncio.wait_for(
        http.post("/api/projects/myproject/agents/stop", headers=_auth_headers(fake_ctx)), 5)
    assert await resp.json() == {"ok": True, "stopped": [], "via": "none"}
    assert _webapp._monitors["1001:42"]["m1"]["status"] == "running"


# ─────────────────────────── _display_prompt ──────────────────────────────────


def test_display_prompt_hides_agent_stop_prefix():
    text = f"{_webapp._AGENT_STOP_PREFIX} Call TaskStop for a1, a2, then stop."
    assert _webapp._display_prompt(text) == ""


def test_display_prompt_untouched_for_human_text():
    assert _webapp._display_prompt("please stop the agents") == "please stop the agents"


# ─────────────────────────── _agents_stop_followup ─────────────────────────────


@pytest.mark.asyncio
async def test_followup_resolves_unconfirmed_stopping_rows(monkeypatch):
    sk = "s"
    _webapp._monitors[sk] = {
        "a1": _row("a1", status="stopping"),
        "a2": _row("a2", status="done"),  # the CLI already confirmed something else — untouched
    }
    monkeypatch.setattr(_webapp, "_AGENTS_STOP_FOLLOWUP_SEC", 0)
    await _webapp._agents_stop_followup(sk, ["a1", "a2"])
    assert _webapp._monitors[sk]["a1"]["status"] == "stopped"
    assert _webapp._monitors[sk]["a1"].get("stale") is not True
    assert _webapp._monitors[sk]["a1"]["tail"] == "(stop requested — the CLI never confirmed)"
    assert _webapp._monitors[sk]["a2"]["status"] == "done"


@pytest.mark.asyncio
async def test_followup_does_not_wake(monkeypatch):
    """The follow-up's stopping -> stopped flip must not re-arm the completion wake."""
    sk = "s"
    woken = []
    monkeypatch.setattr(_webapp, "_schedule_completion_wake", lambda *a: woken.append(a))
    _webapp._monitors[sk] = {"a1": _row("a1", status="stopping")}
    monkeypatch.setattr(_webapp, "_AGENTS_STOP_FOLLOWUP_SEC", 0)
    await _webapp._agents_stop_followup(sk, ["a1"])
    assert woken == []


# ─────────────────────────── _sweep_stale_monitors ─────────────────────────────


def test_sweep_stale_leaves_fresh_stopping_row_alone():
    sk = "s"
    now = time.time()
    _webapp._monitors[sk] = {
        "a1": {**_row("a1", kind="agent", status="stopping"), "stream": True, "ts": now - 5},
    }
    _webapp._sweep_stale_monitors(now)
    assert _webapp._monitors[sk]["a1"]["status"] == "stopping"


def test_sweep_stale_still_catches_a_long_abandoned_stopping_row():
    """Safety net: if the 60s follow-up somehow never ran, the ordinary staleness sweep
    still resolves the row eventually (well past the follow-up's own window)."""
    sk = "s"
    now = time.time()
    _webapp._monitors[sk] = {
        "a1": {**_row("a1", kind="agent", status="stopping"), "stream": True,
               "ts": now - _webapp._MONITOR_STALE_SEC - 5},
    }
    _webapp._sweep_stale_monitors(now)
    assert _webapp._monitors[sk]["a1"]["status"] == "stopped"
    assert _webapp._monitors[sk]["a1"]["stale"] is True


# ─────────────────────────── _monitor_update wake semantics ────────────────────


def test_monitor_update_running_to_stopping_does_not_wake(monkeypatch):
    sk = "s"
    woken = []
    monkeypatch.setattr(_webapp, "_schedule_completion_wake", lambda *a: woken.append(a))
    _webapp._monitors[sk] = {"a1": _row("a1", status="running")}
    _webapp._monitor_update(sk, {"id": "a1", "status": "stopping", "tail": "stop requested"},
                            only_existing=True)
    assert woken == []
    assert _webapp._monitors[sk]["a1"]["status"] == "stopping"


def test_monitor_update_stopping_to_done_wakes(monkeypatch):
    """The agent finished on its own before the stop landed — a real result, keep it."""
    sk = "s"
    woken = []
    monkeypatch.setattr(_webapp, "_schedule_completion_wake", lambda *a: woken.append(a))
    _webapp._monitors[sk] = {"a1": _row("a1", status="stopping")}
    _webapp._monitor_update(sk, {"id": "a1", "status": "done"}, only_existing=True)
    assert len(woken) == 1


def test_monitor_update_stopping_to_stopped_does_not_wake(monkeypatch):
    sk = "s"
    woken = []
    monkeypatch.setattr(_webapp, "_schedule_completion_wake", lambda *a: woken.append(a))
    _webapp._monitors[sk] = {"a1": _row("a1", status="stopping")}
    _webapp._monitor_update(sk, {"id": "a1", "status": "stopped"}, only_existing=True)
    assert woken == []
