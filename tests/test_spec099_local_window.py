"""spec-099 P1 + local search: what a run on the local backend is told, and what a cloud run is NOT.

Ollama truncates an oversized prompt silently (it drops the START: system prompt, tools), so the
CLI must know the real window; the meter reads the same number. The built-in WebSearch cannot
work there, so a local run gets its own tool. Every one of these must leave a cloud run alone.
"""
import asyncio
import sys
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).parent))

import local_search as ls
import ollama_backend as ob
import runtime as rt


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("OLLAMA_CONTEXT_WINDOW", "OLLAMA_DEFAULT_MODEL", "OLLAMA_LABEL",
                 "OLLAMA_MODEL_LABELS", "LOCAL_SEARCH_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OLLAMA_ENABLED", "true")
    ob.reset_cache()
    yield
    ob.reset_cache()


def _rc(backend: str) -> rt.RunContext:
    return rt.RunContext(origin_kind="chat", origin_id="p", provider="claude", backend=backend,
                         model="glimmer:30b" if backend else "opus", account="main", revision=0)


def _serve(monkeypatch, pinned: dict, digests: "dict | None" = None, trained: "int | None" = None):
    calls: list = []
    monkeypatch.setattr(ob, "_fetch_tags", lambda url: [
        {"name": n, "digest": (digests or {}).get(n, n)} for n in pinned])
    monkeypatch.setattr(ob, "_fetch_limits", lambda url, n: (calls.append(n), (pinned[n], trained))[1])
    return calls


# ───────────────────────── the window ─────────────────────────────────────────


async def test_a_pinned_num_ctx_wins_over_the_server_default(monkeypatch):
    monkeypatch.setenv("OLLAMA_CONTEXT_WINDOW", "131072")
    _serve(monkeypatch, {"glimmer:30b": 262144, "qwen:27b": None})
    info = await ob.backend_info(force=True)
    assert {m["value"]: m["context_window"] for m in info["models"]} == {
        "glimmer:30b": 262144, "qwen:27b": 131072}
    assert ob.context_window("glimmer:30b") == 262144


async def test_an_unknown_window_is_absent_not_guessed(monkeypatch):
    _serve(monkeypatch, {"qwen:27b": None})
    info = await ob.backend_info(force=True)
    assert "context_window" not in info["models"][0]
    assert ob.context_window("qwen:27b") is None
    monkeypatch.setenv("OLLAMA_CONTEXT_WINDOW", "lots")
    assert ob.context_window("qwen:27b") is None


async def test_a_build_is_asked_once_and_again_after_it_changes(monkeypatch):
    calls = _serve(monkeypatch, {"glimmer:30b": 262144})
    await ob.backend_info(force=True)
    await ob.backend_info(force=True)
    assert calls == ["glimmer:30b"]
    calls = _serve(monkeypatch, {"glimmer:30b": 131072}, digests={"glimmer:30b": "rebuilt"})
    await ob.backend_info(force=True)
    assert calls == ["glimmer:30b"] and ob.context_window("glimmer:30b") == 131072


async def test_the_window_never_exceeds_the_training_length(monkeypatch):
    """ollama lowers num_ctx to what the model was trained for; a bigger claim would let the
    prompt overflow silently — the exact failure this feature exists to prevent."""
    monkeypatch.setenv("OLLAMA_CONTEXT_WINDOW", "131072")
    _serve(monkeypatch, {"small:4b": None, "greedy:4b": 262144}, trained=32768)
    await ob.backend_info(force=True)
    assert ob.context_window("small:4b") == ob.context_window("greedy:4b") == 32768


@pytest.mark.parametrize("error, asked", [
    (urllib.error.HTTPError("u", 500, "bad model", None, None), ["broken:1b", "new:9b"]),
    (TimeoutError(), ["broken:1b"]),        # the box is gone: one timeout, not one per model
])
async def test_one_unreadable_model_costs_no_other_its_window(monkeypatch, error, asked):
    monkeypatch.setenv("OLLAMA_CONTEXT_WINDOW", "131072")
    _serve(monkeypatch, {"glimmer:30b": 262144, "small:4b": 32768})
    await ob.backend_info(force=True)
    calls = []

    def flaky(url, name):
        calls.append(name)
        if name == "broken:1b":
            raise error
        return (65536, None)

    monkeypatch.setattr(ob, "_fetch_limits", flaky)
    monkeypatch.setattr(ob, "_fetch_tags", lambda url: [
        {"name": n, "digest": n} for n in ("broken:1b", "new:9b", "glimmer:30b", "small:4b")])
    info = await ob.backend_info(force=True)
    assert info["available"] and len(info["models"]) == 4 and calls == asked
    assert ob.context_window("glimmer:30b") == 262144 and ob.context_window("small:4b") == 32768


