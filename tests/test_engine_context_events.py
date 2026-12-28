"""spec-102: what the Claude engine says about the context — the meter and compaction.

The message sequences replay what CLI 2.1.354/2.1.358 sends (measured, spec-102 M1-M4):

- manual:  status compacting, status success, init, compact_boundary, two user messages, result
- auto:    tool result, status compacting, status success, compact_boundary, the next answer
- stopped: status compacting, status failed (aborted), "Compaction canceled.", an empty result
"""
import asyncio
import json
import re
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import context_meter
import engine as _engine
from claude_agent_sdk import (
    AssistantMessage, ProcessError, ResultMessage, SystemMessage, TaskProgressMessage,
    TaskStartedMessage, TextBlock, ToolResultBlock, UserMessage,
)

KEY = "chat:context"
SID = "sid-1"
ABORTED = "API Error: Request was aborted."


# ─────────────────────────────── the CLI's messages ──────────────────────────────────────────

def _system(subtype, **data):
    return SystemMessage(subtype=subtype, data={"type": "system", "subtype": subtype,
                                                "session_id": SID, **data})


def _compacting():
    return _system("status", status="compacting")


def _status_success():
    return _system("status", status=None, compact_result="success")


def _status_failed(error=ABORTED):
    return _system("status", status=None, compact_result="failed", compact_error=error)


def _boundary(trigger="manual", pre=29_623, post=5_522, anchor="anchor-1", **extra):
    meta = {"trigger": trigger, "pre_tokens": pre, "post_tokens": post,
            "cumulative_dropped_tokens": pre - post, "duration_ms": 7628}
    if anchor:   # absent when the compaction kept no messages as they were
        meta["preserved_segment"] = {"head_uuid": "h", "anchor_uuid": anchor, "tail_uuid": "t"}
    return _system("compact_boundary", compact_metadata=meta, **extra)


def _assistant(tokens, text="ok", ttl="1h", parent=None):
    usage = {"input_tokens": 10, "cache_read_input_tokens": max(tokens - 10, 0),
             "cache_creation_input_tokens": 0, "output_tokens": 5} if tokens else {
                 "input_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    if ttl and tokens:
        usage["cache_creation"] = {f"ephemeral_{ttl}_input_tokens": 100}
    return AssistantMessage(content=[TextBlock(text=text)], model="claude-opus-5-5",
                            usage=usage, parent_tool_use_id=parent)


def _result(**extra):
    base = dict(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                num_turns=1, session_id=SID)
    return ResultMessage(**{**base, **extra})


def _manual_compaction():
    return [_compacting(), _status_success(), _system("init", model="claude-opus-5-5"), _boundary(),
            UserMessage(content="This session is being continued ..."),
            UserMessage(content="<local-command-stdout>Compacted </local-command-stdout>"),
            _result()]


def _usage_answer(total=37_383, messages=21_975, window=100_000, threshold=67_000):
    return {"totalTokens": total, "maxTokens": window, "rawMaxTokens": window,
            "autoCompactThreshold": threshold, "isAutoCompactEnabled": True,
            "categories": [{"name": "System prompt", "tokens": 142},
                           {"name": "System tools", "tokens": total - messages - 142},
                           {"name": "Messages", "tokens": messages},
                           {"name": "Autocompact buffer", "tokens": 33_000},
                           {"name": "Free space", "tokens": window - total}]}


FIXED = 37_383 - 21_975


class _Client:
    """A scripted CLI. A message that is an exception is raised; a callable is run."""

    def __init__(self, *turns, usage=None):
        self.turns = list(turns)
        self.asked = 0
        self.interrupted = 0
        if usage is not None:
            async def get_context_usage():
                self.asked += 1
                return await usage() if callable(usage) else usage
            self.get_context_usage = get_context_usage

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def query(self, prompt):
        pass

    async def interrupt(self):
        self.interrupted += 1

    async def _play(self, messages):
        for m in messages:
            if isinstance(m, BaseException):
                raise m
            if callable(m):
                await m(self)
                continue
            yield m

    async def receive_response(self):
        async for m in self._play(self.turns.pop(0)):
            yield m

    async def receive_messages(self):
        async for m in self._play(self.turns.pop(0)):
            yield m


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("CONTEXT_WINDOW", "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "CONTEXT_WARN_AT",
                 "CONTEXT_WARN_YELLOW", "CONTEXT_WARN_RED", "CONTEXT_ROTATE_AT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_engine, "append_usage_ledger", lambda row: None)
    monkeypatch.setattr(_engine, "audit", lambda *a, **k: None)
    monkeypatch.setattr(_engine, "_timeline_append_cb", None)


class _World:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.data = tmp_path / "data"
        self.data.mkdir(exist_ok=True)
        self.noted = []
        self.ctx = {"running": {}, "live_clients": {}, "DATA": self.data,
                    "note_compaction": lambda *a: self.noted.append(a)}

    def transcript(self, sid=SID, tokens=29_623):
        """A resumed session on disk whose last request was `tokens` big."""
        slug = re.sub(r"[^a-zA-Z0-9]", "-", str(self.tmp))
        path = Path.home() / ".claude" / "projects" / slug / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"type": "assistant", "message": {
            "role": "assistant", "usage": {"input_tokens": tokens}}}) + "\n")
        return path

    async def run(self, client, prompt="hi", resume=None, persistent=False, **kw):
        events = []
        with patch.object(_engine, "ClaudeSDKClient", return_value=client), \
             patch.object(_engine, "PERSISTENT_CLIENT", persistent), \
             patch.object(_engine, "LIVE_CLIENT_DRAIN", False):
            async for ev in _engine.run_engine(
                    project_name="t", cwd=str(self.tmp), prompt=prompt, session_key=KEY,
                    model="opus", resume_session_id=resume, ctx=self.ctx, **kw):
                events.append(ev)
        return events


