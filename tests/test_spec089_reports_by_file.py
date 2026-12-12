"""spec-089 §3 — sub-agent reports: one contract, delivered by the CLI, not by every role.

The CLI pastes an agent's whole final text into the calling agent's context via
<task-notification>, and it rides in every later request. The report rule used to be copied
into every role prompt ("FINAL ANSWER = path + at most 5 lines", "PROGRESS ON DISK") and into
the ultracode complement. That cap made the caller act on five lines, so the rule now lives in
ONE text, engine.SUBAGENT_CONTRACT, passed as `--append-subagent-system-prompt`: the final
message is the only thing the caller sees and must stand alone; bulky material and running
notes go to /tmp/cardloop-scratch/. No role prompt repeats it, so the two cannot drift apart.
"""
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import bot
import engine
import roles as R

_FLAG = "append-subagent-system-prompt"
_RETIRED = ("FINAL ANSWER", "PROGRESS ON DISK", "at most 5 lines")


def test_subagent_contract_says_the_final_message_is_all_the_caller_sees():
    c = engine.SUBAGENT_CONTRACT
    assert "final message is the only part of your work it will see" in c
    assert "conclusion first" in c
    assert "evidence" in c


def test_subagent_contract_moves_bulk_and_running_notes_to_scratch():
    c = engine.SUBAGENT_CONTRACT
    assert "/tmp/cardloop-scratch/" in c
    assert "give its path instead of pasting it" in c           # bulky material by path
    assert "as you go" in c and "cut off" in c                  # running notes survive a cut-off
    assert "name the file" in c
    for retired in _RETIRED:
        assert retired not in c


def test_no_default_agent_prompt_repeats_the_report_rule():
    for name, agent in engine.DEFAULT_AGENTS.items():
        for retired in _RETIRED:
            assert retired not in agent.prompt, f"{name} still carries {retired!r}"
        assert "/tmp/cardloop-scratch/" not in agent.prompt, name
        assert engine.SUBAGENT_FILES_PROMPT not in agent.prompt, name


def test_no_builtin_role_prompt_repeats_the_report_rule():
    roles_list, errors = R.list_roles_report(None)
    assert errors == []
    builtin = [r for r in roles_list if r.scope == "builtin"]
    assert len(builtin) == 11
    for r in builtin:
        for retired in _RETIRED:
            assert retired not in r.prompt, f"{r.name} still carries {retired!r}"
        assert "DOUBT CHECK" not in r.prompt, r.name
        assert engine.SUBAGENT_FILES_PROMPT not in r.prompt, r.name


def test_quick_role_has_no_file_fallback_of_its_own():
    """quick used to say 'if the result is longer … write it to /tmp/cardloop-scratch/'; that
    is the contract's job now and quick stays a plain short-answer role."""
    p = engine.DEFAULT_AGENTS["quick"].prompt
    assert "If the result is longer" not in p
    assert "/tmp/cardloop-scratch/" not in p


def test_ultracode_complement_does_not_demand_reports_on_disk_in_briefs():
    low = engine.ULTRACODE_PROMPT.lower()
    assert "reports live on disk" not in low
    assert "final answer = report file path" not in low
    # The operator-facing synthesis rule survives.
    assert "synthesis" in low


def _fake_client(captured):
    class FakeClient:
        def __init__(self, options):
            captured["opts"] = options

        async def query(self, prompt):
            pass

        async def receive_response(self):
            return
            yield

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    return FakeClient


async def _opts(tmp_path, env=None):
    captured: dict = {}
    with patch.object(engine, "ClaudeSDKClient", _fake_client(captured)), \
         patch.object(engine, "running", {}), \
         patch.object(engine, "audit", lambda *a, **k: None):
        async for _ in bot.run_engine(project_name="test", cwd=str(tmp_path), prompt="hi",
                                      session_key="c:t089", model="sonnet", env=env):
            pass
    return captured["opts"]


@pytest.mark.asyncio
async def test_contract_reaches_every_subagent_through_the_cli_flag(tmp_path):
    opts = await _opts(tmp_path)
    assert opts.extra_args[_FLAG] == engine.SUBAGENT_CONTRACT
    # and the role prompts that ride the same run are the unmodified ones
    for name in ("executor", "researcher", "skeptic", "quick"):
        assert opts.agents[name].prompt == engine.DEFAULT_AGENTS[name].prompt
        assert "FINAL ANSWER" not in opts.agents[name].prompt


@pytest.mark.asyncio
async def test_contract_gains_the_files_hint_only_with_the_media_env(tmp_path):
    opts = await _opts(tmp_path, env={"COPS_MEDIA_DIR": str(tmp_path)})
    assert opts.extra_args[_FLAG] == engine.SUBAGENT_CONTRACT + "\n\n" + engine.SUBAGENT_FILES_PROMPT
