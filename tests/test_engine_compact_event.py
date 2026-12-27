"""The CLI's `compact_boundary` system message becomes a `compact` engine event.

A native compaction replaces the conversation with a summary in the SAME session — the CLI's own
auto-compaction (possibly in the middle of a turn) or a `/compact`. Before this event the engine
dropped the message: the feed learned of it only after a reload, and the context meter kept the
pre-compaction size (a `/compact` turn has no assistant message, and a mid-turn compaction left
the turn's MAX usage at the peak before it). Wire shape measured on CLI 2.1.353 (2026-12-19):
`{"subtype": "compact_boundary", "compact_metadata": {"trigger", "pre_tokens", "post_tokens", …}}`.

The sizes and the rest of the compaction events: tests/test_engine_context_events.py (spec-102).
"""
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import engine as _engine
from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock


class _FakeTurnClient:
    def __init__(self, messages):
        self._messages = messages

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def query(self, prompt):
        pass

    async def receive_response(self):
        for m in self._messages:
            yield m


def _boundary(trigger, pre, post):
    return SystemMessage(subtype="compact_boundary", data={
        "type": "system", "subtype": "compact_boundary", "session_id": "sid",
        "compact_metadata": {"trigger": trigger, "pre_tokens": pre, "post_tokens": post,
                             "cumulative_dropped_tokens": pre - post}})


def _assistant(prompt_tokens):
    return AssistantMessage(content=[TextBlock(text="ok")], model="claude-opus-5-5",
                            usage={"input_tokens": 10, "cache_read_input_tokens": prompt_tokens - 10,
                                   "cache_creation_input_tokens": 0, "output_tokens": 5})


def _result():
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                         num_turns=1, session_id="sid")


async def _run(tmp_path, messages, timeline, noted=None):
    events = []
    ctx = {"running": {}, "DATA": tmp_path,
           "note_compaction": lambda *a: (noted if noted is not None else []).append(a)}
    with patch.object(_engine, "ClaudeSDKClient", return_value=_FakeTurnClient(messages)), \
         patch.object(_engine, "_timeline_append_cb", lambda sk, row: timeline.append(row)), \
         patch.object(_engine, "append_usage_ledger", lambda row: None):
        async for ev in _engine.run_engine(project_name="t", cwd=str(tmp_path), prompt="/compact",
                                           session_key="chat:compact", model="opus", ctx=ctx):
            events.append(ev)
    return events


@pytest.mark.asyncio
async def test_a_manual_compact_reaches_the_feed_the_server_and_the_meter(tmp_path):
    timeline, noted = [], []
    events = await _run(tmp_path, [_boundary("manual", 612_000, 14_500), _result()], timeline, noted)
    compact = {"type": "compact", "trigger": "manual", "pre_tokens": 612_000, "post_tokens": 14_500,
               "post_approx": True, "duration_ms": None, "item_id": None}
    assert [e for e in events if e["type"] == "compact"] == [compact]
    # The server writes the timeline row now (spec-102 §6.3); the engine only tells it.
    assert noted == [("chat:compact", "claude", compact)]
    assert [r for r in timeline if r.get("kind") == "session_compacted"] == []
    # No assistant message in a /compact turn: the size the turn reports is the one after it.
    result = next(e for e in events if e["type"] == "result")
    assert result["context_tokens"] == 14_500


@pytest.mark.asyncio
async def test_a_mid_turn_auto_compaction_does_not_report_the_peak_before_it(tmp_path):
    events = await _run(tmp_path, [
        _assistant(966_000),                       # the turn grows to the threshold
        _boundary("auto", 967_100, 21_000),        # the CLI compacts mid-turn
        _assistant(48_000), _assistant(52_000),    # and goes on from the summary
        _result(),
    ], timeline=[])
    result = next(e for e in events if e["type"] == "result")
    assert result["context_tokens"] == 52_000


def test_only_compact_boundary_is_a_compact_event_and_bad_sizes_are_dropped():
    status = SystemMessage(subtype="status", data={"type": "system", "subtype": "status",
                                                   "status": "compacting"})
    assert _engine._compact_event(status) is None
    odd = SystemMessage(subtype="compact_boundary", data={
        "subtype": "compact_boundary", "compact_metadata": {"pre_tokens": "lots", "post_tokens": True}})
    assert _engine._compact_event(odd) == {
        "type": "compact", "trigger": "auto", "pre_tokens": None, "post_tokens": None,
        "post_approx": True, "duration_ms": None, "item_id": None}