@pytest.fixture
def world(tmp_path):
    return _World(tmp_path)


def _types(events):
    return [e["type"] for e in events]


def _of(events, kind):
    return [e for e in events if e["type"] == kind]


def _one(events, kind):
    found = _of(events, kind)
    assert len(found) == 1, (kind, _types(events))
    return found[0]


# ─────────────────────────────── the three measured sequences ────────────────────────────────

@pytest.mark.asyncio
async def test_a_manual_compaction(world):
    world.transcript()
    client = _Client(_manual_compaction(), usage=_usage_answer())
    events = await world.run(client, prompt="/compact", resume=SID)

    assert _types(events) == ["compact_start", "compact", "context", "context", "result"]
    start, done, meter, _, result = events
    assert start["trigger"] == "manual" and start["pre_tokens"] == 29_623
    assert isinstance(start["started_at"], float)
    assert done == {"type": "compact", "trigger": "manual", "pre_tokens": 29_623,
                    "post_tokens": 37_383, "post_approx": False, "duration_ms": 7628,
                    "item_id": "anchor-1"}
    assert meter["context_tokens"] == 37_383 and meter["context_window"] == 100_000
    assert meter["context_compact_at"] == 67_000 and meter["context_fixed"] == FIXED
    assert meter["context_approx"] is False
    assert result["context_tokens"] == 37_383 and result["context_compact_at"] == 67_000
    assert world.noted == [(KEY, "claude", done)]
    assert client.asked == 1   # the boundary's answer also serves the first result
    stored = context_meter.recall(world.data, "claude", SID)
    assert (stored["tokens"], stored["after_compact"], stored["approx"]) == (37_383, 37_383, False)
    assert (stored["window"], stored["compact"], stored["fixed"], stored["model"]) \
        == (100_000, 67_000, FIXED, "opus")


@pytest.mark.asyncio
async def test_an_automatic_compaction_in_the_middle_of_a_turn(world):
    events = await world.run(_Client([
        _assistant(61_000),
        UserMessage(content=[ToolResultBlock(tool_use_id="u1", content="...")]),
        _compacting(), _status_success(), _boundary("auto", 67_100),
        _assistant(38_691, "one"), _assistant(38_691, "two"),   # one API call, two blocks
        _result(),
    ], usage=_usage_answer()), prompt="read everything")

    assert _types(events) == ["context", "text", "compact_start", "compact", "context",
                              "context", "text", "text", "context", "result"]
    start = _one(events, "compact_start")
    assert start["trigger"] == "auto" and start["pre_tokens"] == 61_000
    sizes = [e["context_tokens"] for e in _of(events, "context")]
    assert sizes == [61_000, 37_383, 38_691, 38_691]   # the last one: always before the result
    assert _one(events, "result")["context_tokens"] == 38_691


