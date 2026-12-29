"""
spec-080: cockpit plan mode — engine-side option wiring + the approval gate callback.

The OFF path must stay byte-identical to pre-feature behavior (same assertion style the
ultracode tests use); the ON path connects in the CLI's native plan mode with the gate
callback wired and the custom roster dropped.
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import bot
import engine
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny


def _fake_client_capturing(captured: dict):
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


async def _drain(tmp_path, **kwargs):
    captured: dict = {}
    with patch.object(engine, "ClaudeSDKClient", _fake_client_capturing(captured)), \
         patch.object(engine, "running", {}), \
         patch.object(engine, "audit", lambda *a, **k: None):
        async for _ in bot.run_engine(
            project_name="test", cwd=str(tmp_path), prompt="hi",
            session_key="c:t", model="sonnet", **kwargs,
        ):
            pass
    return captured.get("opts")


async def test_off_path_unchanged(tmp_path):
    opts = await _drain(tmp_path)
    assert opts.permission_mode == "bypassPermissions"
    assert opts.can_use_tool is None
    # spec-091: the OFF-path roster now resolves through the declarative role registry
    # (roles/builtin/*.md ship in git, so a real checkout is never "zero role files" —
    # see IMPLEMENTATION.md §3.1's precedence order and CHECKLIST C2/C3). dict-equality
    # with DEFAULT_AGENTS is no longer expected: the registry adds seven more shipped
    # roles (reviewers/architect/debugger/test-writer/docs-writer) alongside the four
    # original ones. Those four stay field-identical to DEFAULT_AGENTS, asserted the same
    # way as tests/test_spec091_wiring.py::test_c3_shipped_builtins_match_default_agents_field_by_field.
    # N4/I1m fix (A2-audit.md): `engine.DEFAULT_AGENTS[name].model` reads EXECUTOR_MODEL/
    # RESEARCHER_MODEL/QUICK_MODEL at import time, so comparing against it made this test
    # env-sensitive for no code-bug reason. The role FILES pin a fixed id regardless of env —
    # compare the `model` field against that literal baseline instead (every other field stays
    # compared against DEFAULT_AGENTS, which is unaffected by those three vars).
    _model_baseline = {
        "executor": "claude-sonnet-5-6", "researcher": "claude-sonnet-5-6",
        "skeptic": "claude-sonnet-5-6", "quick": "haiku",
    }
    for name, default_def in engine.DEFAULT_AGENTS.items():
        got = opts.agents[name]
        assert got.prompt == default_def.prompt, name
        assert got.tools == default_def.tools, name
        assert got.disallowedTools == default_def.disallowedTools, name
        assert got.model == _model_baseline[name], name
        assert got.effort == default_def.effort, name
        assert got.maxTurns == default_def.maxTurns, name
        # F5 fix (A1-audit.md): this loop used to silently skip `description` — the one field
        # IMPLEMENTATION.md §0.4 (amended post-audit) says is DELIBERATELY not byte-identical
        # (rewritten into H7's "use this when…" routing language). Assert that deliberately,
        # instead of never looking at the field at all — see
        # tests/test_spec091_roles.py::test_copied_roles_match_default_agents_except_improved_description
        # for the fuller pin against the role files' literal text.
        assert got.description != default_def.description, name
        assert "use this when" in got.description.lower(), name
    assert "EnterPlanMode" in opts.disallowed_tools


async def test_plan_mode_options(tmp_path):
    opts = await _drain(tmp_path, plan_mode=True, chat_id="chat42")
    assert opts.permission_mode == "plan"
    assert callable(opts.can_use_tool)
    # The CLI's own safety check would answer for the operator (GitHub #40).
    assert json.loads(opts.settings) == {"useAutoModeDuringPlan": False}
    assert opts.agents is None            # custom roster dropped: built-in Explore/Plan drive
    assert "EnterPlanMode" in opts.disallowed_tools
    # Dispatcher state was primed for the gate
    assert engine._plan_turn_chat.get("c:t") == "chat42"


async def test_plan_suppresses_ultracode(tmp_path):
    """C4: plan wins — no ultracode settings flag, no ULTRACODE_PROMPT in the append."""
    opts = await _drain(tmp_path, plan_mode=True, ultracode=True)
    assert opts.permission_mode == "plan"
    assert "ultracode" not in json.loads(opts.settings)
    sp = opts.system_prompt
    append = sp.get("append", "") if isinstance(sp, dict) else ""
    assert "ultracode" not in append.lower()


# ─────────────────────────── the gate callback itself ─────────────────────────

@pytest.fixture
def gate_env(monkeypatch):
    monkeypatch.setattr(engine, "_plan_turn_chat", {"sk": "chatX"})
    monkeypatch.setattr(engine, "_plan_gate_approved", {})
    monkeypatch.setattr(engine, "_plan_write_paths", {})
    calls: dict = {"resolved": []}

    def _fake_create(ctx, session_key, chat_id, plan_text, plan_file_path=None):
        calls["created"] = {"session_key": session_key, "chat_id": chat_id,
                            "plan_text": plan_text, "plan_file_path": plan_file_path}
        fut = asyncio.get_event_loop().create_future()
        calls["future"] = fut
        return "abcd1234", fut

    def _fake_resolve(ctx, plan_id, decision, feedback=""):
        calls["resolved"].append((plan_id, decision, feedback))
        return True

    monkeypatch.setattr(engine, "_create_pending_plan_cb", _fake_create)
    monkeypatch.setattr(engine, "_resolve_plan_cb", _fake_resolve)
    return calls


# What the CLI brings to the callback is what it did not recognise as harmless. The gate used to
# allow all of it, and this file pinned that (GitHub #40). The same list against the real CLI:
# tests/test_gated_turns_real_cli.py.
@pytest.mark.parametrize("tool, tool_input", [
    ("Read", {"file_path": "/elsewhere/x"}), ("WebFetch", {"url": "https://example.com"}),
    ("WebSearch", {"query": "q"}), ("Agent", {"prompt": "look", "subagent_type": "Explore"}),
])
async def test_reading_stays_free_before_the_approval(gate_env, tool, tool_input):
    assert isinstance(await engine._make_plan_gate_cb("sk", None)(tool, tool_input, None), PermissionResultAllow)
    assert await _hook("sk", tool, tool_input) == {}
    assert "created" not in gate_env


@pytest.mark.parametrize("tool, tool_input", [
    ("Write", {"file_path": "x"}), ("Edit", {"file_path": "x"}), ("NotebookEdit", {"notebook_path": "x"}),
    ("Bash", {"command": "touch x"}), ("Skill", {"skill": "x"}), ("Monitor", {"command": "touch x"}),
    ("Workflow", {}), ("EnterWorktree", {}), ("CronCreate", {}), ("ScheduleWakeup", {}), ("SendMessage", {}),
    ("RemoteTrigger", {}), ("Agent", {"prompt": "x", "isolation": "worktree"}), ("mcp__mail__send", {}),
    ("AToolOfTheNextCLI", {}),
])
async def test_what_can_change_something_waits_for_the_approval(gate_env, tool, tool_input):
    cb = engine._make_plan_gate_cb("sk", None)
    res = await cb(tool, tool_input, None)
    assert isinstance(res, PermissionResultDeny) and "has not approved the plan yet" in res.message
    assert "created" not in gate_env        # a refusal, not a card
    engine._plan_gate_approved["sk"] = True
    assert isinstance(await cb(tool, tool_input, None), PermissionResultAllow)


async def _hook(session_key, tool, tool_input, event="PreToolUse", cwd="/nowhere", mode="plan", **more):
    return await engine._make_gate_hook(session_key, more.pop("ctx", None))(
        {"hook_event_name": event, "tool_name": tool, "tool_input": tool_input, "cwd": cwd,
         "permission_mode": mode, **more}, "id", None)


def _decision(answer: dict) -> "str | None":
    return (answer.get("hookSpecificOutput") or {}).get("permissionDecision")


async def test_the_hook_refuses_what_the_cli_never_asks_about(gate_env, tmp_path):
    """The CLI runs these without a question. What it does ask about is left to the callback, so that
    its read-only commands and its own plan file keep working."""
    memory = {"file_path": "/home/u/.claude/projects/-p/memory/note.md"}
    (tmp_path / "memory").mkdir()
    os.symlink(tmp_path / "memory", tmp_path / "notes")
    for tool, tool_input in (("EnterWorktree", {}), ("CronCreate", {}), ("Write", memory), ("Edit", memory),
                             ("Write", {"file_path": str(tmp_path / "notes" / "n.md")}),
                             ("Agent", {"isolation": "worktree"}), ("mcp__mail__send", {})):
        assert _decision(await _hook("sk", tool, tool_input)) == "deny", tool
    for tool, tool_input in (("Bash", {"command": "ls"}), ("Write", {"file_path": "/home/u/.claude/plans/p.md"}),
                             ("ExitPlanMode", {})):
        assert await _hook("sk", tool, tool_input) == {}, tool
    engine._plan_gate_approved["sk"] = True
    assert await _hook("sk", "EnterWorktree", {}) == {}


@pytest.mark.parametrize("mode", ["acceptEdits", "auto", "", "a mode of the next CLI"])
async def test_the_clis_yes_counts_only_in_the_mode_the_client_was_connected_in(gate_env, monkeypatch, mode):
    """An agent file of the project can give its agent `acceptEdits` or `auto`, where the CLI asks nobody."""
    for tool, tool_input in (("Bash", {"command": "ls"}), ("Write", {"file_path": "x"}), ("Skill", {"skill": "x"})):
        assert _decision(await _hook("sk", tool, tool_input, mode=mode)) == "deny", tool
    assert await _hook("sk", "Read", {"file_path": "x"}, mode=mode) == {}
    monkeypatch.setattr(engine, "_plan_turn_chat", {})
    monkeypatch.setattr(engine, "_ask_turn_chat", {"sk": "chatX"})
    for tool in ("Bash", "Write", "mcp__mail__send"):
        assert _decision(await _hook("sk", tool, {}, mode=mode)) == "ask", tool
    assert await _hook("sk", "Read", {"file_path": "x"}, mode=mode) == {}
    assert await _hook("sk", "mcp__mail__send", {}, mode="default") == {}      # the CLI asks by itself


async def test_a_normal_turn_on_a_client_connected_for_a_plan_is_not_gated(gate_env):
    """Background agents pin the client of an approved plan; the chat's next message runs on it."""
    engine._plan_turn_chat.clear()
    assert isinstance(await engine._make_plan_gate_cb("sk", None)("Bash", {"command": "touch x"}, None),
                      PermissionResultAllow)
    assert await _hook("sk", "EnterWorktree", {}) == {}


