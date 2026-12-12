"""spec-100: what Cardloop puts in front of the model, and where.

Three facts shape the layer and each has a test here:

1. The system prompt is recorded on a session's first request and re-sent unchanged afterwards
   (SystemPromptPreset.snapshot). So it may hold only what stays true for a session's life;
   the board and a toggled mode travel with the turn they concern (UserPromptSubmit hook).
2. A sub-agent has its own system prompt. What every sub-agent must know — its last message
   is its whole result — is handed over by the CLI to all of them (roster roles and built-in
   types alike), not repeated in each role file.
3. A sub-agent's last message can come back empty. The SubagentStop hook sends it back once.
"""
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import engine as _engine
from claude_agent_sdk import ResultMessage

SK = "chat:spec100"


class _HookedClient:
    """Stands in for the CLI: records the options, and on query() runs the UserPromptSubmit
    hooks the way the CLI does before a prompt reaches the model."""

    last = None

    def __init__(self, options):
        self.options = options
        self.context = []       # one entry per prompt: the additionalContext it arrived with
        _HookedClient.last = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def query(self, prompt):
        got = None
        for matcher in (self.options.hooks or {}).get("UserPromptSubmit", []):
            for hook in matcher.hooks:
                out = await hook({"hook_event_name": "UserPromptSubmit", "prompt": prompt}, None, None)
                got = (out.get("hookSpecificOutput") or {}).get("additionalContext") or got
        self.context.append(got)

    async def receive_response(self):
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                            is_error=False, num_turns=1, session_id="sid-1")


@pytest.fixture(autouse=True)
def _clean_turn_state(monkeypatch, tmp_path_factory):
    # The roster under test is the shipped one: an operator's own role overrides
    # (~/.claude-ops/roles) must not leak into what these tests read.
    monkeypatch.setenv("CARDLOOP_ROLES_DIR", str(tmp_path_factory.mktemp("no-global-roles")))
    for store in (_engine._turn_context, _engine._board_told, _engine._ultracode_told):
        store.clear()
    yield
    for store in (_engine._turn_context, _engine._board_told, _engine._ultracode_told):
        store.clear()


async def _run(cwd, **kwargs):
    kwargs.setdefault("model", "opus")
    kwargs.setdefault("session_key", SK)
    with patch.object(_engine, "ClaudeSDKClient", _HookedClient), \
         patch.object(_engine, "audit", lambda *a, **k: None), \
         patch.object(_engine, "_transcript_exists", lambda cwd, sid: True):
        async for _ in _engine.run_engine(project_name="t", cwd=str(cwd), prompt="hi", ctx=None, **kwargs):
            pass
    return _HookedClient.last


def _append(client) -> str:
    return client.options.system_prompt.get("append") or ""


def _board(cwd: Path, text: str) -> None:
    (cwd / "TASKS.md").write_text(text, encoding="utf-8")


# ─────────────────────────── the system prompt: only what stays true ───────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["opus", "sonnet", "fable", "haiku"])
async def test_every_model_gets_the_same_cockpit_text_and_no_orchestrator_identity(tmp_path, model):
    text = _append(await _run(tmp_path, model=model))
    assert text.startswith(_engine.DEFAULT_NUDGE)
    assert _engine._delegation_prompt(_HookedClient.last.options.agents) in text
    low = text.lower()
    assert "you are an orchestrator" not in low
    assert "task tool" not in low
    assert "finish the turn" not in low          # the old stand-in for a question dialog


@pytest.mark.asyncio
async def test_what_changes_during_a_session_is_not_in_the_system_prompt(tmp_path):
    _board(tmp_path, "## Backlog\n- [ ] Fix the auth bug <!--ops:abc123-->\n")
    text = _append(await _run(tmp_path, ultracode=True))
    assert _engine.BOARD_PROTOCOL in text
    assert "abc123" not in text and "Fix the auth bug" not in text
    assert _engine.ULTRACODE_PROMPT not in text