@pytest.mark.asyncio
async def test_a_stopped_compaction_keeps_the_old_size_and_the_clis_own_words(world):
    world.transcript()
    client = _Client([_compacting(), _status_failed(),
                      _assistant(0, "Compaction canceled."), _result(result="")],
                     usage=_usage_answer(total=29_623, messages=14_000))
    events = await world.run(client, prompt="/compact", resume=SID)

    assert _types(events) == ["compact_start", "compact_failed", "text", "context", "result"]
    assert events[1] == {"type": "compact_failed", "trigger": "manual", "error": ABORTED,
                         "cancelled": True}
    assert events[2]["text"] == "Compaction canceled."
    assert events[3]["context_tokens"] == events[4]["context_tokens"] == 29_623
    assert world.noted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("error,press_stop,cancelled", [
    ("API Error: 529 overloaded", False, False),
    ("API Error: 529 overloaded", True, True),     # the operator pressed Stop
])
async def test_a_failed_compaction(world, error, press_stop, cancelled):
    async def _stop(client):
        if press_stop:
            await client.interrupt()   # what the Stop button does, past the engine

    client = _Client([_compacting(), _stop, _status_failed(error), _result()])
    events = await world.run(client, prompt="/compact")
    failed = _one(events, "compact_failed")
    assert failed["error"] == error and failed["cancelled"] is cancelled
    assert client.interrupted == int(press_stop)


@pytest.mark.asyncio
async def test_without_a_preserved_segment_the_summary_line_names_the_row(world):
    events = await world.run(_Client([
        _compacting(), _status_success(), _boundary(anchor=None),
        UserMessage(content="This session is being continued ...", uuid="summary-1"),
        UserMessage(content="<local-command-stdout>Compacted </local-command-stdout>", uuid="out-1"),
        _result()]), prompt="/compact")
    assert _types(events) == ["compact_start", "compact", "context", "context", "result"]
    assert events[1]["item_id"] == "summary-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("tail,expected", [
    ([_result()], ["compact_start", "compact", "context", "context", "result"]),
    ([], ["compact_start", "compact", "context"]),
    ([RuntimeError("broke")], ["compact_start", "compact", "context", "error"]),
], ids=["result", "stream end", "error"])
async def test_a_held_compact_event_is_never_lost(world, tail, expected):
    events = await world.run(_Client([_compacting(), _boundary("auto", anchor=None), *tail]))
    assert _types(events) == expected
    assert events[1]["item_id"] is None


def _reply(tokens, at):
    return {"type": "assistant", "timestamp": at, "message": {
        "role": "assistant", "usage": {"input_tokens": tokens}}}


@pytest.mark.asyncio
async def test_a_stored_reading_older_than_the_transcript_does_not_count(world):
    _stored_reading(world)
    path = world.transcript()
    path.write_text(json.dumps(_reply(90_000, "2099-01-01T00:00:00Z")) + "\n")   # gone on elsewhere
    events = await world.run(_Client([_result()]), resume=SID)
    assert _one(events, "result")["context_tokens"] == 90_000


@pytest.mark.asyncio
async def test_after_a_compaction_the_stored_reading_wins_over_the_clis_post_tokens(world):
    path = world.transcript()
    path.write_text("".join(json.dumps(row) + "\n" for row in (
        {"type": "system", "subtype": "compact_boundary", "uuid": "b", "timestamp": "2000-01-01T00:00:00Z",
         "compactMetadata": {"trigger": "manual", "preTokens": 9, "postTokens": 5_000}},
        _reply(0, "2099-01-01T00:00:00Z"))))          # "Compaction canceled." says nothing
    context_meter.remember(world.data, "claude", SID, tokens=39_000, model="opus")
    result = _one(await world.run(_Client([_result()]), resume=SID), "result")
    assert result["context_tokens"] == 39_000 and result["context_approx"] is False

    context_meter.drop(world.data, "claude", SID)
    context_meter.remember(world.data, "claude", "other", tokens=1, fixed=20_000, model="opus")
    result = _one(await world.run(_Client([_result()]), resume=SID), "result")
    assert result["context_tokens"] == 25_000 and result["context_approx"] is True


