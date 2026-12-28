"""
Unit tests for e2e_fake_engine.py (spec-072).

Fast, no browser, no subprocess — drives the async generator directly and checks
its event contract matches engine.run_engine's real schema (see engine.py's
"ENGINE (async event generator)" docstring): {type: text_delta|text|tool|result|error}.

Part of the default suite (not marked e2e) — this module ships production code
(wired into bot.py._build_ctx when E2E_FAKE_ENGINE=1) and deserves regular coverage,
independent of the (opt-in, browser-driven) tests/e2e/ Playwright suite.

spec-102: every script adds a `context` event before its first output and before its result.
"""
import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import context_meter  # noqa: E402
import e2e_fake_engine  # noqa: E402
import transcript_stats  # noqa: E402


@pytest.fixture(autouse=True)
def _fast_timing(monkeypatch, tmp_path):
    """Shrinks the module's per-chunk/gap delays so this file doesn't slow down the
    default suite — the actual timing values aren't what these tests verify.

    Also sandboxes $HOME: run_engine's transcript bookkeeping (_append_transcript)
    writes to Path.home()/.claude/projects/... (the same place the real SDK CLI
    writes conversation history — see the module docstring). Path.home() reads the
    HOME env var, so without this override these tests would write fake transcript
    files into the OPERATOR'S REAL ~/.claude/projects/ on whatever machine runs the
    suite — exactly the kind of prod-data leak this project's tests must never do.
    """
    monkeypatch.setattr(e2e_fake_engine, "_DELTA_GAP_SEC", 0.01)
    monkeypatch.setattr(e2e_fake_engine, "_SLOW_GAP_SEC", 0.05)
    monkeypatch.setenv("HOME", str(tmp_path))


async def _collect(prompt: str, **kwargs):
    events = []
    kwargs.setdefault("cwd", "/tmp")
    async for event in e2e_fake_engine.run_engine(
        project_name="p", prompt=prompt, session_key="k", **kwargs
    ):
        events.append(event)
    return events


async def test_e2e_text_scenario():
    events = await _collect("e2e:text")
    types = [e["type"] for e in events]
    assert types == ["context", "text_delta", "text_delta", "text_delta", "text", "context", "result"]
    assert events[-3]["text"] == "Hello, this is a scripted e2e reply."
    assert events[-1]["type"] == "result"
    assert events[-1]["session_id"]


async def test_e2e_tool_scenario():
    events = await _collect("e2e:tool")
    types = [e["type"] for e in events]
    assert types == ["context", "tool", "text_delta", "text", "context", "result"]
    assert events[1]["name"] == "Bash"
    assert events[1]["input"]["command"] == "echo e2e"


async def test_e2e_slow_scenario_has_a_gap():
    import time
    t0 = time.monotonic()
    events = await _collect("e2e:slow")
    elapsed = time.monotonic() - t0
    types = [e["type"] for e in events]
    assert types == ["context", "text_delta", "text_delta", "text", "context", "result"]
    assert elapsed >= e2e_fake_engine._SLOW_GAP_SEC
    assert events[3]["text"] == "starting slow scenario... done after the long silence."


async def test_e2e_hold_scenario_keeps_the_turn_running(monkeypatch):
    """e2e:hold streams one delta up front, then holds the turn open. The Playwright
    stop-button specs need that window; here we only assert the shape + that the wait
    happens AFTER the first delta (a client must see the turn as alive, not silent)."""
    import time
    monkeypatch.setattr(e2e_fake_engine, "_HOLD_SEC", 0.4)
    t0 = time.monotonic()
    events = await _collect("e2e:hold")
    elapsed = time.monotonic() - t0
    types = [e["type"] for e in events]
    assert types == ["context", "text_delta", "text_delta", "text", "context", "result"]
    assert events[1]["text"].startswith("holding")
    assert elapsed >= 0.4


async def test_e2e_error_scenario():
    events = await _collect("e2e:error")
    assert len(events) == 1
    assert events[0]["type"] == "error"
    assert isinstance(events[0]["exc"], Exception)


async def test_e2e_default_scenario():
    events = await _collect("anything unscripted")
    types = [e["type"] for e in events]
    assert types == ["context", "text_delta", "text", "context", "result"]
    assert "anything unscripted" in events[2]["text"]