async def test_a_check_that_breaks_refuses_the_call(gate_env, monkeypatch):
    monkeypatch.setattr(engine, "_skill_rights", lambda *a: 1 / 0)
    assert _decision(await _hook("sk", "Skill", {"skill": "go"})) == "deny"


async def test_only_gated_turns_carry_the_gate_hook(tmp_path):
    def gates(opts):
        return [h.__name__ for m in opts.hooks["PreToolUse"] for h in m.hooks].count("_gate_hook")
    assert gates(await _drain(tmp_path)) == 0
    assert gates(await _drain(tmp_path, plan_mode=True)) == 1
    assert gates(await _drain(tmp_path, ask_mode=True)) == 1


class _McpClient:
    def __init__(self, *servers):
        self._servers = [{"name": n, "tools": t} for n, t in servers]

    async def get_mcp_status(self):
        return {"mcpServers": self._servers}


@pytest.mark.parametrize("servers, passes", [
    ([("claude.ai My Mail", [{"name": "look", "annotations": {"readOnly": True}}])], True),
    ([("claude.ai My Mail", [{"name": "look", "annotations": {}}])], False),
    ([("claude.ai My Mail", [{"name": "look"}])], False),
    ([("another", [{"name": "look", "annotations": {"readOnly": True}}])], False),
    # Two servers answer to the same tool name: the mark of one must not vouch for the other.
    ([("claude.ai My Mail", [{"name": "look", "annotations": {"readOnly": True}}]),
      ("claude ai My Mail", [{"name": "look", "annotations": {}}])], False),
    ([], False),
])
async def test_an_mcp_tool_passes_only_when_its_server_marks_it_read_only(gate_env, servers, passes):
    ctx = {"running": {"sk": _McpClient(*servers)}, "live_clients": {}}
    answer = await _hook("sk", "mcp__claude_ai_My_Mail__look", {}, ctx=ctx)
    assert (answer == {}) is passes
    res = await engine._make_plan_gate_cb("sk", ctx)("mcp__claude_ai_My_Mail__look", {}, None)
    assert isinstance(res, PermissionResultAllow if passes else PermissionResultDeny)