# ─────────────────────────────── when the CLI cannot say ─────────────────────────────────────

def _stored_reading(world, **kw):
    world.transcript(tokens=111)                 # a resume needs its transcript on disk
    context_meter.remember(world.data, "claude", SID, **{
        "tokens": 80_000, "window": 200_000, "compact": 167_000, "fixed": 20_000,
        "model": "opus", **kw})


async def _hang():
    await asyncio.sleep(30)


async def _boom():
    raise RuntimeError("control request failed")


@pytest.mark.asyncio
@pytest.mark.parametrize("usage", [None, _hang, _boom, {"junk": 1}],
                         ids=["no method", "hangs", "raises", "junk"])
async def test_without_an_answer_the_size_is_an_estimate(world, monkeypatch, usage):
    monkeypatch.setattr(_engine, "CONTEXT_USAGE_BOUNDARY_TIMEOUT_SEC", 0.02)
    monkeypatch.setattr(_engine, "CONTEXT_USAGE_LIMITS_TIMEOUT_SEC", 0.02)
    _stored_reading(world)
    events = await asyncio.wait_for(
        world.run(_Client(_manual_compaction(), usage=usage), prompt="/compact", resume=SID), 5)

    done = _one(events, "compact")
    assert done["post_tokens"] == 5_522 + 20_000 and done["post_approx"] is True
    assert done["pre_tokens"] == 29_623          # the CLI's own, not the stored size
    assert _one(events, "compact_start")["pre_tokens"] == 80_000
    result = _one(events, "result")
    assert result["context_tokens"] == 25_522 and result["context_approx"] is True
    assert result["context_window"] == 200_000   # the stored limits of this session
    stored = context_meter.recall(world.data, "claude", SID)
    assert (stored["tokens"], stored["approx"], stored["after_compact"]) == (25_522, True, None)
    assert stored["window"] == 200_000           # an estimate replaces no limits


@pytest.mark.asyncio
async def test_a_stored_reading_gives_the_old_size_and_limits_for_its_model_only(world):
    _stored_reading(world, model="sonnet")
    events = await world.run(_Client([_result()]), resume=None)
    assert _one(events, "result")["context_window"] is None     # another model's window

    _stored_reading(world)                                       # it wins over the transcript
    result = _one(await world.run(_Client([_result()]), resume=SID), "result")
    assert (result["context_tokens"], result["context_window"], result["context_fixed"]) \
        == (80_000, 200_000, 20_000)


@pytest.mark.asyncio
async def test_a_new_session_that_measured_nothing_reports_null_and_never_zero(world):
    events = await world.run(_Client([_result()]))
    assert _one(events, "context")["context_tokens"] is None
    assert _one(events, "result")["context_tokens"] is None


@pytest.mark.asyncio
async def test_the_window_before_the_cli_answers(world, monkeypatch):
    result = _one(await world.run(_Client([_assistant(1_000), _result()])), "result")
    assert result["context_window"] is None          # never a guess

    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "50k")
    events = await world.run(_Client([_assistant(1_000), _result()]))
    assert _one(events, "result")["context_window"] == 100_000     # the CLI's floor
    monkeypatch.setenv("CONTEXT_WINDOW", "300000")
    events = await world.run(_Client([_assistant(1_000), _result()]))
    assert _one(events, "result")["context_window"] == 300_000

    context_meter.remember(world.data, "claude", "other", tokens=5, window=400_000, model="opus")
    events = await world.run(_Client([_assistant(1_000), _result()]))
    assert events[0]["context_window"] == 400_000    # the model's last known one, from the start


@pytest.mark.asyncio
async def test_limits_are_asked_once_per_live_client_and_never_for_a_card(world):
    client = _Client([_assistant(1_000), _result()], [_assistant(2_000), _result()],
                     usage=_usage_answer())
    first = await world.run(client, persistent=True)
    second = await world.run(client, persistent=True)
    assert client.asked == 1
    assert first[0]["context_window"] is None            # not known yet
    assert _one(first, "result")["context_window"] == 100_000
    assert second[0]["context_window"] == 100_000        # kept on the live client
    assert _one(second, "result")["context_tokens"] == 2_000

    card = _Client([_assistant(1_000), _result()], usage=_usage_answer())
    await world.run(card, ephemeral=True)
    assert card.asked == 0


