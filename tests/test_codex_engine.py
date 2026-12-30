"""Contract tests for the isolated Codex provider adapter."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import codex_engine


def _named(name: str, **attrs):
    instance = type(name, (), {})()
    for key, value in attrs.items():
        setattr(instance, key, value)
    return instance


class _Dump:
    def __init__(self, data):
        self.data = data

    def model_dump(self, **_kwargs):
        return self.data


def test_normalize_text_tool_subagent_error_and_rate_limit():
    text = _named("AgentMessageDeltaNotification", delta="hello")
    note = SimpleNamespace(payload=text)
    assert list(codex_engine.normalize_notification(note)) == [
        {"type": "text_delta", "text": "hello"}
    ]

    command = _named("CommandExecutionThreadItem", command="pwd", cwd=Path("/tmp"))
    started = _named("ItemStartedNotification", item=SimpleNamespace(root=command))
    assert list(codex_engine.normalize_notification(SimpleNamespace(payload=started)))[0]["name"] == "Bash"

    collab = _named(
        "CollabAgentToolCallThreadItem", receiver_thread_ids=["child-1"],
        status="completed", prompt="Inspect tests", id="call-1", tool="spawn_agent",
    )
    completed = _named("ItemCompletedNotification", item=SimpleNamespace(root=collab))
    subagent = list(codex_engine.normalize_notification(SimpleNamespace(payload=completed)))[0]
    assert subagent == {
        "type": "subagent", "subtype": "notification", "task_id": "child-1",
        "description": "Inspect tests", "status": "completed", "summary": None,
        "last_tool_name": None,
    }

    error = _named(
        "ErrorNotification", will_retry=False,
        error=SimpleNamespace(message="boom"),
    )
    err_event = list(codex_engine.normalize_notification(SimpleNamespace(payload=error)))[0]
    assert err_event["type"] == "error"
    assert str(err_event["exc"]) == "boom"

    snapshot = _Dump({"primary": {"usedPercent": 20}})
    rate = _named("AccountRateLimitsUpdatedNotification", rate_limits=snapshot)
    rate_event = list(codex_engine.normalize_notification(SimpleNamespace(payload=rate)))[0]
    assert rate_event["type"] == "rate_limit"
    assert rate_event["snapshot"]["primary"]["usedPercent"] == 20


class _FakeTurnHandle:
    def __init__(self, notifications):
        self.notifications = notifications
        self.interrupt_calls = 0

    async def stream(self):
        for notification in self.notifications:
            yield notification

    async def interrupt(self):
        self.interrupt_calls += 1


class _FakeThread:
    def __init__(self, thread_id, notifications):
        self.id = thread_id
        self.handle = _FakeTurnHandle(notifications)
        self.turn_kwargs = None

    async def turn(self, prompt, **kwargs):
        self.turn_kwargs = {"prompt": prompt, **kwargs}
        return self.handle


class _FakeCodex:
    instances = []
    notifications = []

    def __init__(self):
        self.started = None
        self.resumed = None
        self.closed = False
        self.thread = None
        self.__class__.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        await self.close()

    async def account(self):
        return _Dump({"account": {"type": "chatgpt", "planType": "team"}})

    async def models(self):
        return _Dump({"data": [{
            "model": "gpt-listed", "displayName": "GPT Listed", "hidden": False,
            "isDefault": True, "defaultReasoningEffort": "medium",
            "supportedReasoningEfforts": [{"reasoningEffort": "medium"}],
        }]})

    async def thread_start(self, **kwargs):
        self.started = kwargs
        self.thread = _FakeThread("thread-new-123", self.notifications)
        return self.thread

    async def thread_resume(self, thread_id, **kwargs):
        self.resumed = {"thread_id": thread_id, **kwargs}
        self.thread = _FakeThread(thread_id, self.notifications)
        return self.thread

    async def close(self):
        self.closed = True


def _adapter_notifications():
    agent = _named("AgentMessageThreadItem", text="final answer")
    item = _named("ItemCompletedNotification", item=SimpleNamespace(root=agent))
    breakdown = SimpleNamespace(
        input_tokens=11, output_tokens=7, cached_input_tokens=3,
        reasoning_output_tokens=2, total_tokens=23,
    )
    usage = SimpleNamespace(last=breakdown, model_context_window=200_000)
    usage_note = _named("ThreadTokenUsageUpdatedNotification", token_usage=usage)
    completed = _named("TurnCompletedNotification", turn=SimpleNamespace(duration_ms=125))
    return [SimpleNamespace(payload=item), SimpleNamespace(payload=usage_note), SimpleNamespace(payload=completed)]


@pytest.mark.asyncio
async def test_run_start_resume_usage_and_interrupt(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    _FakeCodex.instances.clear()
    _FakeCodex.notifications = _adapter_notifications()
    monkeypatch.setattr(
        codex_engine, "_sdk",
        lambda: (_FakeCodex, SimpleNamespace(deny_all="deny_all"), SimpleNamespace(full_access="full", read_only="read")),
    )
    ctx = {"running": {}, "DATA": tmp_path}

    gen = codex_engine.run_codex_engine(
        project_name="demo", cwd=str(tmp_path), prompt="do it", session_key="chat:demo",
        model="gpt-test", effort="high", ctx=ctx,
    )
    first = await anext(gen)
    assert first == {"type": "text", "text": "final answer"}
    handle = ctx["running"]["chat:demo"]
    await handle.interrupt()
    events = [first]
    async for event in gen:
        events.append(event)

    instance = _FakeCodex.instances[-1]
    assert instance.started["approval_mode"] == "deny_all"
    assert instance.started["sandbox"] == "full"
    assert "$HOME/CLAUDE.md" in instance.started["developer_instructions"]
    assert handle.interrupt_calls == 1
    assert events[-1]["type"] == "result"
    assert events[-1]["thread_id"] == "thread-new-123"
    assert events[-1]["usage"]["total_tokens"] == 23
    assert events[-2] == {"type": "context", **codex_engine.context_fields(23, 200_000)}
    # Cached tokens are part of the input tokens, so "fresh" is the difference.
    assert {k: events[-1][k] for k in ("prompt_tokens", "cache_read_tokens", "fresh_tokens", "cache_hit_pct")} == {
        "prompt_tokens": 11, "cache_read_tokens": 3, "fresh_tokens": 8, "cache_hit_pct": 27}
    assert instance.closed is True
    assert (tmp_path / "codex_usage.jsonl").is_file()

    resumed = [event async for event in codex_engine.run_codex_engine(
        project_name="demo", cwd=str(tmp_path), prompt="continue", session_key="chat:demo",
        resume_thread_id="thread-existing-9", model="gpt-test", ctx=ctx, plan_mode=True,
    )]
    resumed_instance = _FakeCodex.instances[-1]
    assert resumed_instance.resumed["thread_id"] == "thread-existing-9"
    assert resumed_instance.resumed["sandbox"] == "read"
    assert resumed[-1]["thread_id"] == "thread-existing-9"


def test_rollout_context_after_compaction_and_a_partial_write(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    linked = tmp_path / "extra"
    linked.symlink_to(sessions)
    file = linked / "rollout-date-test-thread.jsonl"

    def count(n):
        return json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
            "last_token_usage": {"total_tokens": n}, "total_token_usage": {"total_tokens": 9_800_000},
            "model_context_window": 258400}}}) + "\n"

    file.write_text("x" * 550_000 + "\n" + count(245195) + count(24218) + count(True) + '{"type":')
    thread = {"path": str(file)}
    reading = codex_engine.thread_contexts({"test-thread": thread}, tmp_path)["test-thread"]
    assert reading == codex_engine.context_meter.reading("codex", 24218, 258400)
    assert (reading["context_compact_at"], reading["context_warn_at"], reading["context_warn_red"],
            reading["context_early_at"]) == (244800, 195840, 232560, 206720)
    assert codex_engine._thread_context("different-thread", thread)["context_tokens"] is None
    elsewhere = tmp_path / file.name
    elsewhere.write_text(count(11))
    assert codex_engine._thread_context("test-thread", {"path": str(elsewhere)})["context_tokens"] is None


def test_ledger_recovers_last_valid_reading_for_the_exact_thread(tmp_path):
    rows = [
        {"thread_id": "one", "total_tokens": 24218, "context_window": 258400},
        {"thread_id": "one", "total_tokens": 221473, "context_window": 258400},
        {"thread_id": "two", "total_tokens": 456, "context_window": 99000},
        {"thread_id": "one", "total_tokens": 0},
    ]
    (tmp_path / "codex_usage.jsonl").write_text("\n".join(map(json.dumps, rows)))
    thread = {"tokenUsage": {"total": {"totalTokens": 33_089_513}}}
    readings = codex_engine.thread_contexts(dict.fromkeys(("one", "two", "unknown"), thread), tmp_path)
    assert readings["one"]["context_tokens"] == 221473
    assert readings["two"]["context_window"] == 99000
    assert readings["unknown"]["context_tokens"] is None


def test_a_compaction_row_on_reload_carries_the_ledger_numbers(tmp_path):
    rows = [
        {"thread_id": "t", "compactions": [{"item": "c", "trigger": "early", "pre": 210_000, "post": 9_000, "ms": 7}]},
        {"thread_id": "other", "compactions": [{"item": "d", "trigger": "auto", "pre": 1, "post": 1, "ms": 1}]},
        {"thread_id": "t", "compactions": "garbage"},
        # A long turn's row outgrows the old 8 KB line limit.
        {"thread_id": "t", "compactions": [{"item": f"x{n}", "trigger": "auto", "pre": 1, "post": 1, "ms": 1}
                                           for n in range(200)]},
    ]
    (tmp_path / "codex_usage.jsonl").write_text("\n".join(map(json.dumps, rows)))
    ledger = codex_engine.compaction_ledger(tmp_path, "t")
    assert "c" in ledger and "x199" in ledger and "d" not in ledger
    assert codex_engine.compaction_ledger(None, "t") == {}

    def item(**kw):
        return {"type": "contextCompaction", **kw}

    history = {"thread": {"turns": [{"items": [
        item(id="c", startedAtMs=1000, completedAtMs=3000),
        item(id="unknown", completedAtMs=5000),
        item(id="running", startedAtMs=6000),
    ]}]}}
    base = {"role": "compact", "text": "", "tools": [], "post_approx": False}
    assert codex_engine.history_messages(history, ledger) == [
        {**base, "uuid": "c", "ts": 3000, "trigger": "early", "pre_tokens": 210_000, "post_tokens": 9_000,
         "duration_ms": 2000},
        {**base, "uuid": "unknown", "ts": 5000, "trigger": None, "pre_tokens": None, "post_tokens": None,
         "duration_ms": None},
    ]
    assert codex_engine.history_messages(history)[0]["pre_tokens"] is None      # one argument still works


def test_codex_can_compact():
    assert codex_engine.capabilities()["compact"] is True
    assert codex_engine.capabilities()["early_compact"] is True


# ---------------------------------------------------------------------------
# spec-102: compaction and the meter. The notifications are the SDK's own types.

def _note(method: str, data: dict):
    v2 = pytest.importorskip("openai_codex.generated.v2_all")
    from openai_codex.models import Notification
    cls = getattr(v2, {
        "thread/tokenUsage/updated": "ThreadTokenUsageUpdatedNotification",
        "item/started": "ItemStartedNotification", "item/completed": "ItemCompletedNotification",
        "error": "ErrorNotification", "turn/completed": "TurnCompletedNotification",
    }[method])
    return Notification(method=method, payload=cls.model_validate(data))


def _usage(total, *, thread="t1", turn="u1", inp=None):
    last = {"inputTokens": total if inp is None else inp, "cachedInputTokens": 0, "outputTokens": 0,
            "reasoningOutputTokens": 0, "totalTokens": total}
    return _note("thread/tokenUsage/updated", {
        "threadId": thread, "turnId": turn,
        "tokenUsage": {"last": last, "total": last, "modelContextWindow": 258_400}})


def _item(phase, item, at=1000):
    stamp = {"startedAtMs": at} if phase == "started" else {"completedAtMs": at}
    return _note(f"item/{phase}", {"threadId": "t1", "turnId": "u1", "item": item, **stamp})


def _compaction(phase, at=1000, item_id="c1"):
    return _item(phase, {"type": "contextCompaction", "id": item_id}, at)


def _answer():
    return _item("completed", {"type": "agentMessage", "id": "m1", "text": "Done.", "phase": "final_answer"})


def _done(status="completed", error=None):
    turn = {"id": "u1", "items": [], "status": status, "durationMs": 40}
    if error:
        turn["error"] = {"message": error}
    return _note("turn/completed", {"threadId": "t1", "turn": turn})


def _failure(message):
    return _note("error", {"threadId": "t1", "turnId": "u1", "willRetry": False, "error": {"message": message}})


class _Router:
    def __init__(self):
        self.seen = []

    def route_notification(self, notification):
        self.seen.append(notification)


class _Scripted:
    """A turn that plays SDK notifications. A callable step runs in place: a hook, a pause or a death."""

    def __init__(self, script):
        self.script = script

    async def stream(self):
        for step in self.script:
            if callable(step):
                result = step()
                if asyncio.iscoroutine(result):
                    await result
                continue
            yield step


class _Codex(_FakeCodex):
    """The fake client with the private pieces the adapter reaches for: the router and thread/read."""

    def __init__(self, script=(), on_resume=()):
        super().__init__()
        self.script, self.on_resume, self.router = list(script), list(on_resume), _Router()
        self._client = SimpleNamespace(_sync=SimpleNamespace(_router=self.router), thread_read=self._read)
        self.handle = _Scripted(self.script)

    async def _read(self, thread_id, include_turns=False):
        return _Dump({"thread": {}})

    async def thread_resume(self, thread_id, **kwargs):
        self.resumed = kwargs
        for notification in self.on_resume:
            self.router.route_notification(notification)
        return self._thread(thread_id)

    async def thread_start(self, **kwargs):
        self.started = kwargs
        return self._thread("t1")

    def _thread(self, thread_id):
        async def turn(prompt, **kwargs):
            return self.handle
        return SimpleNamespace(id=thread_id, turn=turn)


def _wire(monkeypatch, fake):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    monkeypatch.setattr(codex_engine, "_sdk", lambda: (
        _FakeCodex, SimpleNamespace(deny_all="deny_all"), SimpleNamespace(full_access="full", read_only="read")))
    monkeypatch.setattr(codex_engine, "client", lambda env=None, account=None: fake)

    async def start(codex, thread_id):
        return fake.handle

    monkeypatch.setattr(codex_engine, "_start_compaction", start)


def _ledger(tmp_path):
    path = tmp_path / "codex_usage.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []


def _engine(tmp_path, prompt, *, resume="t1", noted=None, **kwargs):
    ctx = {"running": {}, "DATA": tmp_path}
    if noted is not None:
        ctx["note_compaction"] = lambda *args: noted.append(args)
    return codex_engine.run_codex_engine(
        project_name="demo", cwd=str(tmp_path), prompt=prompt, session_key="chat:demo", model="gpt-test",
        resume_thread_id=resume, ctx=ctx, **kwargs)


async def _events(tmp_path, prompt, **kwargs):
    return [event async for event in _engine(tmp_path, prompt, **kwargs)]


def _types(events):
    return [event["type"] for event in events]


def _old_size(total=200_000):
    return [_usage(total, turn="u0")]                    # what the server re-sends on resume


@pytest.mark.asyncio
async def test_manual_compaction_events_and_ledger(monkeypatch, tmp_path):
    fake = _Codex([
        _compaction("started", 1000), _usage(200_000), _usage(150_123), _usage(10_702, inp=0),
        _compaction("completed", 4500), _done(),
    ], on_resume=_old_size())
    _wire(monkeypatch, fake)
    noted = []

    events = await _events(tmp_path, "/compact", noted=noted)

    size = codex_engine.context_fields(10_702, 258_400)
    compact = {"type": "compact", "trigger": "manual", "pre_tokens": 200_000, "post_tokens": 10_702,
               "post_approx": False, "duration_ms": 3500, "item_id": "c1"}
    assert events[:-1] == [
        {"type": "compact_start", "trigger": "manual", "pre_tokens": 200_000, "started_at": 1.0},
        compact,
        {"type": "context", **size},
        {"type": "context", **size},
    ]
    result = events[-1]
    assert result["type"] == "result" and result["context_tokens"] == 10_702
    assert result["prompt_tokens"] is None
    assert noted == [("chat:demo", "codex", compact)]
    (row,) = _ledger(tmp_path)
    assert row["total_tokens"] == 10_702 and row["input_tokens"] == 0 and row["context_window"] == 258_400
    assert row["compactions"] == [
        {"item": "c1", "trigger": "manual", "pre": 200_000, "post": 10_702, "ms": 3500}]


@pytest.mark.asyncio
async def test_the_old_size_comes_from_the_ledger_when_nothing_is_re_sent(monkeypatch, tmp_path):
    (tmp_path / "codex_usage.jsonl").write_text(
        json.dumps({"thread_id": "t1", "total_tokens": 123_000, "context_window": 258_400}) + "\n")
    _wire(monkeypatch, _Codex([_compaction("started"), _failure("no luck"), _done("failed", "no luck")]))

    events = await _events(tmp_path, "/compact")

    assert _types(events) == ["compact_start", "compact_failed", "context", "result"]
    assert events[0]["pre_tokens"] == 123_000
    assert events[-1]["context_tokens"] == 123_000 and events[-1]["usage"]["total_tokens"] == 0


@pytest.mark.parametrize("script, error, cancelled", [
    # The error names the failure; the turn's own end adds nothing.
    ([_compaction, "fail"], "no luck", False),
    ([_compaction, "stop"], None, True),
    ([_compaction, "bare-fail"], "it broke", False),
    ([_compaction, "bare-end"], "Codex ended the turn before the compaction finished", False),
    # Never got as far as the item.
    (["fail"], "no luck", False),
    (["stop"], None, True),
    (["bare-end"], "Codex ended the turn before the compaction finished", False),
])
@pytest.mark.asyncio
async def test_a_manual_compaction_that_does_not_finish(monkeypatch, tmp_path, script, error, cancelled):
    steps = {
        _compaction: lambda: [_compaction("started"), _usage(150_123)],
        "fail": lambda: [_failure("no luck"), _done("failed", "no luck")],
        "stop": lambda: [_done("interrupted")],
        "bare-fail": lambda: [_done("failed", "it broke")],
        "bare-end": lambda: [_done()],
    }
    _wire(monkeypatch, _Codex([n for step in script for n in steps[step]()], on_resume=_old_size()))

    events = await _events(tmp_path, "/compact")

    assert _types(events) == ["compact_start", "compact_failed", "context", "result"]
    assert events[1] == {"type": "compact_failed", "trigger": "manual", "error": error, "cancelled": cancelled}
    assert events[-1]["context_tokens"] == 200_000                 # never the summarizer's 150,123
    assert "compactions" not in "".join(map(json.dumps, _ledger(tmp_path)))


@pytest.mark.asyncio
async def test_a_compaction_whose_turn_never_opens_is_a_failed_compaction(monkeypatch, tmp_path):
    fake = _Codex(on_resume=_old_size())
    _wire(monkeypatch, fake)

    async def refuse(codex, thread_id):
        raise codex_engine.CodexUnavailableError("Codex did not start the compaction in time")

    monkeypatch.setattr(codex_engine, "_start_compaction", refuse)
    events = await _events(tmp_path, "/compact")
    assert _types(events) == ["compact_start", "compact_failed", "context", "result"]
    assert "did not start" in events[1]["error"] and events[-1]["context_tokens"] == 200_000


@pytest.mark.asyncio
async def test_a_compaction_failure_from_another_account_is_explained(monkeypatch, tmp_path):
    message = "invalid_request: could not verify encrypted_content"
    _wire(monkeypatch, _Codex([_compaction("started"), _failure(message), _done("failed", message)]))
    events = await _events(tmp_path, "/compact")
    assert "another ChatGPT account" in events[1]["error"]


@pytest.mark.asyncio
async def test_an_automatic_failure_reports_the_compaction_first_and_then_the_error(monkeypatch, tmp_path):
    _wire(monkeypatch, _Codex([
        _compaction("started"), _usage(150_123), _failure("no luck"), _done("failed", "no luck"),
    ], on_resume=_old_size()))

    events = await _events(tmp_path, "go on")

    assert _types(events) == ["compact_start", "compact_failed", "error", "context", "result"]
    assert events[1]["trigger"] == "auto" and str(events[2]["exc"]) == "no luck"
    assert events[-1]["context_tokens"] == 200_000


def _die():
    raise RuntimeError("transport closed")


@pytest.mark.parametrize("prompt, types", [
    ("/compact", ["compact_start", "compact_failed", "context", "result"]),
    ("go on", ["compact_start", "compact_failed", "error"]),
])
@pytest.mark.asyncio
async def test_a_dead_process_mid_compaction(monkeypatch, tmp_path, prompt, types):
    _wire(monkeypatch, _Codex([_compaction("started"), _die], on_resume=_old_size()))

    events = await _events(tmp_path, prompt)

    assert _types(events) == types
    assert events[1]["error"] == "transport closed"


@pytest.mark.asyncio
async def test_a_compaction_is_early_only_after_the_final_answer(monkeypatch, tmp_path):
    def run(before):
        return [_usage(210_000), *before, _compaction("started"), _usage(150_123), _usage(9_000, inp=0),
                _compaction("completed", 2000), _done()]

    remark = _item("completed", {"type": "agentMessage", "id": "m0", "text": "Reading.", "phase": "commentary"})
    for before, trigger in (([], "auto"), ([remark], "auto"), ([_answer()], "early")):
        _wire(monkeypatch, _Codex(run(before), on_resume=_old_size()))
        events = await _events(tmp_path, "go on")
        compact = next(e for e in events if e["type"] == "compact")
        assert compact["trigger"] == trigger and compact["pre_tokens"] == 210_000
        assert next(e for e in events if e["type"] == "compact_start")["trigger"] == trigger
        # The meter never saw the summarizer's request; the answer's request describes the cache.
        assert [e["context_tokens"] for e in events if e["type"] in ("context", "result")] == [
            210_000, 9_000, 9_000, 9_000]
        assert events[-1]["prompt_tokens"] == 210_000
        assert events[-1]["usage"] == {"input_tokens": 210_000, "output_tokens": 0, "cached_input_tokens": 0,
                                       "reasoning_output_tokens": 0, "total_tokens": 9_000,
                                       "context_window": 258_400}


@pytest.mark.asyncio
async def test_the_meter_speaks_only_when_the_size_changes(monkeypatch, tmp_path):
    _wire(monkeypatch, _Codex([_usage(10_000), _usage(10_000), _usage(11_000), _done()]))
    events = await _events(tmp_path, "go on", resume=None)
    assert [e["context_tokens"] for e in events if e["type"] == "context"] == [10_000, 11_000, 11_000]


@pytest.mark.asyncio
async def test_a_reading_with_no_input_tokens_has_no_cache_line(monkeypatch, tmp_path):
    _wire(monkeypatch, _Codex([_usage(10_000, inp=0), _done()]))
    result = (await _events(tmp_path, "go on", resume=None))[-1]
    assert result["type"] == "result" and result["context_tokens"] == 10_000
    assert result["prompt_tokens"] is None and result["cache_hit_pct"] is None


@pytest.mark.asyncio
async def test_a_turn_that_measures_nothing_reports_the_old_size(monkeypatch, tmp_path):
    _wire(monkeypatch, _Codex([_done()], on_resume=_old_size()))
    events = await _events(tmp_path, "go on")
    assert _types(events) == ["context", "result"]
    assert events[0]["context_tokens"] == events[1]["context_tokens"] == 200_000
    assert events[1]["usage"]["total_tokens"] == 0             # not this turn's request


def _finished_compaction():
    return [_compaction("started"), _usage(9_000, inp=0), _compaction("completed", 2000)]


@pytest.mark.parametrize("tail", [[_die], []])
@pytest.mark.asyncio
async def test_a_finished_compaction_is_recorded_once_even_when_the_turn_then_dies(monkeypatch, tmp_path, tail):
    _wire(monkeypatch, _Codex([*_finished_compaction(), *(tail or [_done()])], on_resume=_old_size()))
    events = await _events(tmp_path, "go on")
    assert events[-1]["type"] == ("error" if tail else "result")
    (row,) = _ledger(tmp_path)
    assert [c["item"] for c in row["compactions"]] == ["c1"] and row["total_tokens"] == 9_000


@pytest.mark.asyncio
async def test_a_consumer_that_walks_away_after_a_compaction_still_leaves_the_row(monkeypatch, tmp_path):
    _wire(monkeypatch, _Codex([*_finished_compaction(), _done()], on_resume=_old_size()))
    generator = _engine(tmp_path, "go on")
    async for event in generator:
        if event["type"] == "compact":
            break
    assert _ledger(tmp_path) == []
    await generator.aclose()
    assert len(_ledger(tmp_path)) == 1


@pytest.mark.asyncio
async def test_focus_text_is_reported_as_ignored(monkeypatch, tmp_path):
    for prompt, notes in (("/compact keep the schema", 1), ("/compact", 0)):
        _wire(monkeypatch, _Codex([*_finished_compaction(), _done()], on_resume=_old_size()))
        events = await _events(tmp_path, prompt, plan_mode=True)
        found = [e for e in events if e["type"] == "text"]
        assert len(found) == notes
        assert all(e["note"] is True and "ignored" in e["text"] for e in found)


@pytest.mark.asyncio
async def test_compact_without_a_thread_is_refused_before_any_process(monkeypatch, tmp_path):
    fake = _Codex()
    _wire(monkeypatch, fake)
    monkeypatch.setattr(codex_engine, "client", lambda *a: pytest.fail("no process for nothing"))
    events = await _events(tmp_path, "/compact", resume=None)
    assert _types(events) == ["error"] and "no Codex thread" in str(events[0]["exc"])


@pytest.mark.asyncio
async def test_compaction_still_refuses_an_api_key(monkeypatch, tmp_path):
    fake = _Codex()

    async def account():
        return _Dump({"account": {"type": "apiKey"}})

    fake.account = account
    _wire(monkeypatch, fake)
    events = await _events(tmp_path, "/compact")
    assert _types(events) == ["error"] and "subscription" in str(events[0]["exc"])
    assert fake.resumed is None                          # refused before the thread is touched


@pytest.mark.asyncio
async def test_early_compact_is_a_thread_setting_on_start_and_resume(monkeypatch, tmp_path):
    for resume in (None, "t1"):
        for early in (True, False):
            fake = _Codex([_done()])
            _wire(monkeypatch, fake)
            await _events(tmp_path, "go", resume=resume, early_compact=early)
            sent = (fake.resumed if resume else fake.started).get("config")
            assert sent == ({"model_post_turn_compact_threshold_percent": 80} if early else None)


@pytest.mark.asyncio
async def test_a_chat_gets_the_named_local_mcp_servers_and_nothing_else(monkeypatch, tmp_path, capsys):
    state = tmp_path / "claude.json"
    state.write_text(json.dumps({"mcpServers": {
        "phone": {"type": "stdio", "command": "/venv/python", "args": ["phone.py"], "env": {"PHONE_NAME": "Pixel"}},
        "mail": {"command": "/venv/python", "args": ["mail.py"]},
        "webmail": {"type": "http", "url": "https://mail.example/mcp"}}}))
    monkeypatch.setattr(codex_engine.accounts, "_main_state_file", lambda: state)

    async def config(**kwargs):
        fake = _Codex([_done()])
        _wire(monkeypatch, fake)
        await _events(tmp_path, "go", **kwargs)
        return (fake.resumed if kwargs.get("resume", "t1") else fake.started).get("config")

    monkeypatch.delenv("CODEX_MCP_SERVERS", raising=False)
    assert await config() is None, "an install that names none runs exactly as before"
    monkeypatch.setenv("CODEX_MCP_SERVERS", " phone, webmail ,gone")
    for resume in (None, "t1"):
        assert await config(resume=resume) == {"mcp_servers": {"phone": {
            "command": "/venv/python", "args": ["phone.py"], "env": {"PHONE_NAME": "Pixel"}, "startup_timeout_sec": 30,
            "tool_timeout_sec": 180, "default_tools_approval_mode": "approve"}}}
    said = capsys.readouterr().out
    assert "'webmail'" in said and "'gone'" in said and "'mail'" not in said
    both = await config(early_compact=True)
    assert both["model_post_turn_compact_threshold_percent"] == 80 and list(both["mcp_servers"]) == ["phone"]
    assert await config(plan_mode=True) is None, "a planning turn cannot press anything"
    state.write_text("not json")
    assert await config() is None and "lists no MCP servers" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_a_missing_sdk_piece_is_a_readable_refusal_not_a_message_to_the_model():
    with pytest.raises(codex_engine.CodexUnavailableError, match="cannot compact"):
        await codex_engine._start_compaction(SimpleNamespace(_client=SimpleNamespace()), "t1")


def _activity(phase, kind="started", child="child-1"):
    return _item(phase, {"type": "subAgentActivity", "id": f"a-{kind}", "kind": kind, "agentThreadId": child,
                         "agentPath": "/root/reviewer"})


@pytest.mark.parametrize("kind,subtype,status", [
    ("started", "started", "running"),
    ("interacted", "progress", "running"),
    ("completed", "notification", "completed"),
    ("interrupted", "notification", "stopped"),
])
def test_codex_agent_lifecycle_without_token_samples(kind, subtype, status):
    for phase in ("started", "completed"):
        event, = codex_engine.normalize_notification(_activity(phase, kind))
        assert event == {
            "type": "subagent", "subtype": subtype, "task_type": "local_agent", "task_id": "child-1",
            "description": "/root/reviewer", "status": status, "summary": kind, "last_tool_name": None,
        }


def test_codex_history_distinguishes_commentary_from_a_final_answer():
    items = [{"type": "agentMessage", "phase": phase, "text": "Checking."}
             for phase in ("commentary", "final_answer", None)]
    rows = codex_engine.history_messages({"thread": {"turns": [{"items": items}]}})
    assert [row.get("note") for row in rows] == [True, False, None]


@pytest.mark.asyncio
async def test_a_subagent_shows_its_own_size_and_never_moves_the_parents_meter(monkeypatch, tmp_path):
    fake = _Codex()

    def child(total, thread="child-1"):
        return lambda: fake.router.route_notification(_usage(total, thread=thread, turn="c"))

    fake.script.extend([
        _usage(50_000),
        child(20_000),                     # before the item that names the child: held until then
        child(30_000, "stranger"),         # a thread nobody announced gets no row
        _activity("started"),
        child(20_900), _usage(51_000),     # moved by less than a step
        child(22_000), _usage(52_000),
        _activity("completed", "completed"),
        child(40_000), _done(),
    ])
    _wire(monkeypatch, fake)

    events = await _events(tmp_path, "go", resume=None)

    sizes = [(e["task_id"], e["context_tokens"], e["status"]) for e in events
             if e["type"] == "subagent" and "context_tokens" in e]
    assert sizes == [("child-1", 20_000, "running"), ("child-1", 22_000, "running"),
                     ("child-1", 40_000, "completed")]
    assert all(e["context_window"] == 258_400 and e["subtype"] == "progress" for e in events
               if e["type"] == "subagent" and "context_tokens" in e)
    assert {e["context_tokens"] for e in events if e["type"] in ("context", "result")} == {50_000, 51_000, 52_000}
    assert fake.router.seen                                      # the SDK's own routing still happens


@pytest.mark.asyncio
async def test_a_quiet_parent_still_reports_its_subagent(monkeypatch, tmp_path):
    monkeypatch.setattr(codex_engine, "_CHILD_FLUSH_SEC", 0.02)
    fake = _Codex()
    release = asyncio.Event()

    async def quiet():
        fake.router.route_notification(_usage(20_000, thread="child-1", turn="c"))
        await asyncio.wait_for(release.wait(), 2)       # the parent says nothing until the row is seen

    fake.script.extend([_activity("started"), quiet, _usage(50_000), _done()])
    _wire(monkeypatch, fake)

    seen = []
    async for event in _engine(tmp_path, "go", resume=None):
        seen.append(event["type"])
        if event.get("context_tokens") == 20_000:
            release.set()
    assert release.is_set() and seen[-1] == "result"


@pytest.mark.asyncio
async def test_tearing_down_a_silent_turn_closes_its_subscription():
    closed = asyncio.Event()

    async def silent():
        try:
            await asyncio.Event().wait()
            yield
        finally:
            closed.set()

    ticks = codex_engine._with_ticks(silent(), 0.01)
    assert await anext(ticks) is None
    assert await anext(ticks) is None and not closed.is_set()        # a tick does not cancel the read
    await ticks.aclose()
    assert closed.is_set()


@pytest.mark.asyncio
async def test_a_turn_makes_the_stored_limits_due_again(monkeypatch, tmp_path):
    """The badge asks for the limits every few minutes; a turn has just spent some of them, so the
    next poll must not show the number from before it."""
    monkeypatch.setenv("CODEX_ENABLED", "true")
    _FakeCodex.notifications = _adapter_notifications()
    monkeypatch.setattr(
        codex_engine, "_sdk",
        lambda: (_FakeCodex, SimpleNamespace(deny_all="deny_all"), SimpleNamespace(full_access="full", read_only="read")),
    )

    async def read(account=None):
        return {"primary": {"usedPercent": 5, "windowDurationMins": 300}}
    monkeypatch.setattr(codex_engine, "read_rate_limits", read)
    await codex_engine.refresh_rate_limits(tmp_path)
    assert codex_engine.refresh_rate_limits(tmp_path) is None
    [event async for event in codex_engine.run_codex_engine(
        project_name="demo", cwd=str(tmp_path), prompt="do it", session_key="chat:demo",
        model="gpt-test", ctx={"running": {}, "DATA": tmp_path},
    )]
    due = codex_engine.refresh_rate_limits(tmp_path)
    assert due is not None
    await due


@pytest.mark.asyncio
async def test_disabled_adapter_rejects_without_importing_sdk(monkeypatch):
    monkeypatch.setenv("CODEX_ENABLED", "false")
    monkeypatch.setattr(codex_engine, "_sdk", lambda: (_ for _ in ()).throw(AssertionError("must stay lazy")))
    events = [event async for event in codex_engine.run_codex_engine(
        project_name="demo", cwd="/tmp", prompt="hello", session_key="demo",
    )]
    assert len(events) == 1
    assert events[0]["type"] == "error"
    assert "CODEX_ENABLED=false" in str(events[0]["exc"])


@pytest.mark.asyncio
async def test_provider_info_adds_configured_models_missing_from_live_registry(monkeypatch):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    monkeypatch.setenv("CODEX_EXTRA_MODELS", "gpt-6-astra, gpt-listed, invalid model")
    monkeypatch.setattr(
        codex_engine, "_sdk",
        lambda: (_FakeCodex, SimpleNamespace(deny_all="deny_all"), SimpleNamespace()),
    )
    monkeypatch.setattr(codex_engine, "_registry_cache", {"ts": 0.0, "data": None})

    info = await codex_engine.provider_info(force=True)

    assert [model["value"] for model in info["models"]] == ["gpt-listed", "gpt-6-astra"]
    assert info["models"][1]["reasoning_levels"] == list(codex_engine.CODEX_REASONING_LEVELS)


class _FakeCodexWithConfig(_FakeCodex):
    configs = []

    def __init__(self, config=None):
        super().__init__()
        self.__class__.configs.append(config)


@pytest.mark.asyncio
async def test_the_project_env_reaches_the_codex_process_and_its_shell(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    _FakeCodexWithConfig.instances.clear()
    _FakeCodexWithConfig.configs.clear()
    _FakeCodexWithConfig.notifications = _adapter_notifications()
    monkeypatch.setattr(
        codex_engine, "_sdk",
        lambda: (_FakeCodexWithConfig, SimpleNamespace(deny_all="deny_all"),
                 SimpleNamespace(full_access="full", read_only="read")),
    )
    ctx = {"running": {}, "DATA": tmp_path}
    env = {"TELEGRAM_BOT_TOKEN": "tg-tok", "OPENAI_API_KEY": "sk-proj", "COPS_MEDIA_DIR": str(tmp_path / "m")}
    events = [e async for e in codex_engine.run_codex_engine(
        project_name="demo", cwd=str(tmp_path), prompt="go", session_key="chat:demo", model="gpt-listed", ctx=ctx, env=env)]
    assert events[-1]["type"] == "result"
    (config,) = _FakeCodexWithConfig.configs
    assert config.env["TELEGRAM_BOT_TOKEN"] == "tg-tok"
    assert "OPENAI_API_KEY" not in config.env            # never a reason to bill an API key
    assert config.env["PATH"].split(os.pathsep)[0] == codex_engine.adapter_env.TOOLS_DIR
    assert "shell_environment_policy.ignore_default_excludes=true" in config.config_overrides
    assert "cockpit-img" in _FakeCodexWithConfig.instances[-1].started["developer_instructions"]


@pytest.mark.asyncio
async def test_without_a_project_env_the_default_client_is_used(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    _FakeCodexWithConfig.configs.clear()
    _FakeCodexWithConfig.notifications = _adapter_notifications()
    monkeypatch.setattr(
        codex_engine, "_sdk",
        lambda: (_FakeCodexWithConfig, SimpleNamespace(deny_all="deny_all"),
                 SimpleNamespace(full_access="full", read_only="read")),
    )
    for env in (None, {}):       # no project env, or an empty one (a project without secrets.env)
        [e async for e in codex_engine.run_codex_engine(
            project_name="demo", cwd=str(tmp_path), prompt="go", session_key="chat:demo",
            ctx={"running": {}, "DATA": tmp_path}, env=env)]
    assert _FakeCodexWithConfig.configs == [None, None]


# ---------------------------------------------------------------------------
# The default model is the live registry's, never an id baked into the code. A hardcoded
# "gpt-5.6-sol" outlived the model itself (retired 2026-12-23) and was stamped into new chats.

def test_no_model_id_is_baked_in_when_codex_model_is_unset():
    import subprocess
    import sys
    env = {k: v for k, v in os.environ.items() if k != "CODEX_MODEL"}
    out = subprocess.run(
        [sys.executable, "-c", "import codex_engine; print(repr(codex_engine.DEFAULT_CODEX_MODEL))"],
        cwd=str(Path(codex_engine.__file__).parent), env=env, capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == "''"


def test_default_model_is_the_override_then_the_cached_registry_default(monkeypatch):
    import time
    cached = {"ts": time.time(), "data": {"models": [
        {"value": "gpt-old", "default": False}, {"value": "gpt-current", "default": True},
    ]}}
    monkeypatch.setattr(codex_engine, "_registry_cache", cached)
    monkeypatch.setattr(codex_engine, "DEFAULT_CODEX_MODEL", "")
    assert codex_engine.default_model() == "gpt-current"
    monkeypatch.setattr(codex_engine, "DEFAULT_CODEX_MODEL", "gpt-operator")
    assert codex_engine.default_model() == "gpt-operator"
    monkeypatch.setattr(codex_engine, "DEFAULT_CODEX_MODEL", "")
    monkeypatch.setattr(codex_engine, "_registry_cache", {"ts": 0.0, "data": None})
    assert codex_engine.default_model() == ""
    # A read older than the TTL is not believed: the run asks the registry again.
    cached["ts"] = time.time() - codex_engine._REGISTRY_TTL_SEC - 1
    monkeypatch.setattr(codex_engine, "_registry_cache", cached)
    assert codex_engine.default_model() == ""


@pytest.mark.asyncio
async def test_a_run_with_no_model_anywhere_asks_the_live_registry(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    monkeypatch.setattr(codex_engine, "DEFAULT_CODEX_MODEL", "")
    monkeypatch.setattr(codex_engine, "_registry_cache", {"ts": 0.0, "data": None})
    _FakeCodex.instances.clear()
    _FakeCodex.notifications = _adapter_notifications()
    monkeypatch.setattr(
        codex_engine, "_sdk",
        lambda: (_FakeCodex, SimpleNamespace(deny_all="deny_all"), SimpleNamespace(full_access="full", read_only="read")),
    )
    events = [event async for event in codex_engine.run_codex_engine(
        project_name="demo", cwd=str(tmp_path), prompt="go", session_key="chat:demo",
        ctx={"running": {}, "DATA": tmp_path},
    )]
    instance = _FakeCodex.instances[-1]
    # Not None: the app-server would then fall back to the operator's own ~/.codex/config.toml.
    assert instance.started["model"] == "gpt-listed"
    assert instance.thread.turn_kwargs["model"] == "gpt-listed"
    assert events[-1]["type"] == "result" and events[-1]["model"] == "gpt-listed"


@pytest.mark.asyncio
async def test_chat_pick_reaches_the_codex_client_and_never_falls_back(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    monkeypatch.setattr(codex_engine, "_sdk", lambda: (
        _FakeCodex, SimpleNamespace(deny_all="deny_all"), SimpleNamespace(full_access="full", read_only="read")))
    monkeypatch.setattr(_FakeCodex, "notifications", _adapter_notifications())
    seen = []

    def client(env, account):
        seen.append(account)
        return _FakeCodex()

    monkeypatch.setattr(codex_engine, "client", client)
    monkeypatch.setattr(codex_engine.codex_accounts, "can_run", lambda aid: aid == "work")
    for aid in ("work", "removed"):
        events = [e async for e in codex_engine.run_codex_engine(
            project_name="demo", cwd=str(tmp_path), prompt="hello", session_key="chat:demo", model="gpt-test",
            codex_account=aid, ctx={"running": {}, "DATA": tmp_path})]
        assert events[-1]["type"] == ("result" if aid == "work" else "error")
    assert seen == ["work"]


@pytest.mark.asyncio
async def test_signed_out_default_does_not_hide_other_codex_choices(monkeypatch):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    monkeypatch.setattr(codex_engine, "_sdk", lambda: (_FakeCodex, None, None))
    monkeypatch.setattr(codex_engine.codex_accounts, "list_accounts", lambda: [
        {"id": "main", "active": True, "signed_in": False},
        {"id": "work", "active": False, "signed_in": True}])
    probes = []

    def client(account=None):
        probes.append(account)
        return _FakeCodex()

    monkeypatch.setattr(codex_engine, "client", client)
    info = await codex_engine.provider_info(force=True)
    assert probes == ["work"] and info["available"] and info["models"]
    assert info["plan_type"] is None
    assert codex_engine.codex_accounts.active_id() == "main"


@pytest.mark.asyncio
async def test_latest_astra_is_resolved_on_the_turn_login_and_pins_stay_pinned(monkeypatch):
    monkeypatch.setattr(codex_engine, "DEFAULT_CODEX_MODEL", "latest-astra")
    monkeypatch.setenv("CODEX_EXTRA_MODELS", "gpt-12-astra,latest-astra")
    entries = [{"model": "gpt-6.9-astra", "isDefault": True},
               {"model": "gpt-7-astra", "hidden": True}, {"model": "gpt-8-astra-preview"},
               {"model": "gpt-6.10-astra", "supportedReasoningEfforts": [
                   {"reasoningEffort": "max"}, {"reasoningEffort": "persistent"}]}]

    async def models():
        return _Dump({"data": entries})

    client = SimpleNamespace(models=models)
    rows = codex_engine._picker_models(await codex_engine._catalog(client))
    (default,) = [row for row in rows if row["default"]]
    assert default["value"] == "latest-astra" and default["resolved_model"] == "gpt-6.10-astra"
    assert default["reasoning_levels"] == ["max", "persistent"]
    assert await codex_engine._resolve_model(client, "latest-astra", "persistent") == "gpt-6.10-astra"
    assert await codex_engine._resolve_model(client, "gpt-6.9-astra", "high") == "gpt-6.9-astra"
    entries.append({"model": "gpt-6.11-astra"})
    assert await codex_engine._resolve_model(client, "latest-astra", "high") == "gpt-6.11-astra"
    for model in ("latest-astra", "gpt-6.9-astra", "gpt-12-astra"):
        with pytest.raises(codex_engine.CodexUnavailableError, match="Persistent is unavailable"):
            await codex_engine._resolve_model(client, model, "persistent")
    entries.clear()
    with pytest.raises(codex_engine.CodexUnavailableError, match="no Astra"):
        await codex_engine._resolve_model(client, "latest-astra", "max")
