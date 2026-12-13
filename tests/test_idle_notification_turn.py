"""The first message after a restart must be answered in its own turn.

Resuming a session whose background task died with the old process, the CLI reports the task
stopped and closes an idle turn for that notification BEFORE it runs the operator's prompt.
`receive_response()` stops at the first ResultMessage, so the engine used to end the operator's
turn on that idle result: no answer, and the real answer arrived later through the drain as a
"while you were away" background run (2026-12-13).

The message sequence below is the one the real CLI 2.1.346 produced in a probe (resume after
`sleep 300` was started with run_in_background in the previous process). The fake client
stops at every ResultMessage exactly like the SDK's `receive_response()` and continues from the
same stream when called again.
"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import engine as _engine
from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock
from claude_agent_sdk.types import TaskNotificationMessage


class _SdkLikeClient:
    """One shared stream; `receive_response()` ends after a ResultMessage, like the SDK."""

    def __init__(self, messages):
        self._messages = list(messages)
        self.receive_calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def query(self, prompt):
        pass

    async def receive_response(self):
        self.receive_calls += 1
        while self._messages:
            m = self._messages.pop(0)
            yield m
            if isinstance(m, ResultMessage):
                return


def _init():
    return SystemMessage(subtype="init", data={"type": "system", "subtype": "init",
                                               "session_id": "sid", "model": "claude-fable-5-2"})


def _stopped_notification():
    return TaskNotificationMessage(
        subtype="task_notification",
        data={"type": "system", "subtype": "task_notification", "task_id": "bxct6a8mv",
              "status": "stopped"},
        task_id="bxct6a8mv", status="stopped", output_file="/tmp/out", summary="sleep 300",
        uuid="u-n", session_id="sid", tool_use_id="toolu_x")


def _idle_result(**kw):
    base = dict(subtype="success", duration_ms=1, duration_api_ms=0, is_error=False,
                num_turns=0, session_id="sid", result="", usage={"input_tokens": 0},
                origin={"kind": "task-notification"}, uuid="r-idle")
    base.update(kw)
    return ResultMessage(**base)


def _real_result(text="PONG", **kw):
    base = dict(subtype="success", duration_ms=1880, duration_api_ms=2888, is_error=False,
                num_turns=1, session_id="sid", result=text, stop_reason="end_turn",
                terminal_reason="completed", uuid="r-real")
    base.update(kw)
    return ResultMessage(**base)


def _say(text):
    return AssistantMessage(content=[TextBlock(text=text)], model="claude-fable-5-2")


async def _run(tmp_path, client):
    events = []

    async def _go():
        with patch.object(_engine, "ClaudeSDKClient", return_value=client), \
             patch.object(_engine, "_timeline_append_cb", None), \
             patch.object(_engine, "append_usage_ledger", lambda row: None):
            async for ev in _engine.run_engine(project_name="t", cwd=str(tmp_path), prompt="hi",
                                               session_key="chat:idle", model="fable", ctx=None):
                events.append(ev)

    await asyncio.wait_for(_go(), timeout=10)
    return events


def _texts(events):
    return [e.get("text") for e in events if e["type"] == "text" and not e.get("note")]


@pytest.mark.asyncio
async def test_the_answer_after_a_resume_lands_in_the_operators_own_turn(tmp_path):
    client = _SdkLikeClient([_stopped_notification(), _init(), _idle_result(), _init(),
                             _say("PONG"), _real_result()])
    events = await _run(tmp_path, client)
    results = [e for e in events if e["type"] == "result"]
    assert _texts(events) == ["PONG"]
    assert len(results) == 1
    assert results[0]["origin"] is None and results[0]["duration_ms"] == 1880
    # The turn ended on the real result: nothing is left for the drain to show as a bg run.
    assert client._messages == []


@pytest.mark.asyncio
async def test_a_notification_turn_that_answered_is_not_skipped(tmp_path):
    # The CLI can answer the operator inside an injected notification turn; that result
    # carries the notification's origin and must still end the turn.
    answered = _real_result(text="done", origin={"kind": "task-notification"})
    client = _SdkLikeClient([_say("done"), answered, _say("next turn"), _real_result()])
    events = await _run(tmp_path, client)
    assert _texts(events) == ["done"]
    assert [e["type"] for e in events].count("result") == 1
    assert len(client._messages) == 2


@pytest.mark.asyncio
async def test_an_idle_result_after_the_model_spoke_ends_the_turn(tmp_path):
    client = _SdkLikeClient([_say("partial"), _idle_result(), _say("later"), _real_result()])
    events = await _run(tmp_path, client)
    assert _texts(events) == ["partial"]
    assert [e["type"] for e in events].count("result") == 1
    assert len(client._messages) == 2


@pytest.mark.asyncio
async def test_an_error_notification_result_is_not_skipped(tmp_path):
    client = _SdkLikeClient([_idle_result(is_error=True), _say("later"), _real_result()])
    events = await _run(tmp_path, client)
    assert _texts(events) == []
    assert [e["type"] for e in events].count("result") == 1
    assert len(client._messages) == 2


@pytest.mark.asyncio
async def test_a_stream_that_closes_after_the_idle_result_still_ends_the_turn(tmp_path):
    client = _SdkLikeClient([_stopped_notification(), _idle_result()])
    events = await _run(tmp_path, client)
    results = [e for e in events if e["type"] == "result"]
    assert len(results) == 1 and results[0]["origin"] == {"kind": "task-notification"}
    assert client.receive_calls == 2


def test_only_the_exact_idle_signature_matches():
    assert _engine._is_idle_notification_result(_idle_result())
    assert not _engine._is_idle_notification_result(_idle_result(num_turns=1))
    assert not _engine._is_idle_notification_result(_idle_result(origin=None))
    assert not _engine._is_idle_notification_result(_idle_result(origin={"kind": "human"}))
    assert not _engine._is_idle_notification_result(_idle_result(is_error=True))
    assert not _engine._is_idle_notification_result(_idle_result(terminal_reason="aborted_streaming"))
    assert not _engine._is_idle_notification_result(_idle_result(terminal_reason="aborted_tools"))
    assert not _engine._is_idle_notification_result(_idle_result(result="something"))
    assert _engine._is_idle_notification_result(_idle_result(terminal_reason="completed"))
    assert not _engine._is_idle_notification_result(_say("x"))


@pytest.mark.asyncio
async def test_a_model_mismatch_is_said_once_even_with_two_inits(tmp_path):
    def _init_on(model):
        return SystemMessage(subtype="init", data={"type": "system", "subtype": "init",
                                                   "session_id": "sid", "model": model})
    client = _SdkLikeClient([_stopped_notification(), _init_on("claude-opus-5-5"), _idle_result(),
                             _init_on("claude-opus-5-5"), _say("PONG"), _real_result()])
    events = await _run(tmp_path, client)
    assert [e["type"] for e in events].count("model_info") == 1