@pytest.mark.asyncio
async def test_a_local_run_keeps_its_own_window_and_has_no_cost_limits(world, monkeypatch):
    import ollama_backend
    monkeypatch.setattr(ollama_backend, "context_window", lambda model: 131_072)
    client = _Client([_assistant(1_000), _result()],
                     usage=_usage_answer(window=200_000, threshold=90_000))
    result = _one(await world.run(client, backend="ollama"), "result")
    assert result["context_window"] == 131_072
    assert result["context_compact_at"] == 90_000     # the CLI's point, inside our window
    assert result["context_warn_basis"] == "capacity"


@pytest.mark.asyncio
async def test_a_guessed_window_is_not_stored_as_the_models_limit(world, monkeypatch):
    monkeypatch.setenv("CONTEXT_WINDOW", "300000")        # the env fallback, not the CLI's answer
    await world.run(_Client(_manual_compaction()), prompt="/compact")
    assert context_meter.recall(world.data, "claude", SID)["window"] is None
    assert context_meter.model_limits(world.data, "claude", "opus") is None


@pytest.mark.asyncio
async def test_a_repeated_compacting_status_starts_once(world):
    events = await world.run(_Client([_compacting(), _compacting(), _status_failed(), _result()]))
    assert _types(events) == ["compact_start", "compact_failed", "context", "result"]


# ─────────────────────────────── the prompt cache ────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("ttl,seconds", [("1h", 3600), ("5m", 300), (None, None)])
async def test_the_result_carries_the_cache_lifetime(world, ttl, seconds):
    events = await world.run(_Client([_assistant(1_000, ttl=ttl), _result()]))
    assert _one(events, "result")["cache_ttl_sec"] == seconds


# ─────────────────────────────── sub-agents ──────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [{"parent_tool_use_id": "toolu_1"}, {"agent_id": "a1"}])
async def test_a_sub_agents_compaction_is_not_ours(world, marker):
    events = await world.run(_Client([
        _assistant(50_000),
        _system("status", status="compacting", **marker),
        _system("status", status=None, compact_result="failed", compact_error="x", **marker),
        _boundary("auto", **marker),
        _result()]))
    assert _types(events) == ["context", "text", "context", "result"]
    assert world.noted == [] and _one(events, "result")["context_tokens"] == 50_000


@pytest.mark.asyncio
async def test_a_sub_agents_size_goes_to_its_row_not_to_the_meter(world):
    started = TaskStartedMessage(
        subtype="task_started", data={}, task_id="t1", description="Review the diff", uuid="u",
        session_id=SID, tool_use_id="toolu_1", task_type="local_agent")
    progress = TaskProgressMessage(
        subtype="task_progress", data={}, task_id="t1", description="Reading", uuid="u",
        session_id=SID, usage={}, last_tool_name="Read")
    events = await world.run(_Client([
        _assistant(20_000), started, progress,
        _assistant(30_000, parent="toolu_1"),
        _assistant(30_900, parent="toolu_1"),     # moved too little
        _assistant(45_000, parent="toolu_1"),
        _result()]))

    sized = [e for e in events if e["type"] == "subagent" and "context_tokens" in e]
    assert [e["context_tokens"] for e in sized] == [30_000, 45_000]
    assert sized[0]["subtype"] == "progress" and sized[0]["task_type"] == "local_agent"
    assert sized[0]["task_id"] == "t1"
    assert (sized[0]["description"], sized[0]["last_tool_name"]) == ("Reading", "Read")
    assert [e["context_tokens"] for e in _of(events, "context")] == [20_000, 20_000]


# ─────────────────────────────── the turn dies while compacting ──────────────────────────────

def _died():
    return RuntimeError("the pipe broke")


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True], ids=["fresh", "live"])
async def test_a_dead_manual_compaction_is_not_an_error(world, persistent):
    world.transcript()
    events = await world.run(_Client([_compacting(), _died()]), prompt="/compact", resume=SID,
                             persistent=persistent)
    assert _types(events) == ["compact_start", "compact_failed", "context", "result"]
    assert events[1]["error"] == "the pipe broke" and events[1]["cancelled"] is False
    result = events[-1]
    assert result["context_tokens"] == 29_623 and result["session_id"] == SID
    assert result["is_error"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True], ids=["fresh", "live"])
