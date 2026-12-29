"""
A run that has the client to itself (a board card) lasts until its WORK is over (engine._whole_run).

Its turn may end on "I started an agent and will report back". The CLI starts the next turn itself when
the agent is done, but the client is closed after the run and takes what runs on it along: a card used
to end on that sentence (measured on CLI 2.1.354: moved to Review after 42 s, the agent and everything
that was to follow it lost). The messages below are the ones the real CLI sends in that case.
"""
import asyncio
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import bot
import engine
import webapp
from claude_agent_sdk import ProcessError
from claude_agent_sdk.types import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TextBlock,
)


def _started(task_id: str, task_type: str = "local_agent") -> TaskStartedMessage:
    return TaskStartedMessage(
        subtype="task_started", data={}, task_id=task_id, description=f"work of {task_id}",
        uuid="u1", session_id="s1", task_type=task_type)


def _ended(task_id: str, status: str = "completed") -> TaskNotificationMessage:
    return TaskNotificationMessage(
        subtype="task_notification", data={}, task_id=task_id, status=status,
        output_file=None, summary="done", uuid="u2", session_id="s1")


def _running(*tasks) -> SystemMessage:
    return SystemMessage(subtype="background_tasks_changed", data={"tasks": [
        {"task_id": tid, "task_type": kind, "description": f"work of {tid}"} for tid, kind in tasks]})


def _asks() -> SystemMessage:
    return SystemMessage(subtype="status", data={"status": "requesting"})


def _init() -> SystemMessage:
    return SystemMessage(subtype="init", data={"session_id": "s1"})


def _says(text: str) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model="claude-sonnet-5-6")


def _result(duration: int = 1, **kw) -> ResultMessage:
    return ResultMessage(subtype="success", duration_ms=duration, duration_api_ms=1, is_error=False,
                         num_turns=1, session_id="s1", **kw)


def _client(events: dict, turn, later):
    """A ClaudeSDKClient whose first turn is `turn`; `later` is what the CLI says after it: messages,
    numbers for the seconds it is silent, an exception for its death."""

    class FakeClient:
        def __init__(self, options):
            self.options = options
            events["client"] = self

        async def query(self, prompt):
            pass

        async def interrupt(self):
            await asyncio.sleep(0.2)
            events["interrupted"] = not events.get("closed")

        async def receive_response(self):
            for m in turn:
                yield m

        async def receive_messages(self):
            events["read_on"] = True
            for m in later:
                if isinstance(m, (int, float)):
                    await asyncio.sleep(m)
                elif isinstance(m, Exception):
                    raise m
                else:
                    yield m
            await asyncio.sleep(3600)       # like the real one, the stream stays open

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            events["closed"] = True
            return False

    return FakeClient


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    monkeypatch.setattr(engine, "_WORK_POLL_SEC", 0.02)
    monkeypatch.setattr(engine, "OWN_TURN_DUE_SEC", 0.3)


async def _run(turn, later, events=None, on_event=None, ephemeral=True):
    events = {} if events is None else events
    rows: list = []
    with patch.object(engine, "ClaudeSDKClient", _client(events, turn, later)), \
         patch.object(engine, "running", {}), \
         patch.object(engine, "audit", lambda *a, **k: None), \
         patch.object(engine, "_monitor_update_cb", lambda k, d, only_existing=False: rows.append(dict(d))):
        out = []
        async for ev in bot.run_engine(project_name="t", cwd="/tmp", prompt="hi", session_key="c:t",
                                       model="sonnet", ephemeral=ephemeral):
            out.append(ev)
            if on_event:
                await on_event(ev, events)
    assert events["closed"]
    return out, rows, events


def _texts(out) -> list:
    return [e["text"] for e in out if e["type"] == "text"]


def _results(out) -> list:
    return [e for e in out if e["type"] == "result"]


AGENT = [_started("a1"), _running(("a1", "local_agent"))]
ITS_END = [_ended("a1"), _running(), _init(), _asks()]


async def test_a_run_without_background_work_ends_with_its_turn():
    out, _, events = await _run([_says("All done."), _result()], [_ended("never")])
    assert _texts(out) == ["All done."] and len(_results(out)) == 1
    assert "read_on" not in events


async def test_nothing_is_due_after_a_turn_that_asked_nobody():
    """`/compact` opens with `init` and asks the model nothing the stream would show."""
    _, _, events = await _run([_init(), _result()], [])
    assert "read_on" not in events