@pytest.mark.asyncio
async def test_memory_line_only_when_the_project_owns_its_memory(tmp_path):
    assert _engine.MEMORY_PROMPT not in _append(await _run(tmp_path))
    assert _engine.MEMORY_PROMPT not in _append(await _run(tmp_path, project_memory="auto"))
    assert _engine.MEMORY_PROMPT in _append(await _run(tmp_path, project_memory="project"))
    assert ".claude-ops/memory" not in _engine.DEFAULT_NUDGE


@pytest.mark.asyncio
async def test_delegation_paragraph_is_off_where_it_does_not_apply(tmp_path):
    marker = "Sub-agents: the named agent types"
    assert marker in _append(await _run(tmp_path))
    assert marker not in _append(await _run(tmp_path, skip_conductor_prompt=True))
    assert marker not in _append(await _run(tmp_path, plan_mode=True))
    assert marker not in _append(await _run(tmp_path, agents={}))   # every role disabled


def test_roster_line_groups_roles_by_the_model_they_are_pinned_to():
    from claude_agent_sdk import AgentDefinition

    def role(model):
        return AgentDefinition(description="d", prompt="p", model=model)

    roster = {"executor": role("claude-sonnet-5-5"), "researcher": role("claude-sonnet-5-5"),
              "quick": role("haiku"), "helper": role(None), "twin": role("inherit")}
    assert _engine._roster_models(roster) == " (executor, researcher: claude-sonnet-5-5; quick: haiku)"
    assert _engine._roster_models({}) == "" and _engine._roster_models(None) == ""
    assert "{roster}" not in _engine._delegation_prompt(roster)
    assert "{roster}" not in _engine._delegation_prompt(None)


# ─────────────────────────── the turn: board and toggled modes ───────────────────────────

@pytest.mark.asyncio
async def test_board_goes_out_with_the_first_turn_then_only_when_it_changes(tmp_path):
    _board(tmp_path, "## Backlog\n- [ ] Fix the auth bug <!--ops:abc123-->\n")
    first = await _run(tmp_path)
    assert "abc123" in first.context[0] and "Fix the auth bug" in first.context[0]

    again = await _run(tmp_path, resume_session_id="sid-1")
    assert again.context == [None], "an unchanged board is not repeated"

    _board(tmp_path, "## Backlog\n- [ ] Fix the auth bug <!--ops:abc123-->\n"
                     "- [ ] Rotate the keys <!--ops:def456-->\n")
    changed = await _run(tmp_path, resume_session_id="sid-1")
    assert "def456" in changed.context[0] and "abc123" not in changed.context[0]


@pytest.mark.asyncio
async def test_a_project_without_a_board_gets_no_turn_context(tmp_path):
    client = await _run(tmp_path)
    assert client.context == [None]
    assert _engine._turn_context == {}


@pytest.mark.asyncio
async def test_ultracode_complement_arrives_once_per_toggle(tmp_path):
    on = await _run(tmp_path, ultracode=True)
    assert _engine.ULTRACODE_PROMPT in on.context[0]
    assert "Agent types actually available this turn" in on.context[0]

    still_on = await _run(tmp_path, ultracode=True, resume_session_id="sid-1")
    assert still_on.context == [None]

    await _run(tmp_path, resume_session_id="sid-1")                 # toggled off
    back_on = await _run(tmp_path, ultracode=True, resume_session_id="sid-1")
    assert _engine.ULTRACODE_PROMPT in back_on.context[0]


@pytest.mark.asyncio
async def test_a_card_run_always_gets_the_full_board_and_leaves_the_chat_record_alone(tmp_path):
    _board(tmp_path, "## Backlog\n- [ ] Fix the auth bug <!--ops:abc123-->\n")
    await _run(tmp_path)                                            # the chat is told
    told = dict(_engine._board_told[SK])
    card = await _run(tmp_path, ephemeral=True)
    assert "abc123" in card.context[0]
    assert _engine._board_told[SK] == told


@pytest.mark.asyncio
async def test_queued_context_is_handed_over_once():
    hook = _engine._make_user_prompt_hook(SK)
    _engine._turn_context[SK] = ["first block", "second block"]
    out = await hook({"prompt": "x"}, None, None)
    assert out["hookSpecificOutput"] == {"hookEventName": "UserPromptSubmit",
                                         "additionalContext": "first block\n\nsecond block"}
    assert await hook({"prompt": "a steered message"}, None, None) == {}
    assert await _engine._make_user_prompt_hook("another:session")({"prompt": "x"}, None, None) == {}