async def test_a_dead_automatic_compaction_ends_before_the_error(world, persistent):
    events = await world.run(_Client([_compacting(), _died()]), persistent=persistent)
    assert _types(events) == ["compact_start", "compact_failed", "error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True], ids=["fresh", "live"])
async def test_a_terminated_process_while_compacting(world, persistent):
    def _killed():
        return ProcessError("terminated", exit_code=143)

    events = await world.run(_Client([_compacting(), _killed()]), prompt="/compact",
                             persistent=persistent)
    assert _types(events) == ["compact_start", "compact_failed", "context", "result"]
    assert events[1]["cancelled"] is True

    world.ctx["live_clients"] = {}
    events = await world.run(_Client([_compacting(), _killed()]), persistent=persistent)
    assert _types(events) == ["compact_start", "compact_failed"]


@pytest.mark.asyncio
async def test_a_turn_that_ends_while_compacting_closes_it(world):
    events = await world.run(_Client([_compacting(), _result()]), prompt="/compact")
    assert _types(events) == ["compact_start", "compact_failed", "context", "result"]

    events = await world.run(_Client([_compacting()]), prompt="/compact")    # no result at all
    assert _types(events) == ["compact_start", "compact_failed", "context", "result"]


# ─────────────────────────────── between turns ───────────────────────────────────────────────

async def _drain(world, messages, monkeypatch, state=None):
    calls = []

    def bg(session_key, phase, text=None, note=False, event=None):
        calls.append((phase, event if phase == "event" else text))

    monkeypatch.setattr(_engine, "_bg_run_cb", bg)
    client = _Client(messages)
    if state is not None:
        client._cardloop_context = state
    entry = _engine._LiveEntry(client=client, fingerprint="", last_used=0.0, idle_task=None,
                               session_key=KEY)
    await _engine._drain_between_turns(entry, world.ctx)
    return calls


def _state(tokens=60_000):
    state = _engine._ContextState(model="opus")
    state.session_id, state.tokens, state.window, state.fixed = SID, tokens, 100_000, FIXED
    return state


def _shape(calls):
    return [p if p != "event" else e["type"] for p, e in calls]


@pytest.mark.asyncio
async def test_a_compaction_between_turns_is_a_background_run(world, monkeypatch):
    calls = await _drain(world, [_compacting(), _status_success(), _boundary("auto", 67_100),
                                 _result()], monkeypatch, _state())
    assert _shape(calls) == ["start", "compact_start", "compact", "context", "context", "end"]
    start, done = calls[1][1], calls[2][1]
    assert start["pre_tokens"] == 60_000 and start["trigger"] == "auto"
    assert done["post_tokens"] == 5_522 + FIXED and done["post_approx"] is True
    assert done["item_id"] == "anchor-1"
    assert calls[3][1]["context_tokens"] == 5_522 + FIXED
    assert world.noted == [(KEY, "claude", done)]
    stored = context_meter.recall(world.data, "claude", SID)
    assert (stored["tokens"], stored["approx"]) == (5_522 + FIXED, True)


@pytest.mark.asyncio
async def test_a_failed_compaction_between_turns_closes_its_run(world, monkeypatch):
    calls = await _drain(world, [_compacting(), _status_failed(),
                                 _assistant(0, "Compaction canceled."), _result()],
                         monkeypatch, _state())
    assert _shape(calls) == ["start", "compact_start", "compact_failed",
                             "Compaction canceled." and "text", "end"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tail,error", [
    ([_result()], None),
    ([], "the CLI stream ended"),
    ([RuntimeError("reader broke")], "reader broke"),
], ids=["result", "stream end", "reader error"])
async def test_an_unfinished_compaction_between_turns_is_closed(world, monkeypatch, tail, error):
    calls = await _drain(world, [_compacting(), *tail], monkeypatch, _state())
    assert _shape(calls) == ["start", "compact_start", "compact_failed", "end"]
    assert calls[2][1]["error"] == error


