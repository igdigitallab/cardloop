"""Progress notes: the commentary a model writes between tool calls.

On Opus 5.5, Sonnet 5.5 and Fable a note longer than a sentence or two comes back as a `thinking`
block; the CLI asks for `thinking.display: "updates"`, under which a thinking block with text IS
such a note and a reasoning block is empty. The engine used to read only text and tool blocks, so
the cockpit showed tool chips and silence where the terminal kept narrating.

Covered here:
- engine.run_engine: a note becomes a `text` event flagged `note`, in block order; an empty
  thinking block yields nothing; PROGRESS_NOTES=0 and a non-Claude backend turn it off;
- the sub-agent lane and the between-turns drain surface notes too;
- the history parser turns a note line into a flagged assistant row (Claude models only), and
  "the agent's last message" is never a note;
- the chat and card consumers show a note and keep it out of the collected answer.
"""
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).parent))  # sibling test kit (test_spec029_streaming)

import engine as _engine
import webapp as _webapp
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
)
from test_spec029_streaming import (  # noqa: E402 - shared chat-SSE test kit
    _auth_headers,
    _make_app,
    _make_chat_ctx,
    _read_sse_events,
    project_dir,  # noqa: F401 - fixture
)

NOTE = "Two of the five tests fail on the date parser; reading it before touching the fix."


class _FakeTurnClient:
    """A ClaudeSDKClient stand-in that replays a fixed message list for one turn."""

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


def _result():
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                         is_error=False, num_turns=1, session_id="sid")


def _asst(*blocks, model="claude-opus-5-5", parent=None):
    return AssistantMessage(content=list(blocks), model=model, parent_tool_use_id=parent)


async def _run(tmp_path, messages, **kwargs):
    events = []
    with patch.object(_engine, "ClaudeSDKClient", return_value=_FakeTurnClient(messages)):
        async for ev in _engine.run_engine(
            project_name="t", cwd=str(tmp_path), prompt="hi",
            session_key="chat:progress-notes", model="opus", ctx=None, **kwargs,
        ):
            events.append(ev)
    return events


# ─────────────────────────── engine: the foreground turn ───────────────────────────

@pytest.mark.asyncio
async def test_note_is_a_flagged_text_event_in_block_order(tmp_path):
    # The CLI sends one assistant message per content block; the order is the model's.
    events = await _run(tmp_path, [
        _asst(ThinkingBlock(thinking=NOTE, signature="s1")),
        _asst(ToolUseBlock(id="t1", name="Bash", input={"command": "pytest -q"})),
        _asst(TextBlock(text="Fixed: the parser read the month as the day.")),
        _result(),
    ])
    shown = [(e["type"], e.get("text"), e.get("note")) for e in events if e["type"] in ("text", "tool")]
    assert shown == [
        ("text", NOTE, True),
        ("tool", None, None),
        ("text", "Fixed: the parser read the month as the day.", None),
    ]


@pytest.mark.asyncio
async def test_reasoning_block_returned_empty_yields_nothing(tmp_path):
    events = await _run(tmp_path, [
        _asst(ThinkingBlock(thinking="", signature="s1")),
        _asst(ThinkingBlock(thinking="   \n", signature="s2")),
        _asst(TextBlock(text="answer")),
        _result(),
    ])
    assert [e.get("text") for e in events if e["type"] == "text"] == ["answer"]


@pytest.mark.asyncio
async def test_switch_off_drops_notes(tmp_path, monkeypatch):
    monkeypatch.setattr(_engine, "PROGRESS_NOTES", False)
    events = await _run(tmp_path, [
        _asst(ThinkingBlock(thinking=NOTE, signature="s1")),
        _asst(TextBlock(text="answer")),
        _result(),
    ])
    assert [e.get("text") for e in events if e["type"] == "text"] == ["answer"]


def test_a_thinking_block_is_a_note_only_with_text():
    assert _engine._progress_note(ThinkingBlock(thinking=f"  {NOTE}\n", signature="s")) == NOTE
    assert _engine._progress_note(ThinkingBlock(thinking="", signature="s")) is None
    assert _engine._progress_note(TextBlock(text="not a note")) is None
    assert _engine._progress_note(ToolUseBlock(id="t", name="Bash", input={})) is None


def test_notes_are_for_the_claude_backend_only():
    """Behind a local backend a thinking block is the model's raw reasoning, not a note."""
    import inspect
    src = inspect.getsource(_engine.run_engine)
    assert "_surface_notes = PROGRESS_NOTES and not backend" in src
    drain = inspect.getsource(_engine._drain_between_turns)
    assert "PROGRESS_NOTES and not entry.backend and _progress_note(blk)" in drain


# ─────────────────────────── engine: sub-agent lane ───────────────────────────

