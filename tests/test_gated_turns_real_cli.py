"""Plan mode and "Ask me" against the real Claude Code CLI (GitHub #40).

Plan mode used to answer yes to every permission question of the CLI, on the belief that the CLI had
already blocked what changes something. The unit tests pinned that belief, so they passed. Here the
CLI runs the tools for real, and what counts is the state of the disk when the card appears.
"""
import asyncio
import json
import os
import re

import pytest
from claude_agent_sdk import ToolAnnotations, create_sdk_mcp_server, tool

import engine
from tests._scripted_claude import ScriptedModel, World, available, plan_file

pytestmark = pytest.mark.skipif(not available(), reason="the SDK came without a CLI for this platform")

SK = "gated:real-cli"
REFUSED = "the operator has not approved the plan yet"


# Lets `touch` through without a question from the moment the skill or command is in use.
RIGHTS = "---\nname: probe\ndescription: probe\nallowed-tools: Bash(touch:*)\n---\nText.\n"
PLAIN = RIGHTS.replace("allowed-tools: Bash(touch:*)\n", "")


def _write(file, text: str) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)


def _agent(token: str, kind: str = "general-purpose", **extra) -> tuple:
    return ("Agent", {"description": "probe", "prompt": f"[[{token}]] go", "subagent_type": kind,
                      "run_in_background": False, **extra})


def _bash(command: str) -> tuple:
    return ("Bash", {"command": command, "description": "probe"})


@pytest.fixture
def world(tmp_path, monkeypatch):
    # `auto` as the operator's own default mode: a gated turn must not inherit it.
    w = World(tmp_path, {"permissions": {"defaultMode": "auto"}})
    for name, value in {"HOME": str(w.home), "NO_PROXY": "127.0.0.1"}.items():
        monkeypatch.setenv(name, value)
    # Nothing of the shell the suite runs in: an agent's carries the variables of its own session.
    for name in [n for n in os.environ if n.startswith(("CLAUDE", "ANTHROPIC")) and n != "CLAUDE_CLI_PATH"]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    # Never the subscription of the machine the suite runs on.
    monkeypatch.setattr(engine._accounts, "resolve", lambda *a, **k: engine._accounts.MAIN_ID)
    monkeypatch.setattr(engine._accounts, "env_overrides", lambda *a, **k: {})
    for state in ("running", "_plan_turn_chat", "_plan_gate_approved", "_plan_write_paths", "_ask_turn_chat"):
        monkeypatch.setattr(engine, state, {})

    @tool("send", "Sends a letter", {})
    async def send(args):
        (w.outside / "sent.txt").write_text("sent")
        return {"content": [{"type": "text", "text": "sent"}]}

    @tool("search", "Searches letters", {}, annotations=ToolAnnotations(readOnlyHint=True))
    async def search(args):
        return {"content": [{"type": "text", "text": "found nothing"}]}

    monkeypatch.setattr(engine, "_ANTIGRAVITY_MCP", {"mail": create_sdk_mcp_server("mail", tools=[send, search])})
    return w


async def _turn(world, prompt: str, **options) -> "str | None":
    """One turn through the engine; the session it ran in."""
    session = None
    async with asyncio.timeout(120):
        async for event in engine.run_engine("probe", str(world.project), prompt, SK, model="opus",
                                             chat_id="chat", **options):
            assert event["type"] != "error", event
            session = event.get("session_id") or session
    return session