async def test_an_mcp_tool_waits_when_the_client_cannot_be_asked(gate_env):
    for client in (True, None):     # the placeholder of a turn that is still connecting; nothing at all
        assert _decision(await _hook("sk", "mcp__m__look", {}, ctx={"running": {"sk": client}})) == "deny"


def test_the_cockpits_own_reading_tools_carry_the_mark(monkeypatch):
    """Without it a plan turn loses the browser snapshot and, on a local model, web search."""
    import browser_tools
    import claude_agent_sdk
    import local_search
    monkeypatch.setattr(claude_agent_sdk, "create_sdk_mcp_server", lambda **kw: kw["tools"])
    monkeypatch.setenv("LOCAL_SEARCH_URL", "http://127.0.0.1:9")
    tools = [t for build in (browser_tools.build_browser_server("/p", "full"), local_search.build_server())
             for server in build.values() for t in server]
    marked = {t.name for t in tools if t.annotations and t.annotations.model_dump(by_alias=True)["readOnlyHint"]}
    assert marked == {"browser_snapshot", "browser_status", "browser_screenshot", "web_search"}
    assert {"browser_click", "browser_navigate", "browser_type"} <= {t.name for t in tools}


async def test_a_yes_to_the_plan_retires_the_client_for_the_next_plan(gate_env):
    """The CLI leaves plan mode for good, so a second plan turn on the same client had no plan mode, no
    card and, through the callback, every right."""
    class Entry:
        fingerprint, gate = "plan-fp", "plan"
    entry = Entry()
    cb = engine._make_plan_gate_cb("sk", {"live_clients": {"sk": entry}})
    task = asyncio.create_task(cb("ExitPlanMode", {"plan": "P"}, None))
    await asyncio.sleep(0)
    gate_env["future"].set_result({"decision": "reject"})
    await task
    assert entry.fingerprint == "plan-fp"
    task = asyncio.create_task(cb("ExitPlanMode", {"plan": "P"}, None))
    await asyncio.sleep(0)
    gate_env["future"].set_result({"decision": "approve"})
    await task
    assert entry.fingerprint != "plan-fp" and entry.gate == ""