# ─────────────────────────── sub-agents: one contract, one guard ───────────────────────────

@pytest.mark.asyncio
async def test_every_sub_agent_gets_the_contract_through_the_cli(tmp_path):
    plain = await _run(tmp_path)
    assert plain.options.extra_args == {"append-subagent-system-prompt": _engine.SUBAGENT_CONTRACT}

    with_media = await _run(tmp_path, env={"COPS_MEDIA_DIR": str(tmp_path / "media")})
    flag = with_media.options.extra_args["append-subagent-system-prompt"]
    assert flag == _engine.SUBAGENT_CONTRACT + "\n\n" + _engine.SUBAGENT_FILES_PROMPT
    # ...and no role prompt was rewritten at run time to carry it
    for name, role in with_media.options.agents.items():
        assert _engine.SUBAGENT_FILES_PROMPT not in role.prompt, name
        assert "FINAL ANSWER" not in role.prompt and "PROGRESS ON DISK" not in role.prompt, name


@pytest.mark.asyncio
async def test_hooks_are_registered_for_the_turn_context_and_the_report_guard(tmp_path):
    hooks = (await _run(tmp_path)).options.hooks
    assert {"PreToolUse", "PostToolUse", "PreCompact", "UserPromptSubmit", "SubagentStop"} <= set(hooks)


@pytest.mark.parametrize("message,verdict", [
    (None, "empty"),
    ("", "empty"),
    ("  \n ", "empty"),
    ("Here is what I found:", "lead-in"),
    ("Findings so far：", "lead-in"),                 # fullwidth colon
    ("The build says: Loading…", None),              # an ellipsis ends ordinary reports too
    ("Result: 3 files changed...", None),
    ("42", None),
    ("VERDICT: SHIP — the diff only renames a variable.", None),
    ("Done. Three files changed; tests pass (pytest: 41 passed).", None),
    ("x" * 400 + ":", None),            # long enough to be a report that happens to end on a colon
])
def test_what_counts_as_an_unwritten_report(message, verdict):
    assert _engine._unfinished_report(message) == verdict


@pytest.mark.asyncio
async def test_guard_sends_a_sub_agent_back_once_and_only_once():
    hook = _engine._make_subagent_stop_hook(SK)
    stop = {"hook_event_name": "SubagentStop", "agent_id": "a1", "agent_type": "executor",
            "stop_hook_active": False, "last_assistant_message": ""}
    out = await hook(stop, None, None)
    extra = out["hookSpecificOutput"]
    assert extra["hookEventName"] == "SubagentStop"
    assert "Write your report as your final message" in extra["additionalContext"]

    assert await hook({**stop, "stop_hook_active": True}, None, None) == {}, "second stop passes"
    assert await hook({**stop, "last_assistant_message": "Done: 2 files, tests pass."}, None, None) == {}
    assert await hook({"hook_event_name": "SubagentStop"}, None, None) != {}, "no message at all is empty"


@pytest.mark.asyncio
async def test_guard_switch_and_safety(monkeypatch):
    hook = _engine._make_subagent_stop_hook(SK)
    stop = {"stop_hook_active": False, "last_assistant_message": ""}
    assert await hook(None, None, None) == {}           # a malformed call never raises
    monkeypatch.setattr(_engine, "SUBAGENT_REPORT_GUARD", False)
    assert await hook(stop, None, None) == {}


def test_contract_states_the_reason_not_a_cadence_or_a_cap():
    text = _engine.SUBAGENT_CONTRACT
    assert "final message is the only part of your work" in text
    assert "/tmp/cardloop-scratch/" in text
    low = text.lower()
    for dated in ("every ~", "tool calls", "at most", "5 lines", "final answer ="):
        assert dated not in low, dated


# ─────────────────────────── told means delivered ───────────────────────────

class _DeafClient(_HookedClient):
    """A CLI that takes the prompt but never runs the hook (a turn that died first)."""

    async def query(self, prompt):
        self.context.append(None)