@pytest.mark.parametrize("ephemeral", [True, False])
async def test_the_run_goes_on_until_the_agent_is_done_and_answered(ephemeral):
    """The card's own words from the live run: the first turn ends on a promise."""
    out, rows, _ = await _run(
        [*AGENT, _says("I started an agent and will report back."), _result()],
        [0.1, *ITS_END, _says("HERON: everything is done."), _result(duration=7)], ephemeral=ephemeral)
    assert _texts(out) == ["I started an agent and will report back.", "HERON: everything is done."]
    assert len(_results(out)) == 1 and out[-1]["type"] == "result", "one run, one result, at its end"
    assert out[-1]["duration_ms"] >= 100, "the time of the whole run, not of its last turn"
    assert any(r["id"] == "a1" and r["status"] == "done" for r in rows)


async def test_silence_does_not_end_the_wait(monkeypatch):
    """A read that times out must not close the stream: it did after 30 s, and the agent died."""
    monkeypatch.setattr(engine, "CARD_LINGER_MAX_SEC", 0.05)      # the bound of a shell, not of an agent
    out, _, _ = await _run([*AGENT, _result()], [0.5, *ITS_END, _says("HERON"), _result()])
    assert _texts(out) == ["HERON"]


async def test_an_agent_the_turn_itself_waits_for_is_not_background_work():
    out, _, events = await _run([_started("a1"), _ended("a1"), _says("HERON"), _result()], [])
    assert _texts(out) == ["HERON"] and "read_on" not in events


async def test_the_answer_to_an_agent_that_ended_with_the_turn_is_waited_for():
    """Nothing runs any more, but the model has not been told: the CLI starts a turn on it."""
    out, _, _ = await _run([*AGENT, _asks(), _says("waiting"), _ended("a1"), _running(), _result()],
                           [0.1, _init(), _asks(), _says("HERON"), _result()])
    assert _texts(out) == ["waiting", "HERON"]


async def test_an_agent_the_turn_has_already_taken_in_is_not_waited_for():
    out, _, events = await _run([*AGENT, _ended("a1"), _running(), _asks(), _says("HERON"), _result()], [])
    assert _texts(out) == ["HERON"] and "read_on" not in events


async def test_a_background_command_gives_the_model_its_turn():
    shell = ("sh1", "local_bash")
    out, _, _ = await _run([_started(*shell), _running(shell), _says("tests are running"), _result()],
                           [0.1, _ended("sh1"), _running(), _init(), _asks(), _says("HERON"), _result()])
    assert _texts(out) == ["tests are running", "HERON"]


async def test_a_server_left_behind_does_not_hold_the_run_for_ever(monkeypatch):
    monkeypatch.setattr(engine, "CARD_LINGER_MAX_SEC", 0.2)
    shell = ("sh1", "local_bash")
    began = time.monotonic()
    out, rows, _ = await _run([_started(*shell), _running(shell), _says("Done."), _result()], [])
    assert 0.2 <= time.monotonic() - began < 3
    assert _texts(out)[0] == "Done." and "work of sh1" in _texts(out)[1], "the reviewer is told what was stopped"
    assert out[-1]["type"] == "result" and "unfinished" not in out[-1], "a server is no unfinished work"
    assert any(r["id"] == "sh1" and r["status"] == "failed" for r in rows)


async def test_a_task_the_cli_no_longer_lists_is_not_waited_for():
    """Its end was never reported (some notifications do not arrive) and no turn comes about it."""
    shell = ("sh1", "local_bash")
    began = time.monotonic()
    a_sub_agent = AssistantMessage(content=[TextBlock(text="aside")], model="m", parent_tool_use_id="tool-1")
    out, _, _ = await _run([_started(*shell), _running(shell), _says("Done."), _result()],
                           [a_sub_agent, 0.1, _running()])
    assert _texts(out) == ["Done."] and time.monotonic() - began < 3


async def test_an_agent_that_never_reports_back_is_given_up_as_unfinished(monkeypatch):
    monkeypatch.setattr(engine, "OWN_TURN_SILENT_SEC", 0.2)
    out, _, _ = await _run([*AGENT, _says("I will report back"), _result()], [])
    assert "work of a1" in _texts(out)[1] and out[-1]["unfinished"] is True


async def test_stop_ends_the_wait():
    async def stop(ev, events):
        if ev["type"] == "text":
            asyncio.get_running_loop().call_later(
                0.1, lambda: asyncio.ensure_future(events["client"].interrupt()))

    began = time.monotonic()
    out, rows, events = await _run([*AGENT, _says("waiting"), _result()], [], on_event=stop)
    assert time.monotonic() - began < 3
    assert events["interrupted"], "closed before the CLI answered: the Stop request then hangs for a minute"
    assert _texts(out) == ["waiting"], "the operator knows what they stopped"
    assert [r["status"] for r in rows if r["id"] == "a1"][-1] == "stopped", "a stop is not a completion: it wakes nobody"


