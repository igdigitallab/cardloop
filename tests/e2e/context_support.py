"""
One cockpit with all three engines scripted, and the page helpers of the context tests (spec-102).

* Claude: `e2e_fake_engine.py` as every other e2e test runs it, plus a few scripts appended to the
  private copy (a climbing turn, a background run, a compaction between turns, a sub-agent).
* Codex: the REAL `run_codex_engine`, its event mapping, ledger and history reader. Only
  `codex_engine.client`, `_start_compaction`, the account check and the three registry/history
  calls are replaced; the notifications are built from the SDK's own types.
* Grok: the real `grok_engine` against `tests/fake_grok_acp.py` in scenario mode.

Nothing here logs in, calls a model or reads a real CLI home.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from playwright.sync_api import expect

from . import grok_support as gs
from .conftest import (_build_app_copy, _claude_cli_env, _cockpit_process, _free_port, _login, _seed_data,
                       open_project, send_chat)

ENGINES = ("claude", "codex", "grok")

# What the context of each engine looks like. The assertions are the same for all three; only these
# numbers (the windows and request sizes of the engines) and the rows that have no value differ.
SPEC = {
    "claude": {
        "name": "Claude Code",
        "big": "e2e:bigctx",
        "before": "612K / 1M · 61%",
        "after": "72K / 1M · 7%",
        "change": r"612K → 72K · freed 88%",
        "compacts_at": "around 967K (97%)",
        # Claude knows the part compaction cannot remove and reports the cache lifetime.
        "rows": ["Free", "Compacts by itself", "Until auto-compact", "Fixed part", "Since last answer", "Prompt cache"],
    },
    "codex": {
        "name": "Codex",
        "big": "codex:bigctx",
        "before": "221K / 258K · 86%",
        "after": "24K / 258K · 9%",
        "change": r"221K → 24K · freed 89%",
        "compacts_at": "around 245K (95%)",
        "rows": ["Free", "Compacts by itself", "Until auto-compact", "Since last answer"],
    },
    "grok": {
        "name": "Grok",
        "big": "grok:bigctx",
        "before": "200K / 256K · 78%",
        "after": "~14K / 256K · 5%",          # Grok's size after a compaction is an estimate (M17)
        "change": r"200K → ~14K · freed ~93%",
        "compacts_at": "around 205K (80%)",
        "rows": ["Free", "Compacts by itself", "Until auto-compact", "Since last answer"],
    },
}

LABEL_RE = re.compile(r"^~?\d+(\.\d)?[KM]? / \d+(\.\d)?[KM] · ~?\d+%$")
ACTIONS = ["Compact now", "Compact early", "Recap", "New session…"]
CHOICES = ["Compact this session", "New session + handoff", "New session (blank)"]

# One project per (test, engine): a chat's context is state.
CASES = ("a1", "a2", "a7", "a11", "a11bg", "a12", "a13", "a17", "stop", "fail", "two", "a21", "sub", "a20", "steer")
PROJECTS = [f"ctx-{case}-{engine}" for case in CASES for engine in ENGINES]

_CODEX_FAKE = r'''

# ── e2e: a scripted Codex app-server (tests/e2e/context_support.py) ─────────────────────────────
import itertools as _it
from openai_codex.generated import v2_all as _v2
from openai_codex.models import Notification as _Notification

_E2E_DATA = Path(__file__).resolve().parent / "data"
_E2E_THREADS = {}
_E2E_IDS = _it.count(1)
_E2E_WINDOW = 258400
_E2E_AFTER = 24218
_E2E_TYPES = {
    "thread/tokenUsage/updated": "ThreadTokenUsageUpdatedNotification",
    "item/started": "ItemStartedNotification", "item/completed": "ItemCompletedNotification",
    "error": "ErrorNotification", "turn/completed": "TurnCompletedNotification",
}


def _e2e_note(method, data):
    return _Notification(method=method, payload=getattr(_v2, _E2E_TYPES[method]).model_validate(data))


def _e2e_log(**row):
    with (_E2E_DATA / "fake_codex.log").open("a") as fh:
        fh.write(json.dumps(row) + "\n")


def _e2e_control():
    try:
        return json.loads((_E2E_DATA / "fake_codex.json").read_text())
    except (OSError, ValueError):
        return {}


def _e2e_usage(thread_id, turn_id, total):
    one = {"inputTokens": total - 10, "outputTokens": 10, "cachedInputTokens": (total - 10) // 2,
           "reasoningOutputTokens": 0, "totalTokens": total}
    return _e2e_note("thread/tokenUsage/updated", {"threadId": thread_id, "turnId": turn_id, "tokenUsage": {
        "total": one, "last": one, "modelContextWindow": _E2E_WINDOW}})


class _E2eDump:
    def __init__(self, data):
        self.data = data

    def model_dump(self, **_kw):
        return self.data


class _E2eRouter:
    def route_notification(self, notification):
        return None


class _E2eTurn:
    def __init__(self, codex, thread_id, prompt, *, compact_only=False):
        self.codex, self.thread_id, self.prompt = codex, thread_id, prompt
        self.id = f"turn-{next(_E2E_IDS)}-{os.urandom(3).hex()}"
        self.compact_only = compact_only
        self._stop = asyncio.Event()
        self.items = []
        self._finish = asyncio.Event()

    async def steer(self, text):
        if self.prompt != "codex:steer":
            raise RuntimeError("No steering expected")
        self.items.append({"type": "userMessage", "id": f"u{next(_E2E_IDS)}",
                           "content": [{"type": "text", "text": text}]})
        _e2e_log(kind="steer", turn=self.id, text=text)
        if text == "finish now":
            self._finish.set()
        return _v2.TurnSteerResponse(turnId=self.id)

    async def interrupt(self):
        self._stop.set()

    async def _wait(self, seconds):
        try:
            await asyncio.wait_for(self._stop.wait(), seconds)
            return True
        except asyncio.TimeoutError:
            return False

    def _item(self, item, *, done=False):
        ts = "completedAtMs" if done else "startedAtMs"
        return _e2e_note("item/completed" if done else "item/started",
                         {"item": item, "threadId": self.thread_id, "turnId": self.id, ts: int(time.time() * 1000)})

    def _end(self, status, started, error=None):
        turn = {"id": self.id, "items": [], "status": status, "durationMs": int((time.time() - started) * 1000)}
        if error:
            turn["error"] = {"message": error}
        return _e2e_note("turn/completed", {"threadId": self.thread_id, "turn": turn})

    async def _compaction(self, started):
        """Yields the notifications of one compaction; sets self.failed when it did not finish."""
        state = _E2E_THREADS[self.thread_id]
        item = {"type": "contextCompaction", "id": f"compaction-{next(_E2E_IDS)}-{os.urandom(3).hex()}"}
        began = int(time.time() * 1000)
        self.failed = True
        yield self._item(item)
        control = _e2e_control()
        if await self._wait(control.get("pause", 6)):
            yield self._end("interrupted", started)
            return
        if control.get("compact") == "fail":
            yield _e2e_note("error", {"error": {"message": "scripted compaction failure"}, "willRetry": False,
                                      "threadId": self.thread_id, "turnId": self.id})
            yield self._end("failed", started, "scripted compaction failure")
            return
        # The summarizer's own request comes first; only the last reading is the new size (M10).
        yield _e2e_usage(self.thread_id, self.id, 199_999)
        yield _e2e_usage(self.thread_id, self.id, _E2E_AFTER)
        state["size"] = _E2E_AFTER
        self.items.append({**item, "startedAtMs": began, "completedAtMs": int(time.time() * 1000)})
        self.failed = False
        yield self._item(item, done=True)

    def stream(self):
        return self._run()

    async def _run(self):
        state, started = _E2E_THREADS[self.thread_id], time.time()
        state["history"].append({"items": self.items})
        if self.compact_only:
            async for note in self._compaction(started):
                yield note
            if not self.failed:
                yield self._end("completed", started)
            return
        self.items.append({"type": "userMessage", "id": f"u{next(_E2E_IDS)}",
                           "content": [{"type": "text", "text": self.prompt}]})
        state["turns"] += 1
        size = state["size"] + 3000 if state["size"] else 42_000
        if "codex:bigctx" in self.prompt:
            size = 221_473
        if "codex:climb" in self.prompt:
            for step in (150_000, 200_000):
                yield _e2e_usage(self.thread_id, self.id, step)
                if await self._wait(5):
                    break
            size = 200_000
        if self.prompt == "codex:steer" or "codex:subagent" in self.prompt:
            note = {"type": "agentMessage", "id": f"a{next(_E2E_IDS)}", "text": "Checking the diff.", "phase": "commentary"}
            self.items.append(note)
            yield self._item(note, done=True)
        if self.prompt == "codex:steer":
            await asyncio.wait_for(self._finish.wait(), 40)
        if "codex:subagent" in self.prompt:
            activity = {"type": "subAgentActivity", "id": "activity-1", "kind": "started",
                        "agentThreadId": "child-thread-1", "agentPath": "review_diff"}
            yield self._item(activity)
            yield self._item(activity, done=True)
            if await self._wait(2):
                return
            for step in (45_000, 90_000):
                self.codex._client._sync._router.route_notification(
                    _e2e_usage("child-thread-1", "child-turn", step))
                if await self._wait(6):
                    break
            for kind in ("completed", "interacted", "interrupted"):
                yield self._item({**activity, "id": f"activity-{kind}", "kind": kind}, done=True)
                if await self._wait(2):
                    break
        answer = f"Fake Codex answer {state['turns']}."
        reply = {"type": "agentMessage", "id": f"a{next(_E2E_IDS)}", "text": answer, "phase": "final_answer"}
        state["size"] = size
        yield _e2e_usage(self.thread_id, self.id, size)
        self.items.append(reply)
        yield self._item(reply, done=True)
        percent = (self.codex.config or {}).get("model_post_turn_compact_threshold_percent")
        if percent and size >= _E2E_WINDOW * percent // 100:
            _e2e_log(kind="early_compaction", size=size, percent=percent)
            async for note in self._compaction(started):
                yield note
            if self.failed:
                return
        yield self._end("completed", started)


class _E2eThread:
    def __init__(self, codex, thread_id):
        self.codex, self.id = codex, thread_id

    async def turn(self, prompt, **_kw):
        _e2e_log(kind="turn", thread=self.id, prompt=prompt)
        return _E2eTurn(self.codex, self.id, prompt)


class _E2eClient:
    """`codex._client`: the two private pieces run_codex_engine reaches for."""

    def __init__(self):
        router = _E2eRouter()
        self._sync = type("Sync", (), {"_router": router})()

    async def thread_read(self, thread_id, include_turns=False):
        return _E2eDump({"thread": {"id": thread_id}})


class _E2eCodex:
    def __init__(self):
        self._client = _E2eClient()
        self.config = None

    async def __aenter__(self):
        return self

    async def close(self):
        return None

    async def account(self):
        return _E2eDump({"account": {"type": "chatgpt", "planType": "team"}})

    async def models(self):
        return _E2eDump({"data": []})

    async def thread_start(self, **kw):
        self.config = kw.get("config")
        thread_id = "thread-" + os.urandom(6).hex()
        _E2E_THREADS[thread_id] = {"history": [], "size": 0, "turns": 0}
        _e2e_log(kind="start", thread=thread_id, config=self.config)
        return _E2eThread(self, thread_id)

    async def thread_resume(self, thread_id, **kw):
        self.config = kw.get("config")
        state = _E2E_THREADS.setdefault(thread_id, {"history": [], "size": 0, "turns": 0})
        _e2e_log(kind="resume", thread=thread_id, config=self.config)
        if state["size"]:       # the server re-sends the old size on a resume
            self._client._sync._router.route_notification(_e2e_usage(thread_id, "old-turn", state["size"]))
        return _E2eThread(self, thread_id)


def client(env=None, account=None):
    return _E2eCodex()


async def _start_compaction(codex, thread_id):
    _e2e_log(kind="compact_start", thread=thread_id)
    return _E2eTurn(codex, thread_id, "", compact_only=True)


async def provider_info(**_kw):
    return {"provider": "codex", "enabled": True, "available": True, "authenticated": True,
            "models": [{"value": "gpt-test", "label": "GPT Test"}], "capabilities": _capabilities()}


def refresh_rate_limits(*_a, **_kw):
    return None


async def list_threads(**_kw):
    return [{"id": tid, "preview": "Test thread"} for tid in _E2E_THREADS]


async def read_thread(thread_id):
    state = _E2E_THREADS.get(thread_id) or {"history": []}
    return {"thread": {"id": thread_id, "turns": state["history"]}}
'''

_CLAUDE_EXTRA = r'''

# ── e2e: extra context scripts (tests/e2e/context_support.py) ───────────────────────────────────
_e2e_base_script = _script
_E2E_DEFAULTS = (_WINDOW, _FIXED_TOKENS, _COMPACTED_TOKENS)
_E2E_TASKS = set()


def _e2e_background(coro):
    task = asyncio.get_running_loop().create_task(coro)
    _E2E_TASKS.add(task)
    task.add_done_callback(_E2E_TASKS.discard)


async def _script(project_name, cwd, prompt, session_key, model, system_prompt, env, sid, *rest, ctx=None, **kw):
    global _WINDOW, _FIXED_TOKENS, _COMPACTED_TOKENS
    # A small window mostly taken by the fixed part (A20).
    _WINDOW, _FIXED_TOKENS, _COMPACTED_TOKENS = ((200_000, 120_000, 162_000)
                                                 if project_name.startswith("ctx-a20") else _E2E_DEFAULTS)
    backend = kw.get("backend") or ""
    result = {"type": "result", "session_id": sid, "cost_usd": 0.0}
    if "ctx:climb" in prompt:
        for step in (300_000, 450_000):
            _SIZE[sid] = step
            yield {"type": "context", **_reading(step, model, backend)}
            await asyncio.sleep(5)
        yield {"type": "text", "text": "climb done."}
        _append_transcript(cwd, sid, prompt, "climb done.")
        yield result
        return
    if "ctx:huge" in prompt:
        _SIZE[sid] = 800_000
        yield {"type": "text", "text": "huge context reply."}
        _append_transcript(cwd, sid, prompt, "huge context reply.")
        yield result
        return
    if "ctx:tightfill" in prompt:
        _SIZE[sid] = 165_000
        yield {"type": "text", "text": "tight context reply."}
        _append_transcript(cwd, sid, prompt, "tight context reply.")
        yield result
        return
    if "ctx:subagent" in prompt:
        lane = {"type": "subagent", "task_id": "lane-1", "description": "Review the diff", "status": "running",
                "summary": None, "last_tool_name": None}
        yield {**lane, "subtype": "started"}
        yield {**lane, "subtype": "progress", "context_tokens": 45_000}
        await asyncio.sleep(5)
        yield {**lane, "subtype": "progress", "context_tokens": 90_000}
        await asyncio.sleep(5)
        yield {**lane, "subtype": "notification", "status": "completed"}
        yield {"type": "text", "text": "sub-agent done."}
        _append_transcript(cwd, sid, prompt, "sub-agent done.")
        yield result
        return
    if "ctx:bgclimb" in prompt or "ctx:bgcompact" in prompt:
        compacting = "ctx:bgcompact" in prompt
        if compacting:
            _SIZE[sid] = _BIG_TOKENS
        text = "background work started."
        yield {"type": "text", "text": text}
        _append_transcript(cwd, sid, prompt, text)
        yield result

        async def autonomous():
            import engine
            run = engine._bg_run_cb
            await asyncio.sleep(2)
            run(session_key, "start")
            if compacting:
                run(session_key, "event", event={"type": "compact_start", "trigger": "auto",
                                                  "pre_tokens": _BIG_TOKENS, "started_at": time.time()})
                await asyncio.sleep(8)
                done, boundary, at = _compacted(ctx, session_key, sid, model, backend, "auto", _BIG_TOKENS)
                run(session_key, "event", event=done)
                run(session_key, "event", event={"type": "context", **_reading(_SIZE[sid], model, backend)})
                _write_lines(cwd, sid, _compact_lines(done, boundary, at))
            else:
                for step in (300_000, 450_000):
                    _SIZE[sid] = step
                    run(session_key, "event", event={"type": "context", **_reading(step, model, backend)})
                    await asyncio.sleep(5)
                _append_transcript(cwd, sid, "background notification", "background done.")
                run(session_key, "text", "background done.")
            run(session_key, "end")

        _e2e_background(autonomous())
        return
    async for event in _e2e_base_script(project_name, cwd, prompt, session_key, model, system_prompt, env,
                                        sid, *rest, ctx=ctx, **kw):
        yield event
'''


def build_context_server(tmp_path_factory):
    """Generator for a session fixture: one cockpit, three scripted engines."""
    app = tmp_path_factory.mktemp("ctx-app")
    _build_app_copy(app)
    for name, extra in (("codex_engine.py", _CODEX_FAKE), ("e2e_fake_engine.py", _CLAUDE_EXTRA)):
        with (app / name).open("a") as fh:
            fh.write(extra)
    home = tmp_path_factory.mktemp("ctx-home")
    root = tmp_path_factory.mktemp("ctx-projects")
    cwds = {}
    for pid in PROJECTS:
        cwds[pid] = root / pid
        cwds[pid].mkdir()
    _seed_data(app, cwds)
    chats = {}
    for pid in PROJECTS:
        engine = pid.rsplit("-", 1)[1]
        if engine == "claude":
            continue
        chat = {"id": "aaaaaa", "provider": engine, "name": "Main"}
        chat["model"] = "gpt-test" if engine == "codex" else "grok-4.7"
        chats[pid] = {"active": "aaaaaa", "chats": [chat]}
    (app / "data" / "chats.json").write_text(json.dumps(chats))

    bindir = tmp_path_factory.mktemp("ctx-bin")
    table = dict(gs.FIXTURE_BY_PROJECT)
    for pid in PROJECTS:
        if pid.endswith("-grok"):
            gs.FIXTURE_BY_PROJECT[pid] = ("synthetic_text", {
                "SCENARIO": "1", "CONTEXT_TOKENS": "42000", "BIG_TOKENS": "200000",
                "COMPACTED_TOKENS": "14000", "COMPACT_PAUSE": "6", "GROWTH": "3000"})
    try:
        wrapper = gs.write_fake_cli(bindir)
    finally:
        gs.FIXTURE_BY_PROJECT.clear()
        gs.FIXTURE_BY_PROJECT.update(table)
    gs.write_login(app / "data-grok-home")

    port, password = _free_port(), "e2e-" + os.urandom(8).hex()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GROK_", "CONTEXT_", "OLLAMA_", "CODEX_"))}
    env.update({
        "COPS_NO_DOTENV": "1", "WEB_PORT": str(port), "WEB_PASSWORD": password, "E2E_FAKE_ENGINE": "1",
        "CLAUDE_AUTH_MODE": "subscription", "HOME": str(home), "PYTHONUNBUFFERED": "1", "SDK_UPDATE_CHECK": "0",
        "CODEX_ENABLED": "true", "CODEX_MODEL": "gpt-test", "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "1M",
        "E2E_COMPACT_SEC": "6", "E2E_SLOW_GAP_SEC": "2",
    })
    env.update(gs.grok_env(app, bindir, wrapper, tmp_path_factory.mktemp("ctx-denied")))
    env.pop("ANTHROPIC_API_KEY", None)
    _claude_cli_env(env, home, tmp_path_factory.mktemp("ctx-claude-bin"))
    (home / ".claude").mkdir(exist_ok=True)
    gs.seed_availability(app, env)

    def info():
        gs.wait_until_available(app / "server.log")
        return {"base_url": f"http://127.0.0.1:{port}", "password": password, "app_dir": app,
                "home": home, "cwds": cwds}

    yield from _cockpit_process(app, env, port, info)


# ── page helpers ────────────────────────────────────────────────────────────────────────────────

def codex_control(server, **values) -> None:
    (server["app_dir"] / "data" / "fake_codex.json").write_text(json.dumps(values))


def codex_log(server) -> list[dict]:
    path = server["app_dir"] / "data" / "fake_codex.log"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def login(page, server):
    page.set_default_timeout(15_000)
    return _login(page, server)


def chip(page):
    return page.locator("[data-testid=context-meter]:visible")


def chip_label(page):
    return chip(page).locator(".ctx-label")


def panel(page):
    return page.locator("[data-testid=context-panel]")


def open_panel(page):
    if not panel(page).count():
        chip(page).click()
    expect(panel(page)).to_be_visible()
    return panel(page)


def close_panel(page) -> None:
    page.keyboard.press("Escape")
    expect(panel(page)).to_have_count(0)


def rows(page) -> dict:
    """The panel's label -> value rows, in order."""
    return dict(panel(page).locator(".ctx-row").evaluate_all(
        "els => els.map(e => [e.querySelector('dt').textContent, e.querySelector('dd').textContent])"))