@pytest.mark.asyncio
async def test_context_that_was_never_delivered_is_still_owed(tmp_path):
    _board(tmp_path, "## Backlog\n- [ ] Fix the auth bug <!--ops:abc123-->\n")

    async def run(client_cls, **kwargs):
        with patch.object(_engine, "ClaudeSDKClient", client_cls), \
             patch.object(_engine, "audit", lambda *a, **k: None), \
             patch.object(_engine, "_transcript_exists", lambda cwd, sid: True):
            async for _ in _engine.run_engine(project_name="t", cwd=str(tmp_path), prompt="hi",
                                              session_key=SK, model="opus", ctx=None, **kwargs):
                pass
        return client_cls.last

    await run(_DeafClient, ultracode=True)
    assert SK not in _engine._board_told and SK not in _engine._ultracode_told

    heard = await run(_HookedClient, ultracode=True, resume_session_id="sid-1")
    assert "abc123" in heard.context[0] and _engine.ULTRACODE_PROMPT in heard.context[0]
    assert SK in _engine._board_told and SK in _engine._ultracode_told

    quiet = await run(_HookedClient, ultracode=True, resume_session_id="sid-1")
    assert quiet.context == [None]


# ─────────────────────────── fixes from the hostile review ───────────────────────────

@pytest.mark.asyncio
async def test_hand_typed_cards_do_not_churn_between_turns(tmp_path):
    """A card without an ops marker gets a new random id on every read of TASKS.md. Tracked by
    id it would be "closed" and "added" again on every turn."""
    _board(tmp_path, "## Backlog\n- [ ] hand written card\n- plain dash card\n")
    first = await _run(tmp_path)
    assert "hand written card" in first.context[0]
    again = await _run(tmp_path, resume_session_id="sid-1")
    assert again.context == [None], f"an unchanged board produced a delta: {again.context!r}"

    _board(tmp_path, "## Backlog\n- plain dash card\n\n## Review\n- [ ] hand written card\n")
    moved = await _run(tmp_path, resume_session_id="sid-1")
    assert "'hand written card' moved to Review" in moved.context[0]
    assert "closed" not in moved.context[0] and "+ " not in moved.context[0]


def test_a_delta_line_is_capped_and_a_huge_delta_falls_back_to_the_capped_list(tmp_path):
    _board(tmp_path, "## Backlog\n- [ ] first <!--ops:aaa111-->\n")
    _engine._board_turn_context(SK, str(tmp_path), fresh=True)
    _board(tmp_path, "## Backlog\n- [ ] first <!--ops:aaa111-->\n"
                     f"- [ ] {'log line ' * 6000} <!--ops:bbb222-->\n")
    out = _engine._board_turn_context(SK, str(tmp_path), fresh=False)
    assert "bbb222" in out
    assert len(out) < _engine._BOARD_DELTA_CHARS_MAX, len(out)
    line = next(l for l in out.splitlines() if "bbb222" in l)
    assert len(line) < _engine._BOARD_LINE_MAX + 40


@pytest.mark.asyncio
async def test_a_cut_conversation_is_told_the_board_and_the_mode_again(tmp_path):
    """After a compaction, a rewind or a forget-from-here the model may no longer have what it
    was told with earlier turns; a diff against it would point at cards it does not know."""
    _board(tmp_path, "## Backlog\n- [ ] Fix the auth bug <!--ops:abc123-->\n")
    await _run(tmp_path, ultracode=True)
    quiet = await _run(tmp_path, ultracode=True, resume_session_id="sid-1")
    assert quiet.context == [None]

    _engine.reset_turn_context(SK)
    told_again = await _run(tmp_path, ultracode=True, resume_session_id="sid-1")
    assert "abc123" in told_again.context[0] and _engine.ULTRACODE_PROMPT in told_again.context[0]


@pytest.mark.asyncio
async def test_compaction_resets_what_the_session_was_told(tmp_path):
    _engine._board_told[SK] = {"abc123": ("Backlog", "x", "[abc123] ")}
    _engine._ultracode_told.add(SK)
    hook = _engine._make_pre_compact_hook("t", SK)
    with patch.object(_engine, "audit", lambda *a, **k: None):
        assert await hook({"hook_event_name": "PreCompact", "trigger": "auto"}, None, None) == {}
    assert SK not in _engine._board_told and SK not in _engine._ultracode_told


