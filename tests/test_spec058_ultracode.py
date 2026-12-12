"""
Tests for spec-058 v2: Ultracode mode (native Claude Code ultracode via --settings).

run_engine(ultracode=True) must:
  - pass settings=ULTRACODE_SETTINGS ({"ultracode": true}) so the CLI activates its NATIVE
    ultracode machinery (Workflow contract + standing opt-in reminders),
  - pass effort=ULTRACODE_EFFORT whatever the per-turn effort arg says. Until CLI 2.1.284 the
    flag pinned xhigh itself and the engine passed no effort; the flag is now "at any effort
    level", so a turn with no --effort ran at the CLI's default while the cockpit said xhigh,
  - queue the ULTRACODE_PROMPT complement (plus the roster note) in engine._turn_context for
    the prompt of THIS turn. It is NOT in system_prompt["append"]: the system prompt is recorded
    on a session's first request, so a session that began without ultracode would never see it
    and one that began with it would keep it after the toggle went off. It is queued once per
    session key until the toggle goes off (engine._ultracode_told), always for a fresh session
    or an ephemeral run.

run_engine(ultracode=False) (the default) must leave all three untouched.
"""
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import bot
import engine


@pytest.fixture(autouse=True)
def _clean_turn_state():
    """Per-turn context and the told-set are module state: keep every test independent."""
    for state in (engine._turn_context, engine._ultracode_told, engine._board_told):
        state.clear()
    yield
    for state in (engine._turn_context, engine._ultracode_told, engine._board_told):
        state.clear()


def _fake_client_capturing(captured: dict):
    """A ClaudeSDKClient stand-in that records the ClaudeAgentOptions it is built with and,
    at query() time (after run_engine queued it, before any hook could pop it), a copy of the
    blocks queued for the session's next prompt."""

    class FakeClient:
        def __init__(self, options):
            captured["opts"] = options

        async def query(self, prompt):
            _key = captured.get("key", "c:t")
            captured.setdefault("queued", []).append(
                list(engine._turn_context.get(_key, [])
                     or engine._turn_context.get(f"{_key}#ephemeral", [])))   # a card run's own slot
            # The CLI runs the UserPromptSubmit hooks before a prompt reaches the model; that
            # delivery is what marks the queued context as told.
            for matcher in (captured["opts"].hooks or {}).get("UserPromptSubmit", []):
                for hook in matcher.hooks:
                    await hook({"hook_event_name": "UserPromptSubmit", "prompt": prompt}, None, None)

        async def receive_response(self):
            return
            yield  # make it an async generator

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    return FakeClient


async def _drain_with_queue(tmp_path, **kwargs):
    """Run run_engine with the SDK mocked out; return (captured ClaudeAgentOptions, the blocks
    queued for the prompt at query() time — one list per query)."""
    captured: dict = {}
    model = kwargs.pop("model", "sonnet")
    key = kwargs.pop("session_key", "c:t")
    captured["key"] = key
    # a resume id is only honoured while its transcript exists: pretend it does
    with patch.object(engine, "ClaudeSDKClient", _fake_client_capturing(captured)), \
         patch.object(engine, "_transcript_exists", lambda *a, **k: True), \
         patch.object(engine, "running", {}), \
         patch.object(engine, "audit", lambda *a, **k: None):
        async for _ in bot.run_engine(
            project_name="test",
            cwd=str(tmp_path),
            prompt="hi",
            session_key=key,
            model=model,
            **kwargs,
        ):
            pass
    return captured.get("opts"), captured.get("queued", [])


async def _drain_run_engine(tmp_path, **kwargs):
    """Run run_engine with the SDK mocked out and return the captured ClaudeAgentOptions."""
    return (await _drain_with_queue(tmp_path, **kwargs))[0]


def _append_text(opts) -> str:
    sp = opts.system_prompt
    return sp.get("append", "") if isinstance(sp, dict) else str(sp)


def test_ultracode_settings_constant_is_native_switch():
    """ULTRACODE_SETTINGS is the inline JSON the CLI --settings flag accepts; it must flip the
    native `ultracode` settings key (the same switch as the interactive /effort ultracode).
    Guard: do NOT 'simplify' this to an effort value — headless mode rejects --effort ultracode."""
    import json
    assert hasattr(engine, "ULTRACODE_SETTINGS")
    parsed = json.loads(engine.ULTRACODE_SETTINGS)
    assert parsed == {"ultracode": True}


def test_ultracode_prompt_is_thin_complement():
    """ULTRACODE_PROMPT complements (never restates) the native contract: it names the local
    agent roster incl. the skeptic verifier, points at the Workflow tool with adversarial
    verification, and pins the cockpit reporting rule (full synthesis in the final message)."""
    assert hasattr(engine, "ULTRACODE_PROMPT")
    low = engine.ULTRACODE_PROMPT.lower()
    assert "ultracode" in low
    assert "workflow" in low
    assert "refute" in low or "verify" in low
    assert "executor" in low and "researcher" in low and "skeptic" in low
    assert "synthesis" in low
    # Must NOT reintroduce the old prompt-side contract bits that fight the native one.
    assert "~6 at once" not in low
    assert "you are in ultracode mode" not in low
    # Rewritten: no reports-on-disk / 5-line demand, no "prefer an authored Workflow".
    assert "final answer" not in low and "5 lines" not in low
    assert "prefer an authored workflow" not in low
    assert "on disk" not in low