async def test_e2e_resume_session_id_is_reused():
    """Mirrors the real engine's resume semantics: passing resume_session_id echoes
    it back verbatim (the cockpit uses this to keep sid stable across a chat's turns)."""
    events = await _collect("e2e:text", resume_session_id="existing-sid-123")
    result = events[-1]
    assert result["session_id"] == "existing-sid-123"


async def test_e2e_fresh_session_id_when_no_resume():
    events_a = await _collect("e2e:text")
    events_b = await _collect("e2e:text")
    assert events_a[-1]["session_id"] != events_b[-1]["session_id"]


async def test_e2e_writes_a_real_shaped_transcript(tmp_path):
    """webapp.py:api_project_session_history reads ~/.claude/projects/<slug>/<sid>.jsonl
    directly (the real SDK CLI's transcript store) — a post-turn hydrate (queue drain,
    poll, reload) treats it as authoritative. Without this file the cockpit would wipe
    the visible chat to empty once the turn is no longer "live" in the SSE buffer."""
    project_cwd = str(tmp_path / "project")
    events = await _collect("e2e:tool", cwd=project_cwd)
    sid = events[-1]["session_id"]

    transcript = e2e_fake_engine._transcript_path(project_cwd, sid)
    assert transcript.is_file()
    lines = [json.loads(l) for l in transcript.read_text().splitlines() if l.strip()]
    assert [l["type"] for l in lines] == ["user", "assistant"]
    assert lines[0]["message"]["content"] == "e2e:tool"
    blocks = lines[1]["message"]["content"]
    assert {"type": "tool_use", "name": "Bash"}.items() <= blocks[0].items()
    assert blocks[-1] == {"type": "text", "text": "e2e tool scenario done for k"}


async def test_e2e_accepts_full_run_engine_kwargs():
    """Same call shape as a real cockpit call site (webapp.py) — must not TypeError
    on any of the real run_engine's keyword arguments."""
    events = await _collect(
        "e2e:text",
        model="sonnet",
        system_prompt={"type": "preset", "preset": "claude_code"},
        env={"FOO": "bar"},
        resume_session_id=None,
        agents=None,
        skip_conductor_prompt=True,
        ctx={},
        ephemeral=False,
        output_format=None,
        effort="medium",
        ultracode=False,
        entrypoint="chat",
        disallowed_tools_extra=None,
    )
    assert events[-1]["type"] == "result"


# ─────────────────────────── spec-102: context and compaction ───────────────────────────


async def _scripted(tmp_path, monkeypatch, prompt, **kwargs):
    """(events, transcript path) of one turn, with the pauses shrunk."""
    monkeypatch.setattr(e2e_fake_engine, "_COMPACT_SEC", 0.05)
    cwd = str(tmp_path / "project")
    events = await _collect(prompt, cwd=cwd, **kwargs)
    sid = events[-1]["session_id"]
    return events, e2e_fake_engine._transcript_path(cwd, sid)


def _ctx(tmp_path, noted):
    return {"DATA": tmp_path, "MODELS": {}, "running": {"k": True},
            "note_compaction": lambda *a: noted.append(a)}


async def test_a_session_grows_and_a_reload_shows_the_same_size(tmp_path, monkeypatch):
    first, path = await _scripted(tmp_path, monkeypatch, "e2e:text")
    second, _ = await _scripted(tmp_path, monkeypatch, "e2e:text",
                                resume_session_id=first[-1]["session_id"])
    assert [first[-1]["context_tokens"], second[-1]["context_tokens"]] == [42_000, 45_000]
    assert first[-2] == {"type": "context", **{k: first[-1][k] for k in first[-2] if k != "type"}}
    assert transcript_stats.stats(path)["context_tokens"] == 45_000
    assert first[-1]["fresh_tokens"] + first[-1]["cache_read_tokens"] == 42_000