def compact_rows(page):
    return page.locator("[data-testid=compact-row]:visible")


def runbar(page):
    return page.locator(".chat-status-bar:visible .chat-status-text")


def wait_idle(page, timeout: int = 30_000) -> None:
    """No run bar, and the composer no longer offers to queue (its own stream has closed)."""
    expect(page.locator(".chat-status-bar:visible")).to_have_count(0, timeout=timeout)
    expect(page.locator(".chat-textarea:visible")).to_have_attribute("placeholder", re.compile("^Message"),
                                                                    timeout=timeout)


def turn(page, text: str, *, timeout: int = 30_000) -> None:
    """Send and wait for the turn to be over."""
    before = page.locator(".chat-msg-assistant").count()
    send_chat(page, text)
    page.wait_for_function("n => document.querySelectorAll('.chat-msg-assistant').length > n",
                           arg=before, timeout=timeout)
    wait_idle(page, timeout)


def start(page, server, project_id: str) -> None:
    login(page, server)
    open_project(page, project_id)


def reload(page, project_id: str) -> None:
    page.reload()
    page.wait_for_selector(".project-item")
    open_project(page, project_id)


def watch_compact_bubbles(page) -> None:
    """Records whether a user bubble with `/compact` was EVER in the DOM from now on."""
    page.evaluate("""() => {
        window.__compactBubble = 0
        const check = () => document.querySelectorAll('.chat-msg-user').forEach(e => {
            if (e.textContent.includes('/compact')) window.__compactBubble += 1
        })
        new MutationObserver(check).observe(document.body, {subtree: true, childList: true, characterData: true})
        check()
    }""")


def assert_no_compact_bubble(page) -> None:
    assert page.evaluate("() => window.__compactBubble || 0") == 0, "/compact was drawn as a user message"
    expect(page.locator(".chat-msg-user", has_text="/compact")).to_have_count(0)


def shot(page, name: str, locator=None) -> None:
    out = os.environ.get("E2E_SHOTS")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        (locator or page).screenshot(path=os.path.join(out, name + ".png"))