def test_skeptic_agent_in_default_roster():
    """spec-058 v2 adds a read-only adversarial `skeptic` agent for workflow verify stages."""
    assert "skeptic" in engine.DEFAULT_AGENTS
    sk = engine.DEFAULT_AGENTS["skeptic"]
    assert "refute" in sk.prompt.lower()
    assert "Write" in (sk.disallowedTools or [])


@pytest.mark.asyncio
async def test_ultracode_on_activates_native_switch(tmp_path):
    """ultracode=True → settings=ULTRACODE_SETTINGS, effort=ULTRACODE_EFFORT; the complement
    rides with the turn (ULTRACODE_PROMPT + the roster note), not in the system prompt."""
    opts, queued = await _drain_with_queue(tmp_path, ultracode=True)
    assert opts is not None
    assert opts.settings == engine.ULTRACODE_SETTINGS, (
        f"native ultracode settings not passed: {opts.settings!r}"
    )
    assert opts.effort == engine.ULTRACODE_EFFORT == "xhigh", (
        f"ultracode must run at the effort the cockpit shows, got {opts.effort!r}"
    )
    assert engine.ULTRACODE_PROMPT not in _append_text(opts), (
        "ULTRACODE_PROMPT must no longer be part of the system prompt"
    )
    assert "Ultracode is on" not in _append_text(opts)
    assert len(queued) == 1
    assert any(engine.ULTRACODE_PROMPT in b for b in queued[0]), (
        f"ULTRACODE_PROMPT not queued for the prompt: {queued!r}"
    )
    note = engine._ultracode_roster_note(opts.agents)
    assert any(b == engine.ULTRACODE_PROMPT + "\n" + note for b in queued[0])
    assert "c:t" in engine._ultracode_told


@pytest.mark.asyncio
async def test_ultracode_overrides_an_explicit_effort(tmp_path):
    """ultracode=True runs at ULTRACODE_EFFORT even when the turn asked for another level: the
    think-mode ladder is greyed out while the toggle is on, and the pill shows this value."""
    opts = await _drain_run_engine(tmp_path, ultracode=True, effort="low")
    assert opts is not None
    assert opts.effort == engine.ULTRACODE_EFFORT, f"got {opts.effort!r}"
    assert opts.settings == engine.ULTRACODE_SETTINGS


@pytest.mark.asyncio
async def test_ultracode_off_is_noop(tmp_path):
    """ultracode=False (default) → no settings payload, no directive, effort honoured."""
    opts, queued = await _drain_with_queue(tmp_path, ultracode=False, effort="high")
    assert opts.settings is None, f"settings must stay None when ultracode=False: {opts.settings!r}"
    assert engine.ULTRACODE_PROMPT not in _append_text(opts), (
        f"ULTRACODE_PROMPT must NOT be injected when ultracode=False: {_append_text(opts)!r}"
    )
    assert not any(engine.ULTRACODE_PROMPT in b for q in queued for b in q), (
        f"ULTRACODE_PROMPT must NOT be queued when ultracode=False: {queued!r}"
    )
    assert "c:t" not in engine._ultracode_told
    assert opts.effort == "high", f"effort should be untouched, got {opts.effort!r}"


@pytest.mark.asyncio
async def test_ultracode_default_is_off(tmp_path):
    """Omitting ultracode entirely behaves like ultracode=False."""
    opts, queued = await _drain_with_queue(tmp_path, effort="medium")
    assert opts is not None
    assert opts.settings is None
    assert engine.ULTRACODE_PROMPT not in _append_text(opts)
    assert not any(engine.ULTRACODE_PROMPT in b for q in queued for b in q)
    assert opts.effort == "medium"


@pytest.mark.asyncio
async def test_ultracode_activates_for_opus_too(tmp_path):
    """ultracode is model-agnostic: an opus project gets the native switch too (verified live:
    the Workflow tool is served to claude-opus-4-8 and executes under the settings flag)."""
    opts, queued = await _drain_with_queue(tmp_path, model="opus", ultracode=True)
    assert opts.settings == engine.ULTRACODE_SETTINGS
    assert opts.effort == engine.ULTRACODE_EFFORT
    assert any(engine.ULTRACODE_PROMPT in b for b in queued[0])
    assert engine.ULTRACODE_PROMPT not in _append_text(opts)