@pytest.mark.asyncio
async def test_a_card_run_queues_its_context_apart_from_the_chat(tmp_path):
    """The chat's idle live client can fire its own UserPromptSubmit hook (a native wake) while
    a card run on the same session key is between queueing and sending."""
    _board(tmp_path, "## Backlog\n- [ ] Fix the auth bug <!--ops:abc123-->\n")
    seen = {}

    class _Peek(_HookedClient):
        async def query(self, prompt):
            seen["keys"] = sorted(_engine._turn_context)
            await super().query(prompt)

    with patch.object(_engine, "ClaudeSDKClient", _Peek), \
         patch.object(_engine, "audit", lambda *a, **k: None):
        async for _ in _engine.run_engine(project_name="t", cwd=str(tmp_path), prompt="hi",
                                          session_key=SK, model="opus", ctx=None, ephemeral=True):
            pass
    assert seen["keys"] == [f"{SK}#ephemeral"]
    chat_hook = _engine._make_user_prompt_hook(SK)
    assert await chat_hook({"prompt": "native wake"}, None, None) == {}


@pytest.mark.asyncio
async def test_guard_leaves_an_agent_that_finished_on_a_tool_call_alone(tmp_path):
    """A Workflow agent with a schema ends on its StructuredOutput call and says nothing after
    it. Its empty last message is not an unwritten report."""
    import json as _json
    hook = _engine._make_subagent_stop_hook(SK)

    def transcript(*blocks):
        p = tmp_path / f"agent-{len(blocks)}-{blocks[-1]['type']}.jsonl"
        rows = [{"type": "user", "message": {"role": "user", "content": "do it"}}]
        rows += [{"type": "assistant", "message": {"role": "assistant", "content": [b]}} for b in blocks]
        p.write_text("".join(_json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return str(p)

    structured = transcript({"type": "thinking", "thinking": "", "signature": "s"},
                            {"type": "tool_use", "id": "t", "name": "StructuredOutput", "input": {}})
    stop = {"stop_hook_active": False, "last_assistant_message": "", "agent_type": "workflow"}
    assert await hook({**stop, "agent_transcript_path": structured}, None, None) == {}

    ended_on_a_note = transcript({"type": "tool_use", "id": "t", "name": "Bash", "input": {}},
                                 {"type": "thinking", "thinking": "All checks pass.", "signature": "s"})
    out = await hook({**stop, "agent_transcript_path": ended_on_a_note}, None, None)
    assert "Write your report" in out["hookSpecificOutput"]["additionalContext"]

    assert await hook({**stop, "agent_transcript_path": str(tmp_path / "missing.jsonl")}, None, None) != {}


def test_full_list_shows_no_made_up_id_and_cuts_a_huge_card(tmp_path):
    _board(tmp_path, "## Backlog\n- [ ] Fix the auth bug <!--ops:abc123-->\n- [ ] hand typed card\n"
                     f"- [ ] {'pasted log ' * 3000} <!--ops:big999-->\n\n"
                     "## Review\n- [ ] Rotate the keys <!--ops:def456-->\n")
    out = _engine._board_turn_context(SK, str(tmp_path), fresh=True)
    lines = out.splitlines()
    assert "- [abc123] Fix the auth bug" in lines
    assert "- hand typed card" in lines, "a hand-typed card has no id of its own to show"
    assert "### Review" in lines and "- [def456] Rotate the keys" in lines
    big = next(l for l in lines if "big999" in l)
    assert len(big) < _engine._BOARD_LINE_MAX + 20 and big.endswith("…")


def test_full_list_is_capped_like_the_board_summary(tmp_path):
    cards = "\n".join(f"- [ ] Card number {i:03d} <!--ops:{i:06x}-->" for i in range(60))
    _board(tmp_path, f"## Backlog\n{cards}\n")
    out = _engine._board_turn_context(SK, str(tmp_path), fresh=True)
    assert out.count("\n- [") == _engine._BOARD_FULL_MAX_CARDS
    assert "truncated at 40 cards" in out