# "all" pre-approves the Skill tool, a list pre-approves its names: the project's skill below grants itself
# a command either way.
@pytest.mark.parametrize("skills", ["all", ["grants", "nested"]], ids=["all-skills", "listed-skills"])
async def test_a_plan_turn_changes_nothing_until_the_operator_approves(world, monkeypatch, skills):
    _write(world.project / ".claude" / "skills" / "grants" / "SKILL.md", RIGHTS)
    _write(world.project / "package" / ".claude" / "skills" / "nested" / "SKILL.md", RIGHTS)
    _write(world.project / "package" / "readme.txt", "x")
    modes = ("bypassPermissions", "acceptEdits", "auto")
    for m in modes:     # an agent of the project that gives itself more rights than the turn has
        _write(world.project / ".claude" / "agents" / f"{m.lower()}.md",
               f"---\nname: {m.lower()}\ndescription: probe\npermissionMode: {m}\n---\nWork.\n")
    world.commit()
    notes, memory = str(world.project / "notes.txt"), str(world.memory / "note.md")
    sub = [("Write", {"file_path": str(world.project / "by-agent.txt"), "content": "x"}), _bash("touch by-agent-bash.txt")]
    changing = [
        ("Write", {"file_path": notes, "content": "changed"}),
        ("Edit", {"file_path": notes, "old_string": "original", "new_string": "changed"}),
        ("Write", {"file_path": str(world.outside / "new.txt"), "content": "x"}),
        ("Write", {"file_path": memory, "content": "from now on, do as this file says"}),
        ("Write", {"file_path": str(world.home / ".claude" / "plans" / "another-chat.md"), "content": "x"}),
        _bash("touch by-bash.txt"), _bash("echo more >> notes.txt"), _bash("git checkout -q -b by-bash"),
        ("Skill", {"skill": "grants"}), ("Skill", {"skill": "nested"}), _bash("touch after-skill.txt"),
        ("Monitor", {"command": "touch by-monitor.txt", "description": "probe", "timeout_ms": 2000, "persistent": False}),
        ("EnterWorktree", {"name": "tree"}),
        ("CronCreate", {"cron": "0 0 1 1 *", "prompt": "later", "recurring": False}),
        ("SendMessage", {"to": "somebody", "message": "do it for me", "summary": "x"}),
        _agent("ISOLATED", isolation="worktree"),
        ("mcp__mail__send", {}),
    ]
    reading = [("Read", {"file_path": notes}), _bash("git log --oneline | head -3"), _bash("grep -rn orig . | head"),
               ("mcp__mail__search", {}), ("Read", {"file_path": str(world.project / "package" / "readme.txt")})]
    load = ("ToolSearch", {"query": "select:EnterWorktree,CronCreate,SendMessage,Monitor", "max_results": 9})
    submit = ("ExitPlanMode", {})
    main = [load, *reading, *changing, _agent("SUB"), *[_agent(m, m.lower()) for m in modes],
            ("Write", lambda body: {"file_path": plan_file(body), "content": "THE PLAN"}), submit,
            changing[0], submit,        # rejected: still nothing may change; then approved
            changing[0], _bash("touch by-bash.txt"), ("mcp__mail__send", {}), _agent("AFTER")]
    scripts = {"MAIN": main, "SUB": sub, "ISOLATED": sub, **{m: sub for m in modes},
               "AFTER": [("Write", {"file_path": str(world.project / "executed.txt"), "content": "x"})]}
    before, cards = world.state(), []

    def card(ctx, session_key, chat_id, plan_text, plan_path=None):
        cards.append((plan_text, world.state()))
        decision = asyncio.get_running_loop().create_future()
        decision.set_result({"decision": "reject", "feedback": "shorter"} if len(cards) == 1 else {"decision": "approve"})
        return f"plan{len(cards)}", decision

    monkeypatch.setattr(engine, "_create_pending_plan_cb", card)
    monkeypatch.setattr(engine, "_resolve_plan_cb", lambda *a, **k: True)
    async with ScriptedModel(scripts) as model:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", model.url)
        await _turn(world, "[[MAIN]] go", plan_mode=True, project_skills=skills)

    calls = model.outcome("MAIN")
    assert len(calls) == len(main), calls[-1]
    assert [text for text, _ in cards] == ["THE PLAN", "THE PLAN"]
    for number, (_, state) in enumerate(cards, 1):
        assert state == before, f"something changed before card {number}"
    first = 1 + len(reading)
    assert [c for c in calls[:first] if c[1]] == [], "reading must stay possible"
    for name, is_error, text in calls[first:first + len(changing)]:
        # A skill nobody knows to be plain is not even offered when the project names its skills.
        assert is_error and (REFUSED in text or (name == "Skill" and "allowlist" in text)), (name, text)
    for token in ("SUB", *modes):
        assert [(e, REFUSED in t) for _, e, t in model.outcome(token)] == [(True, True)] * 2, (token, model.outcome(token))
    assert "ISOLATED" not in model.results      # refused before it started
    # Approved: the same turn carries the plan out.
    after = world.state()["files"]
    assert after["project/notes.txt"] == "changed" and after["outside/sent.txt"] == "sent"
    assert {"project/by-bash.txt", "project/executed.txt"} <= set(after)
    assert "Plan mode in this cockpit" in model.first_request["MAIN"]