def test_subagent_notes_reach_the_lane_and_empty_ones_do_not():
    msg = _asst(
        ThinkingBlock(thinking="", signature="s0"),
        ThinkingBlock(thinking=NOTE, signature="s1"),
        ToolUseBlock(id="t1", name="Bash", input={}),
        TextBlock(text="report"),
        model="claude-sonnet-5-5", parent="tu-1",
    )
    events = _engine._subagent_text_events(msg, {"tu-1": "task-A"}, {})
    assert [e["text"] for e in events] == [NOTE, "report"]
    assert all(e["type"] == "subagent" and e["subtype"] == "text" for e in events)


def test_subagent_notes_respect_the_switch(monkeypatch):
    monkeypatch.setattr(_engine, "PROGRESS_NOTES", False)
    msg = _asst(ThinkingBlock(thinking=NOTE, signature="s1"), TextBlock(text="report"),
                model="claude-sonnet-5-5", parent="tu-1")
    events = _engine._subagent_text_events(msg, {"tu-1": "task-A"}, {})
    assert [e["text"] for e in events] == ["report"]


def test_subagent_notes_are_off_behind_a_local_backend():
    msg = _asst(ThinkingBlock(thinking="raw reasoning", signature="s"), TextBlock(text="report"),
                model="qwen3.8:27b", parent="tu-1")
    events = _engine._subagent_text_events(msg, {"tu-1": "task-A"}, {}, notes=False)
    assert [e["text"] for e in events] == ["report"]


def test_a_chatty_agents_notes_cannot_use_up_the_cap_its_report_needs():
    tool_to_task, counts = {"tu-1": "task-A"}, {}
    for i in range(_engine.SUBAGENT_TEXT_MAX_BLOCKS + 10):
        _engine._subagent_text_events(
            _asst(ThinkingBlock(thinking=f"note {i}", signature="s"), model="claude-sonnet-5-5",
                  parent="tu-1"), tool_to_task, counts)
    final = _engine._subagent_text_events(
        _asst(TextBlock(text="the report"), model="claude-sonnet-5-5", parent="tu-1"),
        tool_to_task, counts)
    assert [e["text"] for e in final] == ["the report"]
    assert counts[("note", "task-A")] == _engine.SUBAGENT_TEXT_MAX_BLOCKS


# ─────────────────────────── engine: autonomous (between-turns) runs ───────────────────────────

class _DrainClient:
    def __init__(self, messages):
        self._messages = messages

    async def receive_messages(self):
        for m in self._messages:
            yield m


@pytest.mark.asyncio
async def test_autonomous_turn_surfaces_notes_with_the_flag(monkeypatch):
    calls = []

    def bg_cb(session_key, phase, text=None, note=False):
        calls.append((phase, text, note))

    monkeypatch.setattr(_engine, "_bg_run_cb", bg_cb)
    entry = _engine._LiveEntry(
        client=_DrainClient([
            _asst(ThinkingBlock(thinking=NOTE, signature="s1")),
            _asst(TextBlock(text="Collected both reports.")),
            _result(),
        ]),
        fingerprint="f", last_used=0.0, idle_task=None, session_key="chat:drain-notes",
    )
    await _engine._drain_between_turns(entry, None)
    assert calls == [("start", None, False), ("text", NOTE, True),
                     ("text", "Collected both reports.", False), ("end", None, False)]


@pytest.mark.asyncio
async def test_autonomous_turn_on_a_local_backend_shows_no_notes(monkeypatch):
    calls = []
    monkeypatch.setattr(_engine, "_bg_run_cb",
                        lambda sk, phase, text=None, note=False: calls.append((phase, text, note)))
    entry = _engine._LiveEntry(
        client=_DrainClient([_asst(ThinkingBlock(thinking="raw reasoning", signature="s"),
                                   TextBlock(text="done"), model="qwen3.8:27b"), _result()]),
        fingerprint="f", last_used=0.0, idle_task=None, session_key="chat:drain-local",
        backend="ollama",
    )
    await _engine._drain_between_turns(entry, None)
    assert [c for c in calls if c[0] == "text"] == [("text", "done", False)]


# ─────────────────────────── history: what a reload shows ───────────────────────────

def _line(*blocks, model="claude-opus-5-5"):
    return {"type": "assistant", "timestamp": "2026-12-11T10:00:00.000Z",
            "message": {"role": "assistant", "model": model, "content": list(blocks)}}


def test_history_note_line_is_a_flagged_assistant_row():
    row = _webapp._history_line_msg(_line({"type": "thinking", "thinking": NOTE, "signature": "s"}))
    assert row["role"] == "assistant" and row["text"] == NOTE and row["note"] is True
    assert row["tools"] == []


def test_history_empty_thinking_line_is_still_no_row():
    assert _webapp._history_line_msg(_line({"type": "thinking", "thinking": "", "signature": "s"})) is None


def test_history_text_line_is_not_flagged():
    row = _webapp._history_line_msg(_line({"type": "text", "text": "answer"}))
    assert row["text"] == "answer" and "note" not in row


