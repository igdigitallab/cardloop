"""What the operator and the ledger learn about how a turn went.

- The CLI can serve a turn on another model than the one asked for and reports it in a system
  message (`model_fallback`, `model_refusal_fallback`). The engine turns that into the
  `model_info` event the cockpit already draws as a fallback strip, and writes a timeline row.
- The usage ledger records how each turn ended (terminal reason, stop reason, error flag), and
  a turn that failed before any usage was reported leaves a timeline row instead of nothing.

The system-message payloads use the CLI's wire field names, taken from the bundled CLI 2.1.332
(original_model / fallback_model / trigger / scope / direction / api_refusal_category).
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


def _sys(subtype, **data):
    return SystemMessage(subtype=subtype, data={"type": "system", "subtype": subtype, **data})


def _result(**kw):
    base = dict(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                num_turns=1, session_id="sid")
    base.update(kw)
    return ResultMessage(**base)


async def _run(tmp_path, messages, timeline=None, ledger=None):
    events = []
    with patch.object(_engine, "ClaudeSDKClient", return_value=_FakeTurnClient(messages)), \
         patch.object(_engine, "_timeline_append_cb",
                      (lambda sk, row: timeline.append(row)) if timeline is not None else None), \
         patch.object(_engine, "append_usage_ledger",
                      (lambda row: ledger.append(row)) if ledger is not None else (lambda row: None)):
        async for ev in _engine.run_engine(project_name="t", cwd=str(tmp_path), prompt="hi",
                                           session_key="chat:outcome", model="fable", ctx=None):
            events.append(ev)
    return events


# ─────────────────────────── model fallback ───────────────────────────

@pytest.mark.asyncio
async def test_error_fallback_reaches_the_operator_and_the_timeline(tmp_path):
    timeline = []
    events = await _run(tmp_path, [
        _sys("model_fallback", trigger="overloaded", original_model="claude-fable-5-2",
             fallback_model="claude-opus-5-5", content="Switched to Opus 5.5"),
        _result(),
    ], timeline=timeline)
    info = [e for e in events if e["type"] == "model_info"]
    assert info == [{"type": "model_info", "requested": "claude-fable-5-2",
                     "served": "claude-opus-5-5", "fallback": True,
                     "reason": "overloaded", "scope": "session"}]
    assert {"kind": "model_fallback", "requested": "claude-fable-5-2", "served": "claude-opus-5-5",
            "reason": "overloaded", "scope": "session"} in timeline


@pytest.mark.asyncio
async def test_refusal_fallback_names_the_category_and_the_scope(tmp_path):
    session_wide = _sys("model_refusal_fallback", trigger="refusal", direction="retry",
                        scope="session", original_model="claude-opus-5-5",
                        fallback_model="claude-opus-5", api_refusal_category="bio")
    one_agent = _sys("model_refusal_fallback", trigger="refusal", direction="retry",
                     scope="local", original_model="claude-sonnet-5-5",
                     fallback_model="claude-sonnet-5", api_refusal_category="cyber")
    events = await _run(tmp_path, [session_wide, one_agent, _result()])
    info = [e for e in events if e["type"] == "model_info"]
    assert [(e["served"], e["reason"], e["scope"]) for e in info] == [
        ("claude-opus-5", "refusal: bio", "session"),
        ("claude-sonnet-5", "refusal: cyber, one sub-agent answer", "local"),
    ]


def test_scope_defaults_to_session_and_a_revert_is_not_a_fallback():
    older_cli = _sys("model_refusal_fallback", trigger="refusal", direction="sticky",
                     original_model="claude-opus-5-5", fallback_model="claude-opus-5")
    assert _engine._model_fallback_event(older_cli, "opus")["scope"] == "session"
    back = _sys("model_refusal_fallback", trigger="refusal", direction="revert",
                original_model="claude-opus-5-5", fallback_model="claude-opus-5")
    assert _engine._model_fallback_event(back, "opus") is None
    assert _engine._model_fallback_event(_sys("status", status="compacting"), "opus") is None
    assert _engine._model_fallback_event(_sys("model_fallback", trigger="overloaded"), "opus") is None


def test_requested_falls_back_to_the_alias_this_turn_asked_for():
    msg = _sys("model_fallback", trigger="server_error", fallback_model="claude-opus-5-5")
    assert _engine._model_fallback_event(msg, "fable")["requested"] == "fable"


# ─────────────────────────── how the turn ended ───────────────────────────

def _usage_message():
    return AssistantMessage(content=[TextBlock(text="done")], model="claude-fable-5-2",
                            usage={"input_tokens": 10, "cache_read_input_tokens": 90,
                                   "cache_creation_input_tokens": 0, "output_tokens": 5})


@pytest.mark.asyncio
async def test_ledger_row_says_how_the_turn_ended(tmp_path):
    ledger = []
    await _run(tmp_path, [_usage_message(),
                          _result(stop_reason="end_turn", terminal_reason="completed")],
               ledger=ledger)
    assert len(ledger) == 1
    row = ledger[0]
    assert (row["terminal_reason"], row["stop_reason"], row["is_error"], row["api_error_status"]) \
        == ("completed", "end_turn", False, None)
    assert row["context_tokens"] == 100


@pytest.mark.asyncio
async def test_a_turn_cut_at_max_turns_is_visible_in_the_ledger(tmp_path):
    ledger = []
    await _run(tmp_path, [_usage_message(),
                          _result(subtype="error_max_turns", is_error=True,
                                  terminal_reason="max_turns", stop_reason="tool_use")],
               ledger=ledger)
    assert (ledger[0]["terminal_reason"], ledger[0]["is_error"]) == ("max_turns", True)


@pytest.mark.asyncio
async def test_a_turn_that_failed_before_any_usage_leaves_a_timeline_row(tmp_path):
    ledger, timeline = [], []
    await _run(tmp_path, [_result(is_error=True, terminal_reason="api_error", api_error_status=529)],
               timeline=timeline, ledger=ledger)
    assert ledger == [], "no usage, no cost row"
    assert {"kind": "turn_failed", "terminal_reason": "api_error", "api_error_status": 529} in timeline


@pytest.mark.asyncio
async def test_a_clean_turn_without_usage_writes_nothing_extra(tmp_path):
    ledger, timeline = [], []
    await _run(tmp_path, [_result()], timeline=timeline, ledger=ledger)
    assert ledger == [] and not [r for r in timeline if r.get("kind") == "turn_failed"]