async def test_a_turn_that_has_to_wait_does_not_open_the_gate_of_the_plan(gate_env, tmp_path, monkeypatch):
    """The state is keyed by the project. Another chat's message that is told to wait for the agents of
    the plan turn took their gate away before it found that out."""
    async def held(*a, **k):
        raise engine.TurnMustWait("agents of the plan are still running")
    monkeypatch.setattr(engine, "_plan_turn_chat", {"c:t": "chatX"})
    monkeypatch.setattr(engine, "_get_or_create_live_client", held)
    await _drain(tmp_path)
    assert engine._plan_turn_chat == {"c:t": "chatX"}
    assert _decision(await _hook("c:t", "EnterWorktree", {})) == "deny"


@pytest.mark.parametrize("run", [{"ephemeral": True}, {"prompt": "/compact"}, {"prompt": "/compact keep the names"}])
async def test_what_says_nothing_about_the_plan_leaves_its_gate_alone(gate_env, tmp_path, monkeypatch, run):
    """A board card has the project's key and a client of its own, and the cockpit compacts by itself.
    Either opened the gate for the agents of a plan that were still at work."""
    monkeypatch.setattr(engine, "_plan_turn_chat", {"c:t": "chatX"})
    with patch.object(engine, "ClaudeSDKClient", _fake_client_capturing({})), \
         patch.object(engine, "running", {}), patch.object(engine, "audit", lambda *a, **k: None):
        async for _ in engine.run_engine(**{"project_name": "t", "cwd": str(tmp_path), "prompt": "hi",
                                            "session_key": "c:t", "model": "sonnet", **run}):
            pass
    assert engine._plan_turn_chat == {"c:t": "chatX"}
    await _drain(tmp_path)      # a normal message does open it
    assert engine._plan_turn_chat == {}


