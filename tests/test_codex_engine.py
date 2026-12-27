"""Contract tests for the isolated Codex provider adapter."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import codex_engine


def _named(name: str, **attrs):
    instance = type(name, (), {})()
    for key, value in attrs.items():
        setattr(instance, key, value)
    return instance


class _Dump:
    def __init__(self, data):
        self.data = data

    def model_dump(self, **_kwargs):
        return self.data


def test_normalize_text_tool_subagent_error_and_rate_limit():
    text = _named("AgentMessageDeltaNotification", delta="hello")
    note = SimpleNamespace(payload=text)
    assert list(codex_engine.normalize_notification(note)) == [
        {"type": "text_delta", "text": "hello"}
    ]

    command = _named("CommandExecutionThreadItem", command="pwd", cwd=Path("/tmp"))
    started = _named("ItemStartedNotification", item=SimpleNamespace(root=command))
    assert list(codex_engine.normalize_notification(SimpleNamespace(payload=started)))[0]["name"] == "Bash"

    collab = _named(
        "CollabAgentToolCallThreadItem", receiver_thread_ids=["child-1"],
        status="completed", prompt="Inspect tests", id="call-1", tool="spawn_agent",
    )
    completed = _named("ItemCompletedNotification", item=SimpleNamespace(root=collab))
    subagent = list(codex_engine.normalize_notification(SimpleNamespace(payload=completed)))[0]
    assert subagent == {
        "type": "subagent", "subtype": "notification", "task_id": "child-1",
        "description": "Inspect tests", "status": "completed", "summary": None,
        "last_tool_name": None,
    }

    error = _named(
        "ErrorNotification", will_retry=False,
        error=SimpleNamespace(message="boom"),
    )
    err_event = list(codex_engine.normalize_notification(SimpleNamespace(payload=error)))[0]
    assert err_event["type"] == "error"
    assert str(err_event["exc"]) == "boom"

    snapshot = _Dump({"primary": {"usedPercent": 20}})
    rate = _named("AccountRateLimitsUpdatedNotification", rate_limits=snapshot)
    rate_event = list(codex_engine.normalize_notification(SimpleNamespace(payload=rate)))[0]
    assert rate_event["type"] == "rate_limit"
    assert rate_event["snapshot"]["primary"]["usedPercent"] == 20


class _FakeTurnHandle:
    def __init__(self, notifications):
        self.notifications = notifications
        self.interrupt_calls = 0

    async def stream(self):
        for notification in self.notifications:
            yield notification

    async def interrupt(self):
        self.interrupt_calls += 1


class _FakeThread:
    def __init__(self, thread_id, notifications):
        self.id = thread_id
        self.handle = _FakeTurnHandle(notifications)
        self.turn_kwargs = None

    async def turn(self, prompt, **kwargs):
        self.turn_kwargs = {"prompt": prompt, **kwargs}
        return self.handle


class _FakeCodex:
    instances = []
    notifications = []

    def __init__(self):
        self.started = None
        self.resumed = None
        self.closed = False
        self.thread = None
        self.__class__.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        await self.close()

    async def account(self):
        return _Dump({"account": {"type": "chatgpt", "planType": "team"}})

    async def models(self):
        return _Dump({"data": [{
            "model": "gpt-listed", "displayName": "GPT Listed", "hidden": False,
            "isDefault": True, "defaultReasoningEffort": "medium",
            "supportedReasoningEfforts": [{"reasoningEffort": "medium"}],
        }]})

    async def thread_start(self, **kwargs):
        self.started = kwargs
        self.thread = _FakeThread("thread-new-123", self.notifications)
        return self.thread

    async def thread_resume(self, thread_id, **kwargs):
        self.resumed = {"thread_id": thread_id, **kwargs}
        self.thread = _FakeThread(thread_id, self.notifications)
        return self.thread

    async def close(self):
        self.closed = True


def _adapter_notifications():
    agent = _named("AgentMessageThreadItem", text="final answer")
    item = _named("ItemCompletedNotification", item=SimpleNamespace(root=agent))
    breakdown = SimpleNamespace(
        input_tokens=11, output_tokens=7, cached_input_tokens=3,
        reasoning_output_tokens=2, total_tokens=23,
    )
    usage = SimpleNamespace(last=breakdown, model_context_window=200_000)
    usage_note = _named("ThreadTokenUsageUpdatedNotification", token_usage=usage)
    completed = _named("TurnCompletedNotification", turn=SimpleNamespace(duration_ms=125))
    return [SimpleNamespace(payload=item), SimpleNamespace(payload=usage_note), SimpleNamespace(payload=completed)]


@pytest.mark.asyncio
async def test_run_start_resume_usage_and_interrupt(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    _FakeCodex.instances.clear()
    _FakeCodex.notifications = _adapter_notifications()
    monkeypatch.setattr(
        codex_engine, "_sdk",
        lambda: (_FakeCodex, SimpleNamespace(deny_all="deny_all"), SimpleNamespace(full_access="full", read_only="read")),
    )
    ctx = {"running": {}, "DATA": tmp_path}

    gen = codex_engine.run_codex_engine(
        project_name="demo", cwd=str(tmp_path), prompt="do it", session_key="chat:demo",
        model="gpt-test", effort="high", ctx=ctx,
    )
    first = await anext(gen)
    assert first == {"type": "text", "text": "final answer"}
    handle = ctx["running"]["chat:demo"]
    await handle.interrupt()
    events = [first]
    async for event in gen:
        events.append(event)

    instance = _FakeCodex.instances[-1]
    assert instance.started["approval_mode"] == "deny_all"
    assert instance.started["sandbox"] == "full"
    assert "$HOME/CLAUDE.md" in instance.started["developer_instructions"]
    assert handle.interrupt_calls == 1
    assert events[-1]["type"] == "result"
    assert events[-1]["thread_id"] == "thread-new-123"
    assert events[-1]["usage"]["total_tokens"] == 23
    assert events[-2] == {"type": "context", "context_tokens": 23, "context_window": 200000,
                          "context_warn_at": 150000, "context_warn_red": 180000}
    assert instance.closed is True
    assert (tmp_path / "codex_usage.jsonl").is_file()

    resumed = [event async for event in codex_engine.run_codex_engine(
        project_name="demo", cwd=str(tmp_path), prompt="continue", session_key="chat:demo",
        resume_thread_id="thread-existing-9", ctx=ctx, plan_mode=True,
    )]
    resumed_instance = _FakeCodex.instances[-1]
    assert resumed_instance.resumed["thread_id"] == "thread-existing-9"
    assert resumed_instance.resumed["sandbox"] == "read"
    assert resumed[-1]["thread_id"] == "thread-existing-9"


def test_rollout_context_after_compaction_and_a_partial_write(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    linked = tmp_path / "extra"
    linked.symlink_to(sessions)
    file = linked / "rollout-date-test-thread.jsonl"

    def count(n):
        return json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
            "last_token_usage": {"total_tokens": n}, "total_token_usage": {"total_tokens": 9_800_000},
            "model_context_window": 258400}}}) + "\n"

    file.write_text("x" * 550_000 + "\n" + count(245195) + count(24218) + count(True) + '{"type":')
    thread = {"path": str(file)}
    reading = codex_engine.thread_contexts({"test-thread": thread}, tmp_path)["test-thread"]
    assert reading == {"context_tokens": 24218, "context_window": 258400,
                       "context_warn_at": 193800, "context_warn_red": 232560}
    assert codex_engine._thread_context("different-thread", thread)["context_tokens"] is None
    elsewhere = tmp_path / file.name
    elsewhere.write_text(count(11))
    assert codex_engine._thread_context("test-thread", {"path": str(elsewhere)})["context_tokens"] is None


def test_ledger_recovers_last_valid_reading_for_the_exact_thread(tmp_path):
    rows = [
        {"thread_id": "one", "total_tokens": 24218, "context_window": 258400},
        {"thread_id": "one", "total_tokens": 221473, "context_window": 258400},
        {"thread_id": "two", "total_tokens": 456, "context_window": 99000},
        {"thread_id": "one", "total_tokens": 0},
    ]
    (tmp_path / "codex_usage.jsonl").write_text("\n".join(map(json.dumps, rows)))
    thread = {"tokenUsage": {"total": {"totalTokens": 33_089_513}}}
    readings = codex_engine.thread_contexts(dict.fromkeys(("one", "two", "unknown"), thread), tmp_path)
    assert readings["one"]["context_tokens"] == 221473
    assert readings["two"]["context_window"] == 99000
    assert readings["unknown"]["context_tokens"] is None


def test_context_compaction_is_a_divider_live_and_on_reload():
    item = _named("ContextCompactionThreadItem")
    event = _named("ItemCompletedNotification", item=SimpleNamespace(root=item))
    assert [e["type"] for e in codex_engine.normalize_notification(SimpleNamespace(payload=event))] == ["compact"]
    history = {"thread": {"turns": [{"items": [{"type": "contextCompaction", "id": "c", "completedAtMs": 3000}]}]}}
    assert codex_engine.history_messages(history) == [
        {"role": "compact", "text": "", "tools": [], "uuid": "c", "ts": 3000}]


@pytest.mark.asyncio
async def test_a_turn_makes_the_stored_limits_due_again(monkeypatch, tmp_path):
    """The badge asks for the limits every few minutes; a turn has just spent some of them, so the
    next poll must not show the number from before it."""
    monkeypatch.setenv("CODEX_ENABLED", "true")
    _FakeCodex.notifications = _adapter_notifications()
    monkeypatch.setattr(
        codex_engine, "_sdk",
        lambda: (_FakeCodex, SimpleNamespace(deny_all="deny_all"), SimpleNamespace(full_access="full", read_only="read")),
    )

    async def read(account=None):
        return {"primary": {"usedPercent": 5, "windowDurationMins": 300}}
    monkeypatch.setattr(codex_engine, "read_rate_limits", read)
    await codex_engine.refresh_rate_limits(tmp_path)
    assert codex_engine.refresh_rate_limits(tmp_path) is None
    [event async for event in codex_engine.run_codex_engine(
        project_name="demo", cwd=str(tmp_path), prompt="do it", session_key="chat:demo",
        model="gpt-test", ctx={"running": {}, "DATA": tmp_path},
    )]
    due = codex_engine.refresh_rate_limits(tmp_path)
    assert due is not None
    await due


@pytest.mark.asyncio
async def test_disabled_adapter_rejects_without_importing_sdk(monkeypatch):
    monkeypatch.setenv("CODEX_ENABLED", "false")
    monkeypatch.setattr(codex_engine, "_sdk", lambda: (_ for _ in ()).throw(AssertionError("must stay lazy")))
    events = [event async for event in codex_engine.run_codex_engine(
        project_name="demo", cwd="/tmp", prompt="hello", session_key="demo",
    )]
    assert len(events) == 1
    assert events[0]["type"] == "error"
    assert "CODEX_ENABLED=false" in str(events[0]["exc"])


@pytest.mark.asyncio
async def test_provider_info_adds_configured_models_missing_from_live_registry(monkeypatch):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    monkeypatch.setenv("CODEX_EXTRA_MODELS", "gpt-6-astra, gpt-listed, invalid model")
    monkeypatch.setattr(
        codex_engine, "_sdk",
        lambda: (_FakeCodex, SimpleNamespace(deny_all="deny_all"), SimpleNamespace()),
    )
    monkeypatch.setattr(codex_engine, "_registry_cache", {"ts": 0.0, "data": None})

    info = await codex_engine.provider_info(force=True)

    assert [model["value"] for model in info["models"]] == ["gpt-listed", "gpt-6-astra"]
    assert info["models"][1]["reasoning_levels"] == list(codex_engine.CODEX_REASONING_LEVELS)


class _FakeCodexWithConfig(_FakeCodex):
    configs = []

    def __init__(self, config=None):
        super().__init__()
        self.__class__.configs.append(config)


@pytest.mark.asyncio
async def test_the_project_env_reaches_the_codex_process_and_its_shell(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    _FakeCodexWithConfig.instances.clear()
    _FakeCodexWithConfig.configs.clear()
    _FakeCodexWithConfig.notifications = _adapter_notifications()
    monkeypatch.setattr(
        codex_engine, "_sdk",
        lambda: (_FakeCodexWithConfig, SimpleNamespace(deny_all="deny_all"),
                 SimpleNamespace(full_access="full", read_only="read")),
    )
    ctx = {"running": {}, "DATA": tmp_path}
    env = {"TELEGRAM_BOT_TOKEN": "tg-tok", "OPENAI_API_KEY": "sk-proj", "COPS_MEDIA_DIR": str(tmp_path / "m")}
    events = [e async for e in codex_engine.run_codex_engine(
        project_name="demo", cwd=str(tmp_path), prompt="go", session_key="chat:demo", ctx=ctx, env=env)]
    assert events[-1]["type"] == "result"
    (config,) = _FakeCodexWithConfig.configs
    assert config.env["TELEGRAM_BOT_TOKEN"] == "tg-tok"
    assert "OPENAI_API_KEY" not in config.env            # never a reason to bill an API key
    assert config.env["PATH"].split(os.pathsep)[0] == codex_engine.adapter_env.TOOLS_DIR
    assert "shell_environment_policy.ignore_default_excludes=true" in config.config_overrides
    assert "cockpit-img" in _FakeCodexWithConfig.instances[-1].started["developer_instructions"]


@pytest.mark.asyncio
async def test_without_a_project_env_the_default_client_is_used(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    _FakeCodexWithConfig.configs.clear()
    _FakeCodexWithConfig.notifications = _adapter_notifications()
    monkeypatch.setattr(
        codex_engine, "_sdk",
        lambda: (_FakeCodexWithConfig, SimpleNamespace(deny_all="deny_all"),
                 SimpleNamespace(full_access="full", read_only="read")),
    )
    for env in (None, {}):       # no project env, or an empty one (a project without secrets.env)
        [e async for e in codex_engine.run_codex_engine(
            project_name="demo", cwd=str(tmp_path), prompt="go", session_key="chat:demo",
            ctx={"running": {}, "DATA": tmp_path}, env=env)]
    assert _FakeCodexWithConfig.configs == [None, None]


# ---------------------------------------------------------------------------
# The default model is the live registry's, never an id baked into the code. A hardcoded
# "gpt-5.6-sol" outlived the model itself (retired 2026-12-23) and was stamped into new chats.

def test_no_model_id_is_baked_in_when_codex_model_is_unset():
    import subprocess
    import sys
    env = {k: v for k, v in os.environ.items() if k != "CODEX_MODEL"}
    out = subprocess.run(
        [sys.executable, "-c", "import codex_engine; print(repr(codex_engine.DEFAULT_CODEX_MODEL))"],
        cwd=str(Path(codex_engine.__file__).parent), env=env, capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == "''"


def test_default_model_is_the_override_then_the_cached_registry_default(monkeypatch):
    import time
    cached = {"ts": time.time(), "data": {"models": [
        {"value": "gpt-old", "default": False}, {"value": "gpt-current", "default": True},
    ]}}
    monkeypatch.setattr(codex_engine, "_registry_cache", cached)
    monkeypatch.setattr(codex_engine, "DEFAULT_CODEX_MODEL", "")
    assert codex_engine.default_model() == "gpt-current"
    monkeypatch.setattr(codex_engine, "DEFAULT_CODEX_MODEL", "gpt-operator")
    assert codex_engine.default_model() == "gpt-operator"
    monkeypatch.setattr(codex_engine, "DEFAULT_CODEX_MODEL", "")
    monkeypatch.setattr(codex_engine, "_registry_cache", {"ts": 0.0, "data": None})
    assert codex_engine.default_model() == ""
    # A read older than the TTL is not believed: the run asks the registry again.
    cached["ts"] = time.time() - codex_engine._REGISTRY_TTL_SEC - 1
    monkeypatch.setattr(codex_engine, "_registry_cache", cached)
    assert codex_engine.default_model() == ""


@pytest.mark.asyncio
async def test_a_run_with_no_model_anywhere_asks_the_live_registry(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    monkeypatch.setattr(codex_engine, "DEFAULT_CODEX_MODEL", "")
    monkeypatch.setattr(codex_engine, "_registry_cache", {"ts": 0.0, "data": None})
    _FakeCodex.instances.clear()
    _FakeCodex.notifications = _adapter_notifications()
    monkeypatch.setattr(
        codex_engine, "_sdk",
        lambda: (_FakeCodex, SimpleNamespace(deny_all="deny_all"), SimpleNamespace(full_access="full", read_only="read")),
    )
    events = [event async for event in codex_engine.run_codex_engine(
        project_name="demo", cwd=str(tmp_path), prompt="go", session_key="chat:demo",
        ctx={"running": {}, "DATA": tmp_path},
    )]
    instance = _FakeCodex.instances[-1]
    # Not None: the app-server would then fall back to the operator's own ~/.codex/config.toml.
    assert instance.started["model"] == "gpt-listed"
    assert instance.thread.turn_kwargs["model"] == "gpt-listed"
    assert events[-1]["type"] == "result" and events[-1]["model"] == "gpt-listed"


@pytest.mark.asyncio
async def test_chat_pick_reaches_the_codex_client_and_never_falls_back(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    monkeypatch.setattr(codex_engine, "_sdk", lambda: (
        _FakeCodex, SimpleNamespace(deny_all="deny_all"), SimpleNamespace(full_access="full", read_only="read")))
    monkeypatch.setattr(_FakeCodex, "notifications", _adapter_notifications())
    seen = []

    def client(env, account):
        seen.append(account)
        return _FakeCodex()

    monkeypatch.setattr(codex_engine, "client", client)
    monkeypatch.setattr(codex_engine.codex_accounts, "can_run", lambda aid: aid == "work")
    for aid in ("work", "removed"):
        events = [e async for e in codex_engine.run_codex_engine(
            project_name="demo", cwd=str(tmp_path), prompt="hello", session_key="chat:demo", model="gpt-test",
            codex_account=aid, ctx={"running": {}, "DATA": tmp_path})]
        assert events[-1]["type"] == ("result" if aid == "work" else "error")
    assert seen == ["work"]


@pytest.mark.asyncio
async def test_signed_out_default_does_not_hide_other_codex_choices(monkeypatch):
    monkeypatch.setenv("CODEX_ENABLED", "true")
    monkeypatch.setattr(codex_engine, "_sdk", lambda: (_FakeCodex, None, None))
    monkeypatch.setattr(codex_engine.codex_accounts, "list_accounts", lambda: [
        {"id": "main", "active": True, "signed_in": False},
        {"id": "work", "active": False, "signed_in": True}])
    probes = []

    def client(account=None):
        probes.append(account)
        return _FakeCodex()

    monkeypatch.setattr(codex_engine, "client", client)
    info = await codex_engine.provider_info(force=True)
    assert probes == ["work"] and info["available"] and info["models"]
    assert info["plan_type"] is None
    assert codex_engine.codex_accounts.active_id() == "main"