def test_the_details_answer_is_parsed(monkeypatch):
    import io
    import json

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def answer(params, info):
        body = json.dumps({"parameters": params, "model_info": info}).encode()
        return lambda req, timeout: Resp(body)

    monkeypatch.setattr(ob.urllib.request, "urlopen", answer(
        "temperature                    1\nnum_ctx                        262144\ntop_k  64",
        {"general.architecture": "muse-glimmer", "muse-glimmer.context_length": 1048576}))
    assert ob._fetch_limits("http://box", "m") == (262144, 1048576)
    monkeypatch.setattr(ob.urllib.request, "urlopen", answer("temperature 1", {}))
    assert ob._fetch_limits("http://box", "m") == (None, None)


# ───────────────────────── the env overlay ────────────────────────────────────


def test_a_local_run_states_its_window_and_one_model_for_everything():
    env = rt.ollama_env_overlay(_rc("ollama"), base_url="http://box", context_window=262144).to_set
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "262144"
    for tier in ("HAIKU", "SONNET", "OPUS", "FABLE"):
        assert env[f"ANTHROPIC_DEFAULT_{tier}_MODEL"] == "glimmer:30b"
    assert env["CLAUDE_CODE_SUBAGENT_MODEL"] == "glimmer:30b"


def test_an_unknown_window_leaves_the_service_setting_alone():
    env = rt.ollama_env_overlay(_rc("ollama"), base_url="http://box").to_set
    assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in env
    assert "CLAUDE_CODE_MAX_CONTEXT_TOKENS" not in env


def test_a_cloud_run_keeps_the_operators_compaction_window():
    """Listing the variable among the names stripped from cloud runs would delete the service's
    own 500k and push cloud compaction to the full window — a cost bug, not a local one."""
    overlay = rt.ollama_env_overlay(_rc(""), context_window=262144)
    assert overlay.to_set == {}
    assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in overlay.to_unset
    assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in rt.OLLAMA_ENV_VAR_NAMES
    bot = (ROOT / "bot.py").read_text(encoding="utf-8")
    assert 'pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW"' not in bot


# ───────────────────────── labels ─────────────────────────────────────────────


async def test_labels_change_the_name_shown_never_the_id(monkeypatch):
    assert ob.label() == "Ollama (local)"
    monkeypatch.setenv("OLLAMA_LABEL", "Glimmer")
    monkeypatch.setenv("OLLAMA_MODEL_LABELS", "glimmer:30b=Glimmer 1.5; broken ;=x; qwen:27b = Qwen")
    _serve(monkeypatch, {"glimmer:30b": None, "other:4b": None})
    info = await ob.backend_info(force=True)
    assert ob.label() == "Glimmer"
    assert [(m["value"], m["label"]) for m in info["models"]] == [
        ("glimmer:30b", "Glimmer 1.5"), ("other:4b", "other:4b")]


# ───────────────────────── search ─────────────────────────────────────────────


def test_search_is_off_without_a_url(monkeypatch):
    assert ls.enabled() is False and ls.build_server() == {}
    monkeypatch.setenv("LOCAL_SEARCH_URL", "http://box:8097/")
    assert ls.search_url() == "http://box:8097" and set(ls.build_server()) == {"websearch"}


def test_results_are_deduplicated_and_capped():
    rows = [{"url": f"http://x/{i // 2}", "title": f"t{i}", "content": "a  b\n c"} for i in range(20)]
    text = ls.format_results("q", {"results": rows}, 3)
    assert text.count("http://x/") == 3 and "a b c" in text and "4." not in text


def test_an_empty_page_says_which_engines_failed():
    text = ls.format_results("q", {"results": [], "unresponsive_engines": [["bing", "timeout"]]}, 5)
    assert "No results" in text and "bing: timeout" in text


async def test_a_dead_search_instance_is_a_tool_error_not_an_exception(monkeypatch):
    monkeypatch.setenv("LOCAL_SEARCH_URL", "http://127.0.0.1:1")
    out = await ls.run_search({"query": "x"})
    assert out["is_error"] and "web_search failed" in out["content"][0]["text"]
    assert (await ls.run_search({"query": " "}))["is_error"]


def test_role_tool_lists_get_the_replacement():
    from claude_agent_sdk import AgentDefinition
    roster = {"researcher": AgentDefinition(description="d", prompt="p", tools=["Bash", "WebSearch"]),
              "free": AgentDefinition(description="d", prompt="p")}
    out = ls.swap_agent_tools(roster)
    assert out["researcher"].tools == ["Bash", ls.TOOL_ID] and out["free"].tools is None
    assert roster["researcher"].tools == ["Bash", "WebSearch"], "the shared roster must not be mutated"
    assert ls.swap_agent_tools(None) is None


def test_a_role_written_to_stay_offline_stays_offline():
    from claude_agent_sdk import AgentDefinition
    roster = {"offline": AgentDefinition(description="d", prompt="p", disallowedTools=["WebSearch", "WebFetch"])}
    assert ls.swap_agent_tools(roster)["offline"].disallowedTools == [ls.TOOL_ID, "WebFetch"]


# ───────────────────────── what run_engine hands the SDK ──────────────────────