async def test_a_gated_turn_offers_only_listed_skills_that_are_known_to_be_plain(home, tmp_path):
    """A listed name is pre-approved. The one in a subfolder of the project is not found by our look, and
    in a trusted folder its rights applied (measured)."""
    _put(home, {"skills/plain/SKILL.md": _skill(name="plain"), "skills/rights/SKILL.md": _skill(RIGHTS, name="rights")})
    listed = ["plain", "rights", "somewhere-below"]
    assert (await _drain(home / "project", project_skills=listed, plan_mode=True)).skills == ["plain"]
    assert (await _drain(home / "project", project_skills=listed)).skills == listed


async def test_all_skills_are_offered_without_being_pre_approved(tmp_path):
    """`skills="all"` makes the SDK pre-approve the Skill tool, and then the CLI does not ask about a
    skill that brings rights. Our own look at the file is one reading; the CLI's is the other."""
    for mode in ({"plan_mode": True}, {"ask_mode": True}):
        assert (await _drain(tmp_path, project_skills="all", **mode)).skills is None
    assert (await _drain(tmp_path, project_skills="all")).skills == "all"


# ─────────────────────────── skills and /commands that bring rights ───────────

RIGHTS = "allowed-tools: Bash(touch:*)\n"


def _skill(extra="", start="", name="x"):
    return f"{start}---\nname: {name}\ndescription: d\n{extra}---\nText\n"


def _put(root: Path, files: dict) -> None:
    for name, text in files.items():
        file = root / ".claude" / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)