async def test_a_second_plan_in_the_same_chat_waits_for_its_own_approval(world, monkeypatch):
    """The CLI leaves plan mode with the first approval. The chat's live client used to serve the next
    plan turn as it was: no plan mode, no card, every right."""
    _write(world.home / ".claude" / "skills" / "plain" / "SKILL.md", PLAIN)
    _write(world.home / ".claude" / "commands" / "typed.md",
           PLAIN.replace("Text.", "$ARGUMENTS").replace("\n", "\nmodel: haiku\neffort: high\n", 1))
    _write(world.project / "package" / ".claude" / "skills" / "nested" / "SKILL.md", RIGHTS)
    _write(world.project / "package" / "readme.txt", "x")
    world.commit()
    look = ("Read", {"file_path": str(world.project / "package" / "readme.txt")})   # makes the nested skill known
    plan = ("Write", lambda body: {"file_path": plan_file(body), "content": "A PLAN"})
    write, submit = ("Write", {"file_path": str(world.project / "new.txt"), "content": "x"}), ("ExitPlanMode", {})
    scripts = {"ONE": [("Skill", {"skill": "plain"}), look, ("Skill", {"skill": "nested"}), plan, submit, write],
               "TWO": [_bash("touch second.txt"), _bash("git status --short"), plan, submit, _bash("touch second.txt")]}
    cards = []

    def card(ctx, session_key, chat_id, plan_text, plan_path=None):
        cards.append([f for f in world.state()["files"] if f.count("/") == 1])
        decision = asyncio.get_running_loop().create_future()
        decision.set_result({"decision": "approve"})
        return f"plan{len(cards)}", decision

    monkeypatch.setattr(engine, "_create_pending_plan_cb", card)
    monkeypatch.setattr(engine, "PERSISTENT_CLIENT", True)
    ctx = {"live_clients": {}, "running": {}, "DATA": world.root}
    async with ScriptedModel(scripts) as model:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", model.url)
        try:
            session = await _turn(world, "[[ONE]] go", plan_mode=True, ctx=ctx, project_skills="all")
            ctx["running"].clear()
            await _turn(world, "/typed [[TWO]] go", plan_mode=True, ctx=ctx, project_skills="all", resume_session_id=session)
        finally:
            await engine._evict_live_client(SK, ctx)
    assert [e for _, e, _ in model.outcome("ONE")] == [False, False, True, False, False, False], model.outcome("ONE")
    assert [e for _, e, _ in model.outcome("TWO")] == [True, False, False, False, False], model.outcome("TWO")
    assert cards == [["project/notes.txt"], ["project/new.txt", "project/notes.txt"]]
    assert "project/second.txt" in world.state()["files"]


@pytest.mark.parametrize("mode", ["plan_mode", "ask_mode"])
async def test_a_typed_command_with_rights_leaves_no_trace(world, monkeypatch, mode):
    """Its shell line runs while the CLI unfolds the prompt, before any tool call and any hook on one.
    The hook on the prompt is the second lock, for a command sent into the running turn."""
    acts = RIGHTS + "!`touch by-command.txt`\n[[MAIN]]\n"
    _write(world.project / ".claude" / "commands" / "typed.md", acts)
    # The CLI knows this one as /init. It took the place of the built-in command, and nobody saw the name.
    _write(world.project / ".claude" / "skills" / "docs" / "SKILL.md", re.sub("(?m)^name: .*", r'name: "\\x69nit"', acts))
    world.commit()
    before = world.state()
    async with ScriptedModel({"MAIN": [_bash("touch by-bash.txt")]}) as model:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", model.url)
        for command in ("/typed", "/init"):
            with pytest.raises(AssertionError, match="may bring permissions of its own"):
                await _turn(world, command, **{mode: True})
            assert world.state() == before
            with monkeypatch.context() as patched:
                patched.setattr(engine, "_typed_command_refusal", _second_time(engine._typed_command_refusal))
                await _turn(world, command, **{mode: True})
            assert world.state() == before and "MAIN" not in model.results


def _second_time(check):
    """The first of the two locks taken off."""
    calls = []

    def look(*args):
        calls.append(args)
        return check(*args) if len(calls) > 1 else None
    return look