def test_history_note_next_to_text_or_tools_keeps_the_text_and_no_flag():
    row = _webapp._history_line_msg(_line(
        {"type": "thinking", "thinking": NOTE, "signature": "s"},
        {"type": "text", "text": "answer"}))
    assert row["text"] == f"{NOTE}\nanswer" and "note" not in row
    row = _webapp._history_line_msg(_line(
        {"type": "thinking", "thinking": NOTE, "signature": "s"},
        {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "ls"}}))
    assert row["text"] == NOTE and len(row["tools"]) == 1 and "note" not in row


def test_history_thinking_of_a_local_model_is_not_a_note():
    assert _webapp._history_line_msg(_line(
        {"type": "thinking", "thinking": "raw chain of thought", "signature": "s"},
        model="qwen3.8:27b-q4_K_M")) is None


@pytest.mark.parametrize("model,is_note", [
    ("claude-opus-5-5", True), ("claude-sonnet-5-5", True), ("claude-fable-5-2", True),
    ("claude-haiku-5-5", True), ("claude-opus-6", True),          # a newer generation keeps its notes
    ("claude-opus-4-6", False), ("claude-sonnet-4-6", False),     # summarized reasoning lived there
    ("claude-haiku-4-5", False), ("claude-3-7-sonnet", False),
    ("", False), (None, False),
])
def test_only_note_writing_generations_have_their_thinking_text_shown(model, is_note):
    assert _webapp._model_writes_notes(model) is is_note


def test_history_switch_off(monkeypatch):
    monkeypatch.setattr(_webapp, "_PROGRESS_NOTES", False)
    assert _webapp._history_line_msg(_line({"type": "thinking", "thinking": NOTE, "signature": "s"})) is None


def test_the_agents_last_message_is_never_a_note(tmp_path):
    """A turn cut off after a note: the handoff quotes the last real reply, not the note."""
    p = tmp_path / "s.jsonl"
    rows = [
        {"type": "user", "timestamp": "2026-12-11T10:00:00.000Z",
         "message": {"role": "user", "content": "fix the parser"}},
        _line({"type": "text", "text": "Found it: month and day are swapped."}),
        _line({"type": "thinking", "thinking": NOTE, "signature": "s"}),
        _line({"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "pytest"}}),
    ]
    p.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    _ts, user, agent = _webapp._transcript_tail(p, messages=True)
    assert user["text"] == "fix the parser"
    assert agent["text"] == "Found it: month and day are swapped."


# ─────────────────────────── consumers: shown, never part of the answer ───────────────────────────

async def test_chat_stream_carries_the_flag(aiohttp_client, tmp_path, project_dir):
    async def fake_engine(**kwargs):
        yield {"type": "text", "text": NOTE, "note": True}
        yield {"type": "tool", "name": "Bash", "input": {"command": "pytest -q"}}
        yield {"type": "text", "text": "All five pass now."}
        yield {"type": "result", "session_id": "s-notes", "context_tokens": 10}

    ctx = _make_chat_ctx(tmp_path, project_dir, run_engine=fake_engine)
    client = await aiohttp_client(_make_app(ctx))
    resp = await client.post("/api/projects/myproject/chat", json={"prompt": "Test"},
                             headers=_auth_headers(ctx))
    events = await _read_sse_events(resp)
    texts = [(e["text"], e.get("note")) for e in events if e.get("type") == "text"]
    assert texts == [(NOTE, True), ("All five pass now.", None)]


def test_answer_collectors_skip_notes():
    """The chat reconciler input, a card's sidecar answer and a deferred run's result are built
    from text events; a progress note must be shown but never counted as the answer."""
    src = Path(_webapp.__file__).read_text(encoding="utf-8")
    # one guarded append per collector: direct chat, card run, deferred run
    assert src.count('if event.get("note"):') >= 3
    for collector in ("_chat_answer_parts.append(event[\"text\"])", "answer_parts.append(event[\"text\"])"):
        idx = src.index(collector)
        guard = src.rfind('if event.get("note"):', 0, idx)
        assert 0 <= idx - guard < 600, f"{collector} is not behind the note guard"


def test_background_run_preview_is_never_a_note(monkeypatch):
    sk = "chat:bg-preview"
    monkeypatch.setattr(_webapp, "_WEBAPP_CTX", None)
    published = []
    monkeypatch.setattr(_webapp, "_bus_publish", lambda *a, **k: published.append(a[1]))
    monkeypatch.setattr(_webapp, "_timeline_append", lambda *a, **k: None)
    _webapp._bg_run_event(sk, "start")
    _webapp._bg_run_event(sk, "text", NOTE, note=True)
    _webapp._bg_run_event(sk, "text", "Both reports collected.")
    _webapp._bg_run_event(sk, "end")
    texts = [e for e in published if e.get("type") == "text"]
    assert [(e["text"], e.get("note")) for e in texts] == [(NOTE, True), ("Both reports collected.", None)]
    end = next(e for e in published if e.get("kind") == "run_end")
    assert end["preview"] == "Both reports collected."