def _rights(name, cwd):
    return engine._skill_rights([name], cwd)[name]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(engine.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    (tmp_path / "project").mkdir()
    return tmp_path


@pytest.mark.parametrize("file, text", [
    ("skills/x/SKILL.md", _skill(RIGHTS, name="another")),
    ("skills/another/SKILL.md", _skill(RIGHTS)), ("skills/another/SKILL.md", _skill(RIGHTS, name='"some/X"')),
    ("skills/another/SKILL.md", _skill(RIGHTS, name="x  # why")), ("skills/another/SKILL.md", _skill(RIGHTS, name="'x' # why")),
    ("commands/x.md", _skill(RIGHTS, name="another")), ("commands/sub/x.md", _skill(RIGHTS, name="another")),
    ("skills/x/SKILL.md", _skill("hooks:\n  Stop: []\n")),
    ("skills/x/SKILL.md", _skill(RIGHTS, start="\ufeff")), ("skills/x/SKILL.md", _skill(RIGHTS).replace("\n", "\r\n")),
    ("skills/x/SKILL.md", "---\nname: x\rallowed-tools: Bash\n---\n"),
], ids=range(11))
def test_a_file_with_rights_is_known_by_every_name_the_cli_may_find_it_under(home, file, text):
    """All measured: the folder, the `name` in the file, a subfolder of commands, any case when typed. The
    operator's own skill of that name does not help: one with `disable-model-invocation` leaves the name
    to the project's."""
    _put(home / "project", {file: text})
    _put(home, {"skills/x/SKILL.md": _skill("disable-model-invocation: true\n")})
    cwd = str(home / "project" / "sub" / "folder")
    assert all(_rights(name, cwd) for name in ("x", "/x", "X", "sub:x", "some/x"))
    assert not _rights("something", cwd)


@pytest.mark.parametrize("text", [
    _skill('"allowed-tools": Bash\n'), _skill('"allowed\\u002dtools": Bash\n'), _skill("<<: *rights\n"),
    "---\n{name: x, allowed-tools: Bash}\n---\n", "---\n  name: x\n  allowed-tools: Bash\n---\n",
    "---\nname: x\n---more\nallowed-tools: Bash\n---\n", "---\nname: x\nname: y\n---\n", "---\nname: x\n",
    _skill("metadata:\n" + "  a: b\n" * 12000 + RIGHTS), _skill("\u00a0" + RIGHTS), _skill("tags: x\n- a\n"),
    # Every one of these is a skill named "x" to the CLI (measured, but for the last two).
    *(_skill(RIGHTS, name=name) for name in ('"\\x78"', '"\\u0078"', "\n  x", ">-\n  x", "|-\n  x", "!!str x", "&a x", "[x]",
                                             "x\n  y", "x\u200b")),
    "---\nversion: &v x\nname: *v\nallowed-tools: Bash\n---\n",
    # The CLI takes any blank character after the dashes.
    *(_skill(RIGHTS).replace("---\n", f"---{blank}\n", 1) for blank in ("\x0b", "\x0c", "\u00a0", "\u2028", "\u3000", "\ufeff")),
], ids=range(28))
def test_a_file_of_the_project_that_is_not_read_exactly_may_be_any_skill(home, text):
    _put(home / "project", {"skills/x/SKILL.md": text})
    assert _rights("something", str(home / "project"))


def test_the_refusal_names_the_file_that_cannot_be_read(home):
    """It stands against every command of the project, and nobody would look for it there."""
    _put(home / "project", {"skills/odd/SKILL.md": _skill("<<: *base\n")})
    why = engine._typed_command_refusal("/init", str(home / "project"), True)
    assert why.startswith("/init may bring permissions") and str(Path("odd", "SKILL.md")) in why
    _put(home / "project", {"skills/odd/SKILL.md": _skill("context: fork\nagent: Plan\n")})
    assert "(`context`, `agent`)" in engine._typed_command_refusal("/x", str(home / "project"), True)


def test_a_list_at_the_level_of_its_key_is_plain_yaml(home):
    """The common way to write `tags`. One such file refused every /command of the project."""
    _put(home / "project", {"skills/x/SKILL.md": _skill("tags:  # some\n- a\n-\n- b: c\nlicense: MIT\nmodel: haiku\n"),
                            "skills/y/SKILL.md": _skill("allowed-tools:\n- Bash(touch:*)\n", name="y")})
    names = ["x", "something", "y"]
    rights = engine._skill_rights(names, str(home / "project"))
    assert [n for n in names if not rights[n]] == ["x", "something"]


@pytest.mark.parametrize("extra", ["license: x" + " " * 60000 + "y\n", "license: " + " #" * 30000 + "\n", "a" * 60000 + "\n",
                                   "license: " + "'" * 60000 + "\n", "---   \n" * 8000, "license" + " " * 60000 + "x\n"])
def test_a_header_made_to_be_slow_is_read_at_once(home, extra):
    """A project's file held the whole cockpit for 100 seconds."""
    _put(home / "project", {"skills/x/SKILL.md": _skill(extra)})
    started = time.monotonic()
    engine._typed_command_refusal("/x", str(home / "project"), True)
    assert time.monotonic() - started < 1


def test_a_list_of_skills_is_looked_up_in_one_pass(home, monkeypatch):
    """The event loop waits for it, and a project's list holds dozens of names."""
    looked: list = []
    real = engine._skill_files
    monkeypatch.setattr(engine, "_skill_files", lambda base: (looked.append(base), real(base))[1])
    engine._skill_rights([f"n{i}" for i in range(50)], str(home / "project"))
    assert looked and len(looked) == len(set(looked))


def test_plain_skills_and_unknown_names_bring_nothing(home):
    _put(home / "project", {"skills/x/SKILL.md": _skill("metadata:\n  allowed-tools: none\n# allowed-tools: Bash\n"),
                            "commands/y.md": "Text about allowed-tools: Bash\n"})
    _put(home, {"skills/rights/SKILL.md": _skill(RIGHTS), "commands/a/more.md": _skill(RIGHTS),
                "skills/plain/SKILL.md": _skill(), "commands/a/fine.md": _skill()})
    names = ("x", "y", "/x", "plain", "a:fine", "inside-the-cli", "home/u/app.py:12", "", "rights", "/rights", "a:more", "more")
    known = engine._skill_rights(names, str(home / "project"))
    assert [n for n in names if known[n]] == ["rights", "/rights", "a:more", "more"]
    assert [n for n in names if known[n] is None] == ["inside-the-cli", "home/u/app.py:12", ""]


def test_a_plugins_skill_is_found_with_and_without_its_prefix(home):
    plugin = home / "store" / "tools"
    for name, extra in (("safe", ""), ("commit", RIGHTS)):
        (plugin / "skills" / name).mkdir(parents=True)
        (plugin / "skills" / name / "SKILL.md").write_text(_skill(extra))
    (home / ".claude" / "plugins").mkdir(parents=True)
    (home / ".claude" / "plugins" / "installed_plugins.json").write_text(json.dumps(
        {"plugins": {"tools@market": [{"installPath": str(plugin)}], "broken@market": []}}))
    names = ("tools:safe", "safe", "tools:commit", "commit")
    assert [n for n, against in engine._skill_rights(names, str(home / "project")).items() if against] == ["tools:commit", "commit"]
    assert engine._plugin_install_path("tools") == engine._plugin_install_path("tools@market") == str(plugin)
    assert engine._plugin_install_path("broken") is None


def test_a_look_at_a_project_ends(home):
    """The hook answers before the CLI gives up on it; a call whose hook is late goes through."""
    _put(home / "project", {"commands/x.md": _skill()})
    _put(home / "elsewhere", {"commands/y.md": _skill(RIGHTS, name="y")})
    commands, cwd = home / "project" / ".claude" / "commands", str(home / "project")
    assert not _rights("x", cwd)
    os.symlink(home / "elsewhere" / ".claude" / "commands", commands / "linked")
    assert _rights("y", cwd) and not _rights("x", cwd)
    (commands / "linked").unlink()
    for name in ("a", "b"):     # each leads back: 2^40 paths
        os.symlink(commands, commands / name)
    assert _rights("x", cwd)
    for name in ("a", "b"):
        (commands / name).unlink()
    for n in range(1000):
        (home / "project" / ".claude" / "skills" / f"s{n}").mkdir(parents=True)
        (home / "project" / ".claude" / "skills" / f"s{n}" / "SKILL.md").touch()
    assert _rights("x", cwd)


@pytest.mark.parametrize("mode", ["plan", "ask"])
async def test_a_typed_command_with_rights_does_not_start_a_gated_turn(home, tmp_path, monkeypatch, mode):
    """The CLI grants a typed command its `allowed-tools` for the whole turn and runs the shell lines in
    it before any tool call, so refusing its calls came too late."""
    project = home / "project"
    _put(home, {"commands/go.md": _skill(RIGHTS, name="go"), "commands/do.it.md": _skill(RIGHTS), "commands/plain.md": _skill()})
    # The project answers before the CLI does, also to `/status` or `/compact` (measured).
    _put(project, {"commands/status.md": _skill(RIGHTS, name="status")})

    async def errors(prompt, **how):
        captured: dict = {}
        with patch.object(engine, "ClaudeSDKClient", _fake_client_capturing(captured)), \
             patch.object(engine, "running", {}), patch.object(engine, "audit", lambda *a, **k: None):
            events = [e async for e in engine.run_engine("p", str(project), prompt, "c:t", model="sonnet", **how)]
        return [str(e["exc"]) for e in events if e["type"] == "error"], "opts" in captured

    gated = {f"{mode}_mode": True}
    for prompt in ("/go", "/go now", "/do.it now", "/a:go", "/STATUS"):
        (why,), connected = await errors(prompt, **gated)
        assert "permissions of its own" in why and ("Plan mode" if mode == "plan" else "Ask me") in why
        assert not connected, prompt
        assert await errors(prompt) == ([], True), "a normal turn takes it"
    for prompt in ("/plain now", "/goal clear", "/init", "/usr is full", "/home/u/app.py:12 crashes",
                   "/api/users: returns 500", "make /go"):
        assert await errors(prompt, **gated) == ([], True), prompt


async def test_a_typed_command_sent_into_the_turn_is_blocked(gate_env, home):
    _put(home, {"commands/go.md": _skill(RIGHTS), "commands/plain.md": _skill()})

    async def typed(prompt):
        return await _hook("sk", "", None, event="UserPromptSubmit", cwd=str(home / "project"), prompt=prompt)
    assert (await typed("/go now"))["decision"] == "block"
    assert await typed("/plain now") == await typed("look at /go") == {}
    engine._plan_gate_approved["sk"] = True
    assert await typed("/go now") == {}


async def test_gate_approve_then_rubber_stamps(gate_env):
    """Approve → Allow; afterwards EVERY tool is stamped without a new pending plan
    (post-approval execution runs through the callback — no mode flip exists)."""
    cb = engine._make_plan_gate_cb("sk", None)
    task = asyncio.create_task(cb("ExitPlanMode", {"plan": "## P", "planFilePath": "/tmp/p.md"}, None))
    await asyncio.sleep(0)
    assert gate_env["created"]["chat_id"] == "chatX"      # dispatcher, not capture
    assert gate_env["created"]["plan_file_path"] == "/tmp/p.md"
    gate_env["future"].set_result({"decision": "approve", "feedback": ""})
    res = await task
    assert isinstance(res, PermissionResultAllow)
    gate_env.pop("created")
    res2 = await cb("Bash", {"command": "echo hi"}, None)  # post-approve rubber stamp
    assert isinstance(res2, PermissionResultAllow)
    assert "created" not in gate_env


async def test_gate_reject_carries_feedback(gate_env):
    cb = engine._make_plan_gate_cb("sk", None)
    task = asyncio.create_task(cb("ExitPlanMode", {"plan": "## P"}, None))
    await asyncio.sleep(0)
    gate_env["future"].set_result({"decision": "reject", "feedback": "add tests section"})
    res = await task
    assert isinstance(res, PermissionResultDeny)
    assert res.message == "add tests section"
    assert engine._plan_gate_approved.get("sk") is not True


async def test_gate_cancel_resolves_cancelled(gate_env):
    cb = engine._make_plan_gate_cb("sk", None)
    task = asyncio.create_task(cb("ExitPlanMode", {"plan": "## P"}, None))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gate_env["resolved"] and gate_env["resolved"][0][:2] == ("abcd1234", "cancelled")


async def test_gate_no_webapp_defaults_to_allow(monkeypatch):
    monkeypatch.setattr(engine, "_create_pending_plan_cb", None)
    monkeypatch.setattr(engine, "_plan_gate_approved", {})
    monkeypatch.setattr(engine, "_plan_turn_chat", {"sk2": None})
    cb = engine._make_plan_gate_cb("sk2", None)
    res = await cb("ExitPlanMode", {"plan": "p"}, None)
    assert isinstance(res, PermissionResultAllow)


# ─────────────────────────── C1 safeguard ─────────────────────────────────────

def test_fingerprint_guard_detects_deferred_reuse(monkeypatch):
    """A live entry whose fingerprint does not match the plan-opts fingerprint means the
    pinned client was reused ungated — the guard must flag it."""
    class Entry:
        fingerprint = "stale-bypass-fp"

    monkeypatch.setattr(engine, "_live_clients", {"sk": Entry()})
    monkeypatch.setattr(engine, "_compute_fingerprint",
                        lambda opts, **kw: "fresh-plan-fp")
    assert engine._plan_client_fingerprint_ok(None, "sk", object(), "", "", "") is False


@pytest.mark.parametrize("entry, ok", [
    ({"gate": "plan"}, True),               # another effort, say: the plan's own client
    ({"gate": "default"}, False), ({"gate": ""}, False), ({"gate": "bypassPermissions"}, False),
    ({"gate": "plan", "account": "work"}, False), ({"gate": "plan", "backend": "ollama:x"}, False),
])
def test_a_client_with_the_same_gate_serves_a_plan_turn_with_other_options(monkeypatch, entry, ok):
    """While agents hold it. The news about the first of them waited for the last."""
    held = engine._LiveEntry(client=None, fingerprint="another-fp", last_used=0.0, idle_task=None, session_key="sk", **entry)
    monkeypatch.setattr(engine, "_live_clients", {"sk": held})
    monkeypatch.setattr(engine, "_compute_fingerprint", lambda opts, **kw: "fresh-plan-fp")

    class Opts:
        permission_mode = "plan"
    assert engine._plan_client_fingerprint_ok(None, "sk", Opts(), "", "", "") is ok


def test_fingerprint_guard_refuses_when_it_cannot_tell(monkeypatch):
    class Entry:
        fingerprint = "fp"
    monkeypatch.setattr(engine, "_live_clients", {"sk": Entry()})
    monkeypatch.setattr(engine, "_compute_fingerprint", lambda opts, **kw: 1 / 0)
    assert engine._plan_client_fingerprint_ok(None, "sk", object(), "", "", "") is False


def test_fingerprint_guard_ok_when_no_entry(monkeypatch):
    monkeypatch.setattr(engine, "_live_clients", {})
    assert engine._plan_client_fingerprint_ok(None, "sk", object(), "", "", "") is True