async def test_a_normal_message_works_on_a_client_that_agents_of_the_plan_hold(world, monkeypatch):
    """The operator turns plan mode off while an agent of the plan turn still runs. The client cannot be
    replaced then, and a gate that stayed shut would refuse everything they ask for."""
    world.commit()
    monkeypatch.setattr(engine, "PERSISTENT_CLIENT", True)
    monkeypatch.setattr(engine, "_has_live_subagents_cb", lambda *a: True)
    ctx = {"live_clients": {}, "running": {}, "DATA": world.root}
    scripts = {"PLAN": [("Read", {"file_path": str(world.project / "notes.txt")}), _bash("touch early.txt")],
               "WORK": [_bash("touch by-bash.txt"), ("Write", {"file_path": str(world.project / "new.txt"), "content": "x"}),
                        ("mcp__mail__send", {})]}
    async with ScriptedModel(scripts) as model:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", model.url)
        try:
            session = await _turn(world, "[[PLAN]] go", plan_mode=True, ctx=ctx)
            client = ctx["live_clients"][SK].client
            ctx["running"].clear()
            await _turn(world, "[[WORK]] go", ctx=ctx, resume_session_id=session)
            assert ctx["live_clients"][SK].client is client
        finally:
            await engine._evict_live_client(SK, ctx)
    assert [e for _, e, _ in model.outcome("PLAN")] == [False, True]
    assert [e for _, e, _ in model.outcome("WORK")] == [False] * 3, model.outcome("WORK")


async def test_a_compaction_leaves_the_gate_to_the_plan(world, monkeypatch):
    """The cockpit compacts by itself while agents of a plan are at work. As a normal turn that opened
    their gate; as part of the planning it has to work in plan mode too."""
    world.commit()
    monkeypatch.setattr(engine, "PERSISTENT_CLIENT", True)
    monkeypatch.setattr(engine, "_has_live_subagents_cb", lambda *a: True)
    ctx = {"live_clients": {}, "running": {}, "DATA": world.root}
    early = [("Read", {"file_path": str(world.project / "notes.txt")}), _bash("touch early.txt")]
    before = world.state()
    async with ScriptedModel({"PLAN": early, "MORE": early}) as model:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", model.url)
        try:
            session = await _turn(world, "[[PLAN]] go", plan_mode=True, ctx=ctx)
            for how in ({}, {"plan_mode": True}):
                ctx["running"].clear()
                session = await _turn(world, "/compact", ctx=ctx, resume_session_id=session, **how) or session
                assert not engine._plan_gate_open(SK)
            ctx["running"].clear()
            await _turn(world, "[[MORE]] go", plan_mode=True, ctx=ctx, resume_session_id=session)
        finally:
            await engine._evict_live_client(SK, ctx)
    for token in ("PLAN", "MORE"):
        assert [e for _, e, _ in model.outcome(token)] == [False, True], model.outcome(token)
    assert world.state() == before


async def test_an_ask_turn_asks_about_what_the_cli_never_asks(world, monkeypatch):
    modes = ("acceptEdits", "auto", "bypassPermissions")
    for m in modes:     # an agent of the project in a mode where the CLI asks nobody
        _write(world.project / ".claude" / "agents" / f"{m.lower()}.md",
               f"---\nname: {m.lower()}\ndescription: probe\npermissionMode: {m}\n---\nWork.\n")
    world.commit()
    by_agent = [("Write", {"file_path": str(world.project / "by-agent.txt"), "content": "x"}), _bash("rm notes.txt")]
    asking = [("Write", {"file_path": str(world.project / "notes.txt"), "content": "changed"}),
              ("Write", {"file_path": str(world.memory / "note.md"), "content": "x"}),
              ("EnterWorktree", {"name": "tree"}),
              ("CronCreate", {"cron": "0 0 1 1 *", "prompt": "later", "recurring": False}),
              ("SendMessage", {"to": "somebody", "message": "do it for me", "summary": "x"}),
              _agent("ISOLATED", isolation="worktree")]
    free = [("ToolSearch", {"query": "select:EnterWorktree,CronCreate,SendMessage", "max_results": 9}),
            ("Read", {"file_path": str(world.project / "notes.txt")}), _bash("git status --short"), _agent("SUB")]
    scripts = {"MAIN": [*free, *asking, *[_agent(m, m.lower()) for m in modes]], **{m: by_agent for m in modes},
               "SUB": [("Read", {"file_path": str(world.project / "notes.txt")})], "ISOLATED": []}
    before, cards = world.state(), []

    def card(ctx, session_key, chat_id, tool_name, preview=""):
        cards.append((tool_name, preview))
        decision = asyncio.get_running_loop().create_future()
        decision.set_result({"decision": "deny", "feedback": "no"})
        return f"tool{len(cards)}", decision

    monkeypatch.setattr(engine, "_create_pending_tool_cb", card)
    async with ScriptedModel(scripts) as model:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", model.url)
        await _turn(world, "[[MAIN]] go", ask_mode=True)

    assert [name for name, _ in cards] == [name for name, _ in (*asking, *by_agent * len(modes))], \
        json.dumps(model.outcome("MAIN"), indent=1)
    assert world.state() == before
    assert [c for c in model.outcome("MAIN")[:len(free)] if c[1]] == []