async def test_a_spent_limit_ends_the_run_at_once():
    out, _, events = await _run([*AGENT, _result(api_error_status=429)], [5, *ITS_END])
    assert "read_on" not in events and _results(out)[0]["api_error_status"] == 429


@pytest.mark.parametrize("ephemeral", [True, False])
@pytest.mark.parametrize("code", [137, 143])
async def test_a_cli_that_dies_during_the_wait_does_not_take_the_finished_turn_along(ephemeral, code):
    """An OOM kill, say. The turn's result carries the session id: without it a new chat forgot its
    first turn, and the agent's row stayed `running`."""
    out, rows, _ = await _run([*AGENT, _says("I will report back"), _result()],
                              [0.05, ProcessError("killed", exit_code=code)], ephemeral=ephemeral)
    assert [e["session_id"] for e in _results(out)] == ["s1"] and not [e for e in out if e["type"] == "error"]
    assert "died while the run waited" in _texts(out)[1] and "work of a1" in _texts(out)[2]
    assert out[-1]["unfinished"] is True
    assert [r["status"] for r in rows if r["id"] == "a1"][-1] == "failed"


async def test_dying_on_the_answer_to_the_agent_is_unfinished_too():
    out, _, _ = await _run([*AGENT, _says("I will report back"), _result()],
                           [0.05, *ITS_END, ProcessError("killed", exit_code=137)])
    assert len(_texts(out)) == 2 and "died" in _texts(out)[1] and out[-1]["unfinished"] is True


async def test_a_follow_up_turn_that_goes_silent_is_unfinished(monkeypatch):
    """Its agent had reported, so nothing was open any more: the card was filed as done."""
    monkeypatch.setattr(engine, "OWN_TURN_SILENT_SEC", 0.3)
    out, _, _ = await _run([*AGENT, _says("I will report back"), _result()],
                           [0.05, *ITS_END, _says("the agent is done, now I fix the bug")])
    assert "went silent" in _texts(out)[2] and out[-1]["unfinished"] is True


async def test_a_cli_that_ends_on_stop_has_not_failed():
    async def stop(ev, events):
        if ev["type"] == "text":
            await events["client"].interrupt()

    out, _, _ = await _run([*AGENT, _says("waiting"), _result()], [ProcessError("terminated", exit_code=143)],
                           on_event=stop)
    assert _texts(out) == ["waiting"] and "unfinished" not in out[-1]


async def test_the_result_survives_a_stream_that_closes():
    events: dict = {}
    fake = _client(events, [*AGENT, _says("waiting"), _result()], [])

    async def nothing(self):
        return
        yield

    fake.receive_messages = nothing
    with patch.object(engine, "ClaudeSDKClient", fake), patch.object(engine, "running", {}), \
         patch.object(engine, "audit", lambda *a, **k: None):
        out = [ev async for ev in bot.run_engine(project_name="t", cwd="/tmp", prompt="hi", session_key="c:t",
                                                 model="sonnet", ephemeral=True)]
    assert len(_results(out)) == 1


# ── a card's work is nobody else's ────────────────────────────────────────────────────────────

def _row(monkeypatch, card: bool) -> list:
    woken: list = []
    monkeypatch.setattr(webapp, "_monitors", {})
    monkeypatch.setattr(webapp, "_schedule_completion_wake", lambda key, rec: woken.append(rec["id"]))
    webapp._monitor_update("c:t", {"id": "a1", "kind": "agent", "status": "running", "label": "x",
                                   "session_id": "s-card", **({"card": True} if card else {})})
    return woken


def test_a_finished_agent_of_a_card_does_not_wake_a_chat(monkeypatch):
    """Its chat is not known, so the wake went to whatever chat was on screen."""
    woken = _row(monkeypatch, card=True)
    webapp._monitor_update("c:t", {"id": "a1", "status": "done"}, only_existing=True)
    assert woken == []


def test_a_finished_agent_of_a_chat_still_does(monkeypatch):
    woken = _row(monkeypatch, card=False)
    webapp._monitor_update("c:t", {"id": "a1", "status": "done"}, only_existing=True)
    assert woken == ["a1"]


def test_no_chat_waits_for_an_agent_of_a_card(monkeypatch):
    class Entry:
        client, chat_id, connected_at = None, "", 0.0

    _row(monkeypatch, card=True)
    assert webapp._client_tasks("c:t", Entry()) == []
    _row(monkeypatch, card=False)
    assert [r["id"] for r in webapp._client_tasks("c:t", Entry())] == ["a1"]