@pytest.mark.asyncio
async def test_ultracode_on_fable_also_gets_the_delegation_paragraph(tmp_path):
    """DELEGATION_PROMPT carries no concurrency cap any more (the old conductor's "≤3–5" could
    fight ultracode's fan-out), so it is appended in ultracode runs too — in the system prompt,
    while the ultracode complement is not."""
    opts, queued = await _drain_with_queue(tmp_path, model="fable", ultracode=True)
    txt = _append_text(opts)
    assert engine._delegation_prompt(opts.agents) in txt
    assert engine.ULTRACODE_PROMPT not in txt
    assert any(engine.ULTRACODE_PROMPT in b for b in queued[0])
    assert "≤" not in engine.DELEGATION_PROMPT and "3–5" not in engine.DELEGATION_PROMPT


@pytest.mark.asyncio
async def test_delegation_still_injected_for_fable_without_ultracode(tmp_path):
    """Regression guard: plain fable (no ultracode) gets the delegation paragraph in the system
    prompt and no ultracode bits anywhere."""
    opts, queued = await _drain_with_queue(tmp_path, model="fable")
    txt = _append_text(opts)
    assert engine._delegation_prompt(opts.agents) in txt
    assert engine.ULTRACODE_PROMPT not in txt
    assert not any(engine.ULTRACODE_PROMPT in b for q in queued for b in q)
    assert opts.settings is None


@pytest.mark.asyncio
async def test_ultracode_complement_is_queued_once_per_session_until_toggled_off(tmp_path):
    """First ultracode turn of a session queues it; a resumed second ultracode turn on the same
    key does not; turning the toggle off forgets the key, so switching it on again queues it."""
    def has_complement(q):
        return any(engine.ULTRACODE_PROMPT in b for b in q)

    _, q1 = await _drain_with_queue(tmp_path, ultracode=True, resume_session_id=None)
    assert has_complement(q1[0])
    _, q2 = await _drain_with_queue(tmp_path, ultracode=True, resume_session_id="sess-1")
    assert not has_complement(q2[0]), "told already: a resumed turn must not repeat it"
    assert "c:t" in engine._ultracode_told
    _, q3 = await _drain_with_queue(tmp_path, ultracode=False, resume_session_id="sess-1")
    assert not has_complement(q3[0])
    assert "c:t" not in engine._ultracode_told
    _, q4 = await _drain_with_queue(tmp_path, ultracode=True, resume_session_id="sess-1")
    assert has_complement(q4[0]), "toggled off and on again: the model must be told again"


@pytest.mark.asyncio
async def test_ultracode_complement_is_always_queued_for_fresh_and_ephemeral_runs(tmp_path):
    """A fresh session (no resume id) and an ephemeral card run are never 'told already'."""
    engine._ultracode_told.add("c:t")
    _, q = await _drain_with_queue(tmp_path, ultracode=True, resume_session_id=None)
    assert any(engine.ULTRACODE_PROMPT in b for b in q[0]), "fresh session gets it again"
    engine._ultracode_told.clear()
    for _ in range(2):
        _, q = await _drain_with_queue(tmp_path, ultracode=True, resume_session_id="sess-1",
                                       ephemeral=True)
        assert any(engine.ULTRACODE_PROMPT in b for b in q[0])
    assert "c:t" not in engine._ultracode_told, "an ephemeral run leaves the record alone"


def test_user_prompt_hook_hands_over_queued_blocks_once():
    """The hook run_engine's blocks travel through: pops what is queued for ITS session key,
    joins the blocks with a blank line, and returns {} when nothing is queued."""
    import asyncio
    hook = engine._make_user_prompt_hook("c:hook")
    engine._turn_context["c:hook"] = ["one", "two"]
    engine._turn_context["c:other"] = ["not mine"]
    out = asyncio.run(hook({}, None, None))
    assert out == {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                          "additionalContext": "one\n\ntwo"}}
    assert engine._turn_context == {"c:other": ["not mine"]}
    assert asyncio.run(hook({}, None, None)) == {}


# ───────── crossSessionInbound: inbound peer messages are a setting, not a given ─────────
#
# The CLI gates inbound cross-session messages behind `crossSessionInbound` (values: accept /
# hold / refuse — the bundled CLI's own strings; at "hold" it records the message for the
# operator instead of handing it to the model). Cardloop never set it, which is why a delivery
# from another session could only be discovered after the fact in the transcript.

def test_inbound_policy_absent_by_default_keeps_settings_byte_identical(monkeypatch):
    monkeypatch.setattr(engine, "CROSS_SESSION_INBOUND", "")
    assert engine._compose_settings(False) is None, "no flag at all on a stock install"
    assert engine._compose_settings(True) == engine.ULTRACODE_SETTINGS


def test_inbound_policy_rides_the_same_settings_json(monkeypatch):
    import json as _json
    monkeypatch.setattr(engine, "CROSS_SESSION_INBOUND", "hold")
    off = _json.loads(engine._compose_settings(False))
    assert off == {"crossSessionInbound": "hold"}, "works without ultracode"
    on = _json.loads(engine._compose_settings(True))
    assert on == {"ultracode": True, "crossSessionInbound": "hold"}, "and alongside it"


def test_only_the_cli_s_own_values_are_accepted():
    """A typo must not reach the CLI as a setting — it would be silently ignored there."""
    assert engine._CROSS_SESSION_INBOUND_VALUES == {"accept", "hold", "refuse"}