@pytest.mark.asyncio
async def test_a_paused_drain_closes_an_open_compaction(world, monkeypatch):
    reached = asyncio.Event()

    async def _wait(client):
        reached.set()
        await asyncio.sleep(30)

    task = asyncio.ensure_future(_drain(world, [_compacting(), _wait], monkeypatch, _state()))
    await reached.wait()
    seen = []
    monkeypatch.setattr(_engine, "_bg_run_cb",
                        lambda sk, phase, text=None, note=False, event=None: seen.append((phase, event)))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # the callback was captured late on purpose: the drain reads the module's at call time
    assert _shape(seen) == ["compact_failed", "end"]
    assert seen[0][1]["cancelled"] is True


@pytest.mark.asyncio
async def test_a_background_turn_moves_the_meter_while_it_runs(world, monkeypatch):
    calls = await _drain(world, [_assistant(70_000, "one"), _assistant(70_000, "two"),
                                 _assistant(75_000, "three"), _result()], monkeypatch, _state())
    assert _shape(calls) == ["start", "context", "text", "text", "context", "text", "context",
                             "end"]
    assert [e["context_tokens"] for p, e in calls if p == "event"] == [70_000, 75_000, 75_000]


@pytest.mark.asyncio
async def test_a_turn_leaves_its_size_on_the_live_client_for_the_drain(world, monkeypatch):
    client = _Client([_assistant(42_000), _result()], usage=_usage_answer())
    await world.run(client, persistent=True)
    calls = await _drain(world, [_compacting(), _result()], monkeypatch, client._cardloop_context)
    assert calls[1][1]["pre_tokens"] == 42_000


# ─────────────────────────────── review findings ─────────────────────────────────────────────

def _summary_line():
    return UserMessage(content="This session is being continued ...", uuid="summary-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("tail,item_id", [
    ([_summary_line(), _result()], "summary-1"),
    ([_result()], None),
    ([], None),
    ([RuntimeError("broke")], None),
    ([ProcessError("terminated", exit_code=143)], None),
], ids=["summary", "result", "stream end", "error", "terminated"])
async def test_a_held_compaction_is_noted_once_with_the_id_it_goes_out_with(world, tail, item_id):
    events = await world.run(_Client([_compacting(), _boundary("auto", anchor=None), *tail]))
    assert [(a[1], a[2]["item_id"]) for a in world.noted] == [("claude", item_id)]
    assert world.noted[0][2] == _one(events, "compact")


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True], ids=["fresh", "live"])
async def test_a_turn_cancelled_while_a_compaction_is_held_still_notes_it(world, persistent):
    reached = asyncio.Event()

    async def _hang_here(client):
        reached.set()
        await asyncio.sleep(30)

    client = _Client([_compacting(), _boundary("auto", anchor=None), _hang_here])
    task = asyncio.ensure_future(world.run(client, persistent=persistent))
    await asyncio.wait_for(reached.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(world.noted) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True], ids=["fresh", "live"])
async def test_a_crashed_cli_ends_a_manual_compaction_without_an_error(world, persistent):
    world.transcript()
    client = _Client([_compacting(), ProcessError("boom", exit_code=1)])
    events = await world.run(client, prompt="/compact", resume=SID, persistent=persistent)
    assert _types(events) == ["compact_start", "compact_failed", "context", "result"]
    assert events[1]["cancelled"] is False and events[-1]["context_tokens"] == 29_623


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [{"parent_tool_use_id": "toolu_1"}, {"agent_id": "a1"}])
async def test_a_sub_agents_compaction_between_turns_is_ignored(world, monkeypatch, marker):
    calls = await _drain(world, [
        _system("status", status="compacting", **marker),
        _system("status", status=None, compact_result="failed", compact_error="x", **marker),
        _boundary("auto", **marker)], monkeypatch, _state())
    assert calls == [] and world.noted == []


@pytest.mark.asyncio
async def test_an_earlier_stop_does_not_mark_a_later_failure_as_cancelled(world):
    async def _stop(client):
        await client.interrupt()

    client = _Client([_stop, _result()],
                     [_compacting(), _status_failed("API Error: 529 overloaded"), _result()])
    await world.run(client, persistent=True)
    events = await world.run(client, prompt="/compact", persistent=True)
    assert _one(events, "compact_failed")["cancelled"] is False