async def test_compact_reports_the_compaction_and_writes_what_the_cli_writes(tmp_path, monkeypatch):
    noted: list = []
    big, path = await _scripted(tmp_path, monkeypatch, "e2e:bigctx", ctx=_ctx(tmp_path, noted))
    assert big[-1]["context_tokens"] == 612_000
    sid = big[-1]["session_id"]
    events, _ = await _scripted(tmp_path, monkeypatch, "/compact", resume_session_id=sid,
                                ctx=_ctx(tmp_path, noted))
    assert [e["type"] for e in events] == ["compact_start", "compact", "context", "context", "result"]
    done = events[1]
    assert (done["pre_tokens"], done["post_tokens"], done["post_approx"]) == (612_000, 72_000, False)
    assert events[-1]["context_tokens"] == 72_000 and events[-1]["fresh_tokens"] == 0
    assert [(a[0], a[1], a[2]["item_id"]) for a in noted] == [("k", "claude", done["item_id"])]
    stats = transcript_stats.stats(path)
    (found,) = stats["compactions"]
    assert (found["anchor"], found["pre"], found["post_cli"]) == (done["item_id"], 612_000, 14_000)
    record = context_meter.recall(tmp_path, "claude", sid)
    assert (record["tokens"], record["after_compact"]) == (72_000, 72_000)
    assert record["ts"] * 1000 >= transcript_stats._ts_ms(found["ts"]), "a reload trusts the stored size"


async def test_stop_ends_a_compaction_as_cancelled_and_keeps_the_size(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, [])
    monkeypatch.setattr(e2e_fake_engine, "_COMPACT_SEC", 5.0)
    events = []
    async for event in e2e_fake_engine.run_engine(
            project_name="p", cwd=str(tmp_path), prompt="/compact", session_key="k",
            resume_session_id="s-stop", ctx=ctx):
        events.append(event)
        if event["type"] == "compact_start":
            asyncio.get_running_loop().call_later(
                0.05, lambda: asyncio.ensure_future(ctx["running"]["k"].interrupt()))
    assert [e["type"] for e in events] == ["compact_start", "compact_failed", "context", "result"]
    assert events[1]["cancelled"] is True and events[-1]["context_tokens"] == 42_000
    assert ctx["running"]["k"] is True, "the slot is handed back"


@pytest.mark.parametrize("prompt,trigger", [("/compact e2e:compactfail", "manual"),
                                            ("e2e:compactfail", "auto")])
async def test_compactfail_starts_and_fails(tmp_path, monkeypatch, prompt, trigger):
    events, _ = await _collect_compaction(tmp_path, monkeypatch, prompt)
    start, failed = [e for e in events if e["type"].startswith("compact")]
    assert (start["type"], failed["type"]) == ("compact_start", "compact_failed")
    assert (start["trigger"], failed["trigger"], failed["cancelled"]) == (trigger, trigger, False)
    assert events[-1]["type"] == "result"
    assert events[-1]["context_tokens"] == 42_000


async def _collect_compaction(tmp_path, monkeypatch, prompt):
    return await _scripted(tmp_path, monkeypatch, prompt, ctx=_ctx(tmp_path, []))


async def test_autocompact_compacts_between_a_tool_and_the_answer(tmp_path, monkeypatch):
    events, path = await _scripted(tmp_path, monkeypatch, "e2e:autocompact", ctx=_ctx(tmp_path, []))
    assert [e["type"] for e in events if e["type"] != "context"] == \
        ["tool", "compact_start", "compact", "text_delta", "text", "result"]
    assert events[0]["context_tokens"] == 42_000 and events[-1]["context_tokens"] == 72_000
    stats = transcript_stats.stats(path)
    assert stats["context_tokens"] == 72_000 and stats["compactions"][0]["post_real"] == 72_000


async def test_the_first_turn_after_a_compaction_is_the_compacted_size(tmp_path, monkeypatch):
    """History reads the size after a compaction off that request: it must match the live event,
    and a later compaction in the same turn must not rewrite the earlier one's."""
    ctx = _ctx(tmp_path, [])
    big, path = await _scripted(tmp_path, monkeypatch, "e2e:bigctx", ctx=ctx)
    sid = big[-1]["session_id"]
    await _scripted(tmp_path, monkeypatch, "/compact", resume_session_id=sid, ctx=ctx)
    # a failed `/compact` makes no request, so the next one is still the first after the compaction
    await _scripted(tmp_path, monkeypatch, "/compact e2e:compactfail", resume_session_id=sid, ctx=ctx)
    after, _ = await _scripted(tmp_path, monkeypatch, "e2e:autocompact", resume_session_id=sid, ctx=ctx)
    assert after[0]["context_tokens"] == 72_000
    assert [c["post_real"] for c in transcript_stats.stats(path)["compactions"]] == [72_000, 72_000]
    later, _ = await _scripted(tmp_path, monkeypatch, "e2e:text", resume_session_id=sid, ctx=ctx)
    assert later[-1]["context_tokens"] == 75_000