async def _options_for(monkeypatch, tmp_path, backend: str):
    """Run the real run_engine up to the point where it builds ClaudeAgentOptions."""
    import engine
    seen = {}

    class Stop(Exception):
        pass

    def capture(**kw):
        seen.update(kw)
        raise Stop

    monkeypatch.setattr(engine, "ClaudeAgentOptions", capture)
    monkeypatch.setattr(engine, "audit", lambda *a, **k: None)
    gen = engine.run_engine("p", str(tmp_path), "hi", "p:1", ephemeral=True, backend=backend,
                            model="glimmer:30b" if backend else "opus",
                            system_prompt={"type": "preset", "preset": "claude_code", "append": ""})
    try:
        async with asyncio.timeout(20):
            async for _ in gen:
                pass
    except Stop:
        pass
    assert seen, "run_engine never built its options"
    return seen


async def test_a_local_run_gets_the_whole_set(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCAL_SEARCH_URL", "http://box:8097")
    monkeypatch.setenv("OLLAMA_CONTEXT_WINDOW", "131072")
    o = await _options_for(monkeypatch, tmp_path, "ollama")
    assert o["env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "131072"
    assert "WebSearch" in o["disallowed_tools"] and "websearch" in o["mcp_servers"]
    assert ls.TOOL_ID in o["system_prompt"]["append"]
    contract = o["extra_args"]["append-subagent-system-prompt"]
    assert ls.SUBAGENT_PROMPT in contract and ls.PROMPT not in contract, \
        "most roles have no search tool: they must not be told to call one"
    assert o["agents"] and all(a.model is None for a in o["agents"].values())
    assert not any("WebSearch" in (a.tools or []) for a in o["agents"].values())
    append = o["system_prompt"]["append"]
    assert "claude-sonnet" not in append and "pinned in their own definition" not in append
    assert "every agent type runs on your own model" in append


async def test_a_cloud_run_is_untouched(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCAL_SEARCH_URL", "http://box:8097")
    monkeypatch.setenv("OLLAMA_CONTEXT_WINDOW", "131072")
    o = await _options_for(monkeypatch, tmp_path, "")
    assert "CLAUDE_CODE_MAX_CONTEXT_TOKENS" not in o["env"]
    assert "CLAUDE_CODE_SUBAGENT_MODEL" not in o["env"]
    assert "WebSearch" not in o["disallowed_tools"] and "websearch" not in o["mcp_servers"]
    assert ls.TOOL_ID not in o["system_prompt"]["append"]
    assert any(a.model for a in o["agents"].values())
    assert any("WebSearch" in (a.tools or []) for a in o["agents"].values())


async def test_a_changed_window_reconnects_a_live_client(monkeypatch, tmp_path):
    """The CLI reads the window at launch: a client started at 128K must not serve a 32K model."""
    import engine
    keys = []

    async def capture(ctx, session_key, opts, **kw):
        keys.append(engine._compute_fingerprint(opts, backend=kw["backend"]))
        raise asyncio.CancelledError

    monkeypatch.setattr(engine, "_get_or_create_live_client", capture)
    monkeypatch.setattr(engine, "audit", lambda *a, **k: None)

    async def turn(backend, window):
        monkeypatch.setenv("OLLAMA_CONTEXT_WINDOW", window)
        with pytest.raises(asyncio.CancelledError):
            async for _ in engine.run_engine(
                    "p", str(tmp_path), "hi", "p:1", ctx={"running": {}, "live_clients": {}}, backend=backend,
                    model="m", system_prompt={"type": "preset", "preset": "claude_code", "append": ""}):
                pass

    await turn("ollama", "131072")
    await turn("ollama", "131072")
    await turn("ollama", "32768")
    assert keys[0] == keys[1] != keys[2]
    keys.clear()
    await turn("", "131072")
    await turn("", "32768")
    assert keys[0] == keys[1], "a cloud client does not care about the local window"


# ───────────────────────── a wrap-up must not leave the box ───────────────────


@pytest.mark.parametrize("where", ["chat", "project"])
async def test_a_handoff_of_a_local_chat_is_refused(monkeypatch, tmp_path, where):
    import webapp

    async def leaked(*a, **k):
        raise AssertionError("a local chat reached the cloud summarizer")

    chat = {"id": "c1", "session_id": "s1", "backend": "ollama" if where == "chat" else None}
    monkeypatch.setattr(webapp, "_build_handoff", leaked)
    monkeypatch.setattr(webapp, "_load_chats", lambda ctx: {"p": {"active": "c1", "chats": [chat]}})
    ctx = {"running": {}, "sessions": {"p:1": "s1"}, "DATA": tmp_path}
    project = {"id": "p", "cwd": str(tmp_path), "backend": "ollama" if where == "project" else None}
    out = await webapp._rotate_session_core(ctx, project, "p:1", True)
    assert "cloud model" in out["refused"]
    assert ctx["sessions"] == {"p:1": "s1"} and ctx["running"] == {}, "nothing was reset"