def test_the_chats_client_does_not_judge_an_agent_of_a_card(monkeypatch):
    """Its task list has never known that agent, which looked like "gone from the CLI task list"."""
    monkeypatch.setattr(webapp, "_monitors", {})
    for mid, extra in (("a1", {"card": True}), ("a2", {})):
        webapp._monitor_update("c:t", {"id": mid, "kind": "agent", "status": "running", "stream": True, **extra})
    assert list(webapp._running_stream_agents("c:t")) == ["a2"]


async def test_the_engine_says_which_work_is_a_cards():
    _, rows, _ = await _run([*AGENT, _result()], [*ITS_END, _says("x"), _result()], ephemeral=True)
    assert next(r for r in rows if r["id"] == "a1" and r["status"] == "running")["card"] is True
    _, rows, _ = await _run([*AGENT, _result()], [*ITS_END, _says("x"), _result()], ephemeral=False)
    assert "card" not in next(r for r in rows if r["id"] == "a1" and r["status"] == "running")


@pytest.mark.parametrize("ephemeral", [True, False])
async def test_a_shell_of_a_card_is_marked_too(ephemeral):
    """Shells and monitors are known from the tool's own answer, not from the stream."""
    async def starts_one(ev, events):
        if ev["type"] == "text":
            for matcher in events["client"].options.hooks["PostToolUse"]:
                for hook in matcher.hooks:
                    await hook({"tool_name": "Bash", "tool_response": {"backgroundTaskId": "sh1"}, "session_id": "s1",
                                "tool_input": {"command": "npm run dev", "run_in_background": True}}, None, None)

    _, rows, _ = await _run([_says("go"), _result()], [], on_event=starts_one, ephemeral=ephemeral)
    assert next(r for r in rows if r["id"] == "sh1").get("card", False) is ephemeral


async def _card(tmp_path, monkeypatch, events) -> "tuple[list, str]":
    """Runs a board card on an engine that says `events` (an exception is raised). -> (the columns it
    is in afterwards, its report)"""
    import board
    cwd = tmp_path / "p"
    cwd.mkdir()
    (cwd / "TASKS.md").write_text("## Backlog\n- [ ] do it <!--ops:abc123-->\n")
    project = {"id": "p", "name": "p", "cwd": str(cwd), "session_key": "c:t", "git_enabled": False}

    async def engine_(**kwargs):
        for ev in events:
            if isinstance(ev, Exception):
                raise ev
            if ev["type"] == "row":
                webapp._monitor_update("c:t", {"id": "a1", "kind": "agent", "status": "running", "card": True})
            else:
                yield ev

    ctx = {"run_engine": engine_, "running": {}, "sessions": {}, "topics": {}, "DATA": tmp_path / "data"}
    ctx["DATA"].mkdir()
    monkeypatch.setattr(webapp, "_DEFERRED_FILE", None)
    started = await webapp._start_card_run(ctx, None, project, "abc123")
    assert started["started"]
    for _ in range(200):
        await asyncio.sleep(0.02)
        if not ctx["running"]:
            break
    _, _, columns = board._load_board(str(cwd))
    return ([k for k, cards in columns.items() if any(c["id"] == "abc123" for c in cards)],
            (ctx["DATA"] / "runs" / "abc123.md").read_text())


@pytest.mark.parametrize("end, column, why", [
    ({}, "review", None),
    ({"unfinished": True}, "failed", "background work"),
    ({"api_error_status": 429}, "failed", "usage limit"),
    ({"api_error_status": 429, "unfinished": True}, "failed", "usage limit"),
    ({"api_error_status": 529}, "failed", "HTTP 529"),
    (None, "failed", "without a result"),       # the engine takes a SIGTERM for a shutdown and says nothing
])
async def test_a_card_that_was_cut_off_is_not_done(tmp_path, monkeypatch, end, column, why):
    """In Review with a clean outcome the janitor would archive it as finished."""
    result = [] if end is None else [{"type": "result", "session_id": "s", **end}]
    columns, report = await _card(tmp_path, monkeypatch, [{"type": "text", "text": "I will report back"}, *result])
    assert columns == [column] and "I will report back" in report
    reasons = ("background work", "usage limit", "HTTP 529", "without a result")
    assert [w for w in reasons if w in report] == ([why] if why else [])


async def test_no_row_of_a_card_outlives_its_run(tmp_path, monkeypatch):
    """Killed in its first turn, a card left its agent `running`; Stop agents then told the NEXT card, or
    the chat, to stop."""
    monkeypatch.setattr(webapp, "_monitors", {})
    columns, _ = await _card(tmp_path, monkeypatch, [{"type": "row"}, RuntimeError("exit code 137")])
    assert columns == ["failed"] and webapp._monitors["c:t"]["a1"]["status"] == "failed"
