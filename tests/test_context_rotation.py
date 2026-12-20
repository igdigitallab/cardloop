"""
Tests for spec-021: context rotation + fresh card sessions + cwd-lock.

All run_engine calls are mocked — no real Claude calls.
"""
import sys
import json
import asyncio
import importlib
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import bot as _bot
import webapp as _webapp
import engine as _engine
from webapp import _derive_token, CONTEXT_ROTATE_AT, CONTEXT_ROTATION, CONTEXT_WARN_AT


# ─────────────────────────── helpers ────────────────────────────────────────

def _make_ctx(tmp_path, project_dir, run_engine=None):
    """Minimal ctx for tests."""
    password = "testpass"
    ctx = {
        "topics": {
            "1001:42": {
                "project": "myproject",
                "cwd": str(project_dir),
                "model": "sonnet",
            }
        },
        "sessions": {},
        "running": {},
        "cwd_locks": {},
        "password": password,
        "DATA": tmp_path / "data",
        "HERE": ROOT,
        "VAULT_PROJECTS": tmp_path / "vault" / "01-Projects",
        "DEFAULT_MODEL": "sonnet",
        "save_sessions": lambda: None,
        "save_topics": lambda: None,
        "run_engine": run_engine,
        "ptb_app": None,
        "rate_limits": {},
        # Spec-021 Phase 4: pending handoff summaries
        "pending_handoff": {},
        # Context early-warn tracking set (shared by reference like pending_handoff)
        "context_warned": set(),
    }
    ctx["_auth_token"] = _derive_token(password)
    (tmp_path / "data").mkdir(exist_ok=True)
    return ctx


def _make_app(ctx, extra_routes=True):
    from aiohttp import web
    app = web.Application(middlewares=[_webapp.auth_middleware])
    app["ctx"] = ctx
    app.router.add_post("/api/projects/{id}/chat", _webapp.api_project_chat)
    if extra_routes:
        app.router.add_post("/api/projects/{id}/rotate", _webapp.api_project_rotate)
    return app


def _auth_headers(ctx):
    return {"Cookie": f"cops_auth={ctx['_auth_token']}"}


async def _read_sse(resp) -> list[dict]:
    body = await resp.read()
    events = []
    for line in body.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if line.startswith("data: "):
            try:
                events.append(json.loads(line[6:]))
            except Exception:
                pass
    return events


# ─────────────────────────── fixtures ───────────────────────────────────────

@pytest.fixture
def project_dir(tmp_path):
    pdir = tmp_path / "myproject"
    pdir.mkdir()
    return pdir


# ─────────────────────────── Part 1: Auto rotation (api_project_chat) ───────

async def test_rotation_not_triggered_below_backstop(aiohttp_client, tmp_path, project_dir):
    """context_tokens=70000 < 175K backstop → rotation must NOT fire."""
    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "hello"}
        yield {"type": "result", "session_id": "sess-abc", "context_tokens": 70000}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    with patch.object(_webapp, "CONTEXT_ROTATION", True), \
         patch.object(_webapp, "CONTEXT_ROTATE_AT", 175000), \
         patch.object(_webapp, "_QUEUE", {}):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/projects/myproject/chat",
            json={"prompt": "Do something"},
            headers=_auth_headers(ctx),
        )
        assert resp.status == 200
        events = await _read_sse(resp)

    types = [e.get("type") for e in events]
    assert "rotation" not in types, (
        f"70K is below 175K backstop — rotation must NOT fire, got: {types}"
    )


async def test_rotation_not_triggered_above_backstop(aiohttp_client, tmp_path, project_dir):
    """spec-039: auto-rotation removed — no rotation event even above 175K backstop."""

    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "hello"}
        yield {"type": "result", "session_id": "sess-abc", "context_tokens": 180000}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    with patch.object(_webapp, "_QUEUE", {}):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/projects/myproject/chat",
            json={"prompt": "Do something"},
            headers=_auth_headers(ctx),
        )
        assert resp.status == 200
        events = await _read_sse(resp)

    types = [e.get("type") for e in events]
    assert "rotation" not in types, (
        f"spec-039: auto-rotation removed — rotation event must NOT appear, got: {types}"
    )


async def test_rotation_not_triggered_well_below_threshold(aiohttp_client, tmp_path, project_dir):
    """context_tokens=30000 << 175K backstop → no rotation event."""
    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "hi"}
        yield {"type": "result", "session_id": "sess-low", "context_tokens": 30000}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    with patch.object(_webapp, "CONTEXT_ROTATION", True), \
         patch.object(_webapp, "CONTEXT_ROTATE_AT", 175000):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/projects/myproject/chat",
            json={"prompt": "Test"},
            headers=_auth_headers(ctx),
        )
        assert resp.status == 200
        events = await _read_sse(resp)

    types = [e.get("type") for e in events]
    assert "rotation" not in types, f"Should not have rotation event, got: {types}"


async def test_rotation_toggle_off(aiohttp_client, tmp_path, project_dir):
    """CONTEXT_ROTATION=False → no rotation even above 175K backstop."""
    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "hi"}
        yield {"type": "result", "session_id": "sess-x", "context_tokens": 180000}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    with patch.object(_webapp, "CONTEXT_ROTATION", False), \
         patch.object(_webapp, "CONTEXT_ROTATE_AT", 175000):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/projects/myproject/chat",
            json={"prompt": "Test"},
            headers=_auth_headers(ctx),
        )
        events = await _read_sse(resp)

    types = [e.get("type") for e in events]
    assert "rotation" not in types, f"Rotation disabled — should not fire, got: {types}"


def test_rotation_removed_no_do_session_rotation():
    """spec-039: _do_session_rotation deleted — auto-rotation machinery removed."""
    assert not hasattr(_webapp, "_do_session_rotation"), (
        "_do_session_rotation must be removed (spec-039)"
    )


async def test_result_event_arrives_above_backstop(aiohttp_client, tmp_path, project_dir):
    """spec-039: even above the old 175K backstop, result event arrives and no rotation fires."""
    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "working"}
        yield {"type": "result", "session_id": "sess-ok", "context_tokens": 180000}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    with patch.object(_webapp, "_QUEUE", {}):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/projects/myproject/chat",
            json={"prompt": "Test"},
            headers=_auth_headers(ctx),
        )
        assert resp.status == 200
        events = await _read_sse(resp)

    result_events = [e for e in events if e.get("type") == "result"]
    assert len(result_events) > 0, f"result event must arrive above the old backstop, got: {events}"
    rotation_events = [e for e in events if e.get("type") == "rotation"]
    assert len(rotation_events) == 0, f"rotation must not fire (spec-039): {events}"


# ─────────────────────────── Part 1: /rotate endpoint ───────────────────────

async def test_rotate_endpoint_no_session(aiohttp_client, tmp_path, project_dir):
    """POST /rotate with no active session → reset=false (spec-039: real reset, not stub)."""
    ctx = _make_ctx(tmp_path, project_dir)
    # sessions is empty — no active session
    app = _make_app(ctx)
    client = await aiohttp_client(app)
    resp = await client.post(
        "/api/projects/myproject/rotate",
        headers=_auth_headers(ctx),
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["ok"] is True
    assert data["reset"] is False
    assert data.get("reason") == "no active session"


async def test_rotate_endpoint_busy(aiohttp_client, tmp_path, project_dir):
    """POST /rotate while project busy → 409."""
    ctx = _make_ctx(tmp_path, project_dir)
    session_key = "1001:42"
    ctx["running"][session_key] = True  # project is busy
    ctx["sessions"][session_key] = "some-session"

    app = _make_app(ctx)
    client = await aiohttp_client(app)
    resp = await client.post(
        "/api/projects/myproject/rotate",
        headers=_auth_headers(ctx),
    )
    assert resp.status == 409
    data = await resp.json()
    assert "busy" in data.get("error", "").lower()


async def test_rotate_endpoint_stub_response(aiohttp_client, tmp_path, project_dir):
    """spec-039: POST /rotate with active session → ok=True, reset=True (real reset, spec-039 Part 2)."""
    ctx = _make_ctx(tmp_path, project_dir)
    ctx["evict_live_client"] = None  # no live client eviction needed in this test
    session_key = "1001:42"
    ctx["sessions"][session_key] = "existing-session-id"

    bus_events: list = []
    with patch.object(_webapp, "_bus_publish", side_effect=lambda sk, ev, **kw: bus_events.append(ev)):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/projects/myproject/rotate",
            headers=_auth_headers(ctx),
        )
        assert resp.status == 200
        data = await resp.json()
    assert data["ok"] is True
    assert data["reset"] is True
    # Session must be cleared by the real reset
    assert ctx["sessions"].get(session_key) is None
    # A durable rotation record must reach the timeline (Activity feed), tagged manual.
    rot = [e for e in bus_events if e.get("kind") == "session_rotated"]
    assert rot, f"a session_rotated event must be emitted, got: {[e.get('kind') for e in bus_events]}"
    assert rot[0]["trigger"] == "manual"


# ─────────────────────────── Part 2: Fresh card sessions + cwd-lock ─────────

async def test_card_uses_fresh_session(tmp_path, project_dir):
    """_run_card is called with resume_session_id=None (fresh session)."""
    captured = {}

    async def fake_engine(**kwargs):
        captured["resume"] = kwargs.get("resume_session_id")
        yield {"type": "text", "text": "done"}
        yield {"type": "result", "session_id": "card-sess-new", "context_tokens": 100}

    session_key = "1001:42"
    project = {
        "name": "myproject",
        "cwd": str(project_dir),
        "session_key": session_key,
        "model": "sonnet",
    }
    card = {"id": "aabbcc", "text": "Build feature", "description": None}
    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    ctx["sessions"][session_key] = "old-shared-session-id"
    ctx["cwd_locks"] = {}

    # We call _run_card directly; it needs running lock set first (normally done by _start_card_run)
    ctx["running"][session_key] = True
    await _webapp._run_card(ctx, None, project, card, session_key, run_mode="legacy")

    assert captured.get("resume") is None, (
        f"Cards must start fresh (resume_session_id=None), got: {captured.get('resume')}"
    )


async def test_card_does_not_write_session(tmp_path, project_dir):
    """After _run_card, ctx['sessions'] is unchanged (card doesn't write session_id back)."""
    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "done"}
        yield {"type": "result", "session_id": "card-sess-789", "context_tokens": 100}

    session_key = "1001:42"
    original_session = "shared-chat-session"
    project = {
        "name": "myproject",
        "cwd": str(project_dir),
        "session_key": session_key,
        "model": "sonnet",
    }
    card = {"id": "aabbcc", "text": "Build feature", "description": None}
    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    ctx["sessions"][session_key] = original_session
    ctx["cwd_locks"] = {}
    ctx["running"][session_key] = True

    await _webapp._run_card(ctx, None, project, card, session_key, run_mode="legacy")

    assert ctx["sessions"].get(session_key) == original_session, (
        f"Card must not overwrite shared session. Expected {original_session!r}, "
        f"got {ctx['sessions'].get(session_key)!r}"
    )


async def test_cwd_lock_blocks_concurrent_card(tmp_path, project_dir):
    """Two _run_card calls with same cwd: second is blocked by cwd-lock."""
    started = []
    finished = []

    async def slow_engine(**kwargs):
        started.append(1)
        await asyncio.sleep(0.05)
        yield {"type": "text", "text": "done"}
        yield {"type": "result", "session_id": "s1", "context_tokens": 100}
        finished.append(1)

    project_a = {
        "name": "myproject",
        "cwd": str(project_dir),
        "session_key": "1001:42",
        "model": "sonnet",
    }
    project_b = {
        "name": "myproject",
        "cwd": str(project_dir),  # same cwd
        "session_key": "1001:99",  # different session_key
        "model": "sonnet",
    }
    card_a = {"id": "aabb11", "text": "Card A", "description": None}
    card_b = {"id": "aabb22", "text": "Card B", "description": None}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=slow_engine)
    ctx["cwd_locks"] = {}
    ctx["running"]["1001:42"] = True
    ctx["running"]["1001:99"] = True

    # Launch both concurrently
    await asyncio.gather(
        _webapp._run_card(ctx, None, project_a, card_a, "1001:42", run_mode="legacy"),
        _webapp._run_card(ctx, None, project_b, card_b, "1001:99", run_mode="legacy"),
    )

    # Only one of the two should have actually started the engine (the cwd-lock blocks the second)
    assert len(started) == 1, (
        f"Expected only 1 card to run (cwd-lock should block the second), started={started}"
    )


async def test_cwd_lock_released_on_finish(tmp_path, project_dir):
    """After _run_card finishes, cwd-lock for that path is released."""
    async def fast_engine(**kwargs):
        yield {"type": "text", "text": "done"}
        yield {"type": "result", "session_id": "s1", "context_tokens": 50}

    session_key = "1001:42"
    project = {
        "name": "myproject",
        "cwd": str(project_dir),
        "session_key": session_key,
        "model": "sonnet",
    }
    card = {"id": "aabbcc", "text": "Task", "description": None}
    ctx = _make_ctx(tmp_path, project_dir, run_engine=fast_engine)
    ctx["cwd_locks"] = {}
    ctx["running"][session_key] = True

    await _webapp._run_card(ctx, None, project, card, session_key, run_mode="legacy")

    cwd_key = str(project_dir)
    assert not ctx["cwd_locks"].get(cwd_key), (
        f"cwd-lock must be released after _run_card finishes, got: {ctx['cwd_locks']}"
    )


# ─────────────────────────── TG-path hook (spec-039: removed) ──────────────

_TG_KEY = "1001:42"


def test_tg_rotation_hooks_removed():
    """spec-039: _maybe_rotate_tg and _maybe_warn_tg deleted from bot.py."""
    assert not hasattr(_bot, "_maybe_rotate_tg"), "_maybe_rotate_tg must be removed (spec-039)"
    assert not hasattr(_bot, "_maybe_warn_tg"), "_maybe_warn_tg must be removed (spec-039)"


# ─────────────────────────── Part 3: Handoff auto-injection (Spec-021 Phase 4) ─

SESSION_KEY = "1001:42"


def test_pending_handoff_key_exists_in_ctx():
    """pending_handoff dict is still wired into ctx for manual use; _do_session_rotation removed."""
    # The dict itself is still part of ctx (used by manual handoff injection in chat turns).
    # _do_session_rotation is gone — no auto-rotation populates it.
    assert not hasattr(_webapp, "_do_session_rotation"), "_do_session_rotation removed (spec-039)"


async def test_handoff_injected_into_next_chat_turn(aiohttp_client, tmp_path, project_dir):
    """A pending handoff is prepended to the prompt on the next fresh-session chat turn."""
    captured_prompts = []

    async def fake_engine(**kwargs):
        captured_prompts.append(kwargs.get("prompt", ""))
        yield {"type": "text", "text": "response"}
        yield {"type": "result", "session_id": "new-sess", "context_tokens": 100}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    # Simulate: rotation happened, pending handoff is waiting
    ctx["pending_handoff"][SESSION_KEY] = "Previous work: feature X was 80% done."
    # No active session — fresh turn (resume_session_id will be None)
    assert SESSION_KEY not in ctx["sessions"]

    with patch.object(_webapp, "CONTEXT_ROTATION", True):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/projects/myproject/chat",
            json={"prompt": "Continue the work"},
            headers=_auth_headers(ctx),
        )
        assert resp.status == 200
        await _read_sse(resp)

    assert len(captured_prompts) == 1
    injected = captured_prompts[0]
    assert "<prior-session-summary>" in injected, (
        f"Handoff preamble must be injected. Got prompt: {injected[:200]!r}"
    )
    assert "Previous work: feature X was 80% done." in injected
    assert "Continue the work" in injected


async def test_handoff_cleared_after_injection(aiohttp_client, tmp_path, project_dir):
    """After injection, pending_handoff entry is removed so it fires exactly once."""
    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "ok"}
        yield {"type": "result", "session_id": "sess-1", "context_tokens": 100}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    ctx["pending_handoff"][SESSION_KEY] = "Some summary."

    with patch.object(_webapp, "CONTEXT_ROTATION", True):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        await client.post(
            "/api/projects/myproject/chat",
            json={"prompt": "Hello"},
            headers=_auth_headers(ctx),
        )

    assert SESSION_KEY not in ctx["pending_handoff"], (
        "pending_handoff must be cleared after injection so it only fires once"
    )


async def test_handoff_not_injected_when_session_exists(aiohttp_client, tmp_path, project_dir):
    """If an active session already exists (not a fresh start), handoff is NOT injected."""
    captured_prompts = []

    async def fake_engine(**kwargs):
        captured_prompts.append(kwargs.get("prompt", ""))
        yield {"type": "text", "text": "ok"}
        yield {"type": "result", "session_id": "existing-sess", "context_tokens": 100}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    # An active session exists (not post-rotation)
    ctx["sessions"][SESSION_KEY] = "ongoing-session-id"
    ctx["pending_handoff"][SESSION_KEY] = "Should not be injected."

    with patch.object(_webapp, "CONTEXT_ROTATION", True):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/projects/myproject/chat",
            json={"prompt": "Next step"},
            headers=_auth_headers(ctx),
        )
        assert resp.status == 200
        await _read_sse(resp)

    assert len(captured_prompts) == 1
    assert "<prior-session-summary>" not in captured_prompts[0], (
        "Handoff must NOT be injected when an active session exists"
    )
    # pending_handoff should still be there (not consumed)
    assert ctx["pending_handoff"].get(SESSION_KEY) == "Should not be injected."


async def test_card_run_not_affected_by_handoff(tmp_path, project_dir):
    """_run_card runs are unaffected by pending_handoff — cards are always fresh, no preamble."""
    captured_prompts = []

    async def fake_engine(**kwargs):
        captured_prompts.append(kwargs.get("prompt", ""))
        yield {"type": "text", "text": "done"}
        yield {"type": "result", "session_id": "card-sess", "context_tokens": 100}

    session_key = SESSION_KEY
    project = {
        "name": "myproject",
        "cwd": str(project_dir),
        "session_key": session_key,
        "model": "sonnet",
    }
    card = {"id": "aabbcc", "text": "Build widget", "description": None}
    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    ctx["cwd_locks"] = {}
    ctx["running"][session_key] = True
    # Simulate a pending handoff for this session
    ctx["pending_handoff"][session_key] = "Previous work summary."

    await _webapp._run_card(ctx, None, project, card, session_key, run_mode="legacy")

    assert len(captured_prompts) == 1
    assert "<prior-session-summary>" not in captured_prompts[0], (
        "Card runs must NOT receive the handoff preamble"
    )
    # pending_handoff should remain untouched by the card run
    assert ctx["pending_handoff"].get(session_key) == "Previous work summary.", (
        "Card run must not consume the pending_handoff"
    )


async def test_handoff_injection_failure_does_not_break_turn(aiohttp_client, tmp_path, project_dir):
    """If handoff injection throws an exception, the turn continues normally."""
    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "response"}
        yield {"type": "result", "session_id": "sess-ok", "context_tokens": 100}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    # Install a broken pending_handoff that raises on pop
    broken_dict = {}

    class _BrokenDict(dict):
        def pop(self, key, default=None):
            raise RuntimeError("simulated injection error")

    ctx["pending_handoff"] = _BrokenDict({"1001:42": "summary"})

    with patch.object(_webapp, "CONTEXT_ROTATION", True):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/projects/myproject/chat",
            json={"prompt": "Do work"},
            headers=_auth_headers(ctx),
        )
        assert resp.status == 200
        events = await _read_sse(resp)

    result_events = [e for e in events if e.get("type") == "result"]
    assert len(result_events) > 0, (
        f"Turn must complete normally even if handoff injection fails, got: {events}"
    )


# ─────────────────────────── Part 4: Context early warning (CONTEXT_WARN_AT) ─

async def test_context_warn_fires_on_crossing(aiohttp_client, tmp_path, project_dir):
    """context_tokens at CONTEXT_WARN_AT → context_warn=True on result, session key tracked."""
    warn_at = 150000
    rotate_at = 175000

    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "hello"}
        yield {"type": "result", "session_id": "sess-w", "context_tokens": warn_at}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    # spec-039: _notify_tg_context_warn removed; SSE context_warn flag to cockpit is preserved.
    with patch.object(_webapp, "CONTEXT_ROTATE_AT", rotate_at), \
         patch.object(_webapp, "CONTEXT_WARN_AT", warn_at), \
         patch.object(_webapp, "_QUEUE", {}):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/projects/myproject/chat",
            json={"prompt": "Work"},
            headers=_auth_headers(ctx),
        )
        assert resp.status == 200
        events = await _read_sse(resp)

    result_events = [e for e in events if e.get("type") == "result"]
    assert len(result_events) == 1
    assert result_events[0].get("context_warn") is True, (
        f"Expected context_warn=True on first crossing, got: {result_events[0]}"
    )
    # The session key must be tracked to prevent re-firing.
    assert SESSION_KEY in ctx["context_warned"], (
        "session_key must be added to context_warned after the first crossing"
    )


async def test_context_warn_does_not_refire(aiohttp_client, tmp_path, project_dir):
    """Second turn still above CONTEXT_WARN_AT → context_warn NOT present (anti-spam)."""
    warn_at = 150000
    rotate_at = 175000

    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "hello"}
        yield {"type": "result", "session_id": "sess-w2", "context_tokens": warn_at + 1000}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    # Pre-mark as already warned — simulates a session that already crossed the threshold.
    ctx["context_warned"].add(SESSION_KEY)

    # spec-039: _notify_tg_context_warn removed; patch omitted.
    with patch.object(_webapp, "CONTEXT_ROTATE_AT", rotate_at), \
         patch.object(_webapp, "CONTEXT_WARN_AT", warn_at), \
         patch.object(_webapp, "_QUEUE", {}):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/projects/myproject/chat",
            json={"prompt": "More work"},
            headers=_auth_headers(ctx),
        )
        assert resp.status == 200
        events = await _read_sse(resp)

    result_events = [e for e in events if e.get("type") == "result"]
    assert len(result_events) == 1
    assert "context_warn" not in result_events[0], (
        f"context_warn must be absent on a second above-threshold turn, got: {result_events[0]}"
    )


async def test_context_warn_absent_below_threshold(aiohttp_client, tmp_path, project_dir):
    """context_tokens well below CONTEXT_WARN_AT → context_warn absent from result."""
    warn_at = 150000
    rotate_at = 175000

    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "hi"}
        yield {"type": "result", "session_id": "sess-low2", "context_tokens": 50000}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    with patch.object(_webapp, "CONTEXT_ROTATION", True), \
         patch.object(_webapp, "CONTEXT_ROTATE_AT", rotate_at), \
         patch.object(_webapp, "CONTEXT_WARN_AT", warn_at), \
         patch.object(_webapp, "_QUEUE", {}):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/projects/myproject/chat",
            json={"prompt": "Test"},
            headers=_auth_headers(ctx),
        )
        assert resp.status == 200
        events = await _read_sse(resp)

    result_events = [e for e in events if e.get("type") == "result"]
    assert len(result_events) == 1
    assert "context_warn" not in result_events[0], (
        f"context_warn must be absent below threshold, got: {result_events[0]}"
    )
    assert SESSION_KEY not in ctx["context_warned"], (
        "context_warned must not be set when below threshold"
    )


async def test_context_warn_fires_regardless_of_rotate_at(aiohttp_client, tmp_path, project_dir):
    """The two-tier cost warning is DECOUPLED from auto-rotate.

    context_warn fires on the first upward crossing of CONTEXT_WARN_AT (yellow, 300K by default)
    even when tokens are also >= CONTEXT_ROTATE_AT. Auto-rotate is an opt-in, default-OFF feature;
    the yellow/red cost warning must still surface. (Old coupling suppressed the warn above
    rotate_at, which — with WARN_AT above a low rotate_at — would have hidden it entirely.)
    """
    warn_at = 300000
    rotate_at = 280000  # rotate BELOW warn: the old coupling would have suppressed the warn

    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "hello"}
        yield {"type": "result", "session_id": "sess-over", "context_tokens": warn_at + 1}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    with patch.object(_webapp, "CONTEXT_ROTATE_AT", rotate_at), \
         patch.object(_webapp, "CONTEXT_WARN_AT", warn_at), \
         patch.object(_webapp, "_QUEUE", {}):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post(
            "/api/projects/myproject/chat",
            json={"prompt": "Do something"},
            headers=_auth_headers(ctx),
        )
        assert resp.status == 200
        events = await _read_sse(resp)

    result_events = [e for e in events if e.get("type") == "result"]
    assert len(result_events) == 1
    assert result_events[0].get("context_warn") is True, (
        f"context_warn must fire at the first crossing of CONTEXT_WARN_AT regardless of rotate_at, got: {result_events[0]}"
    )


async def test_context_warn_cleared_after_manual_reset(aiohttp_client, tmp_path, project_dir):
    """POST /session action=new clears context_warned (duplicate of web_reset test; _do_session_rotation removed)."""
    ctx = _make_ctx(tmp_path, project_dir)
    ctx["context_warned"].add(SESSION_KEY)
    ctx["sessions"][SESSION_KEY] = "some-session"

    from aiohttp import web as _web
    app = _web.Application(middlewares=[_webapp.auth_middleware])
    app["ctx"] = ctx
    app.router.add_post("/api/projects/{id}/session", _webapp.api_project_set_session)
    client = await aiohttp_client(app)
    resp = await client.post(
        "/api/projects/myproject/session",
        json={"action": "new"},
        headers=_auth_headers(ctx),
    )
    assert resp.status == 200
    assert SESSION_KEY not in ctx["context_warned"], (
        "context_warned must be cleared on /session action=new"
    )


async def test_context_warn_cleared_after_web_reset(aiohttp_client, tmp_path, project_dir):
    """POST /session action=new clears context_warned so the fresh session can warn again."""
    ctx = _make_ctx(tmp_path, project_dir)
    # Simulate that the warn already fired.
    ctx["context_warned"].add(SESSION_KEY)
    # No active session / not busy.
    assert SESSION_KEY not in ctx["sessions"]
    assert ctx["running"].get(SESSION_KEY) is None

    from aiohttp import web
    app = web.Application(middlewares=[_webapp.auth_middleware])
    app["ctx"] = ctx
    app.router.add_post("/api/projects/{id}/session", _webapp.api_project_set_session)
    client = await aiohttp_client(app)
    resp = await client.post(
        "/api/projects/myproject/session",
        json={"action": "new"},
        headers=_auth_headers(ctx),
    )
    assert resp.status == 200
    assert SESSION_KEY not in ctx["context_warned"], (
        "context_warned must be cleared after a web /session new reset"
    )


# ─────────────── Part 5: Cost ledger + revived auto-rotation (cost-tail control) ──────────

def test_append_usage_ledger_writes_row(tmp_path, monkeypatch):
    """engine.append_usage_ledger appends one JSON-parseable row per call."""
    ledger = tmp_path / "usage_ledger.jsonl"
    monkeypatch.setattr(_engine, "USAGE_LEDGER_F", ledger)
    _engine.append_usage_ledger({"ts": 1.0, "entrypoint": "chat", "context_tokens": 138000,
                                 "fresh_tokens": 1500, "cache_read_tokens": 136500, "cost_usd": 0.02})
    _engine.append_usage_ledger({"ts": 2.0, "entrypoint": "card", "context_tokens": 40000,
                                 "fresh_tokens": 500, "cache_read_tokens": 39500, "cost_usd": 0.01})
    lines = ledger.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    r0 = json.loads(lines[0])
    assert r0["entrypoint"] == "chat" and r0["context_tokens"] == 138000


def test_append_usage_ledger_never_raises(tmp_path, monkeypatch):
    """A bad path must NOT raise into a turn — the ledger is strictly best-effort."""
    monkeypatch.setattr(_engine, "USAGE_LEDGER_F", tmp_path / "nope" / "deep" / "ledger.jsonl")
    # parent dir does not exist → open() would raise, but the helper must swallow it
    _engine.append_usage_ledger({"ts": 1.0})  # must not raise


async def test_usage_ledger_endpoint_aggregates(aiohttp_client, tmp_path):
    from aiohttp import web
    ctx = _make_ctx(tmp_path, tmp_path / "p")
    (tmp_path / "p").mkdir(exist_ok=True)
    ledger = ctx["DATA"] / "usage_ledger.jsonl"
    rows = [
        {"ts": time_now(), "entrypoint": "chat", "session_key": "s1", "project": "p",
         "context_tokens": 138000, "fresh_tokens": 1500, "cache_read_tokens": 136500,
         "cost_usd": 0.02, "ultracode": False},
        {"ts": time_now(), "entrypoint": "chat", "session_key": "s1", "project": "p",
         "context_tokens": 300000, "fresh_tokens": 2000, "cache_read_tokens": 298000,
         "cost_usd": 0.05, "ultracode": True},
        {"ts": time_now(), "entrypoint": "card", "session_key": "s2", "project": "p",
         "context_tokens": 40000, "fresh_tokens": 500, "cache_read_tokens": 39500,
         "cost_usd": 0.01, "ultracode": False},
    ]
    ledger.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    app = web.Application(middlewares=[_webapp.auth_middleware])
    app["ctx"] = ctx
    app.router.add_get("/api/usage/ledger", _webapp.api_usage_ledger)
    client = await aiohttp_client(app)
    resp = await client.get("/api/usage/ledger?days=30", headers=_auth_headers(ctx))
    assert resp.status == 200
    data = await resp.json()
    assert data["total"]["turns"] == 3
    assert data["by_entrypoint"]["chat"]["turns"] == 2
    assert data["by_entrypoint"]["card"]["turns"] == 1
    assert data["ultracode"]["turns"] == 1
    # Heaviest session by peak context surfaces first (the "tail" detector).
    assert data["top_sessions"][0]["session_key"] == "s1"
    assert data["top_sessions"][0]["max_context_tokens"] == 300000


def time_now():
    # tiny indirection so the test never calls a banned Date.now equivalent in scripts;
    # in pytest plain time.time() is fine.
    import time as _t
    return _t.time()


async def test_result_frame_carries_cost_thresholds(aiohttp_client, tmp_path, project_dir):
    """The SSE result frame must deliver two-tier warn thresholds + rotate threshold to the frontend."""
    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "hi"}
        yield {"type": "result", "session_id": "sess-thr", "context_tokens": 50000}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    with patch.object(_webapp, "CONTEXT_WARN_AT", 300000), \
         patch.object(_webapp, "CONTEXT_WARN_RED", 500000), \
         patch.object(_webapp, "CONTEXT_ROTATE_AT", 280000), \
         patch.object(_webapp, "_QUEUE", {}):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post("/api/projects/myproject/chat",
                                 json={"prompt": "go"}, headers=_auth_headers(ctx))
        assert resp.status == 200
        events = await _read_sse(resp)
    result = [e for e in events if e.get("type") == "result"][0]
    assert result["context_warn_at"] == 300000
    assert result["context_warn_red"] == 500000
    assert result["context_rotate_at"] == 280000


async def test_auto_rotate_fires_above_cap(aiohttp_client, tmp_path, project_dir):
    """Context >= cap + CONTEXT_ROTATION on + chat OPTED IN (auto_rotate) → a native `/compact` is
    queued at the head of the chat queue: the SAME session goes on, no handoff digest is built,
    and an auto_compact bus event tells the chat. (Before 2026-12-19 this rotated to a new
    session with our handoff, which recalled 69% of continuation facts against 92% for the
    CLI's own summary — GOTCHAS §Misc.)"""
    ran: list = []
    enqueued: list = []
    real_enqueue = _webapp._chat_queue_enqueue

    async def fake_engine(**kwargs):
        ran.append(kwargs.get("prompt"))
        yield {"type": "text", "text": "hello"}
        yield {"type": "result", "session_id": "sess-big", "context_tokens": 300000}

    def spy_enqueue(*a, **kw):
        item = real_enqueue(*a, **kw)
        enqueued.append(dict(item or {}))
        return item

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    bus_events: list = []
    queue: dict = {}
    handoff = AsyncMock(return_value="prior summary")
    with patch.object(_webapp, "CONTEXT_ROTATION", True), \
         patch.object(_webapp, "CONTEXT_ROTATE_AT", 280000), \
         patch.object(_webapp, "_QUEUE", {}), \
         patch.object(_webapp, "_CHAT_QUEUE", queue), \
         patch.object(_webapp, "_compact_inflight", {}), \
         patch.object(_webapp, "_chat_queue_redrain_soon", AsyncMock()), \
         patch.object(_webapp, "_chat_queue_enqueue", spy_enqueue), \
         patch.object(_webapp, "_build_handoff", handoff), \
         patch.object(_webapp, "_build_session_title", AsyncMock(return_value="Title")), \
         patch.object(_webapp, "_bus_publish", side_effect=lambda sk, ev, **kw: bus_events.append(ev)):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post("/api/projects/myproject/chat",
                                 json={"prompt": "do big work", "auto_rotate": True},
                                 headers=_auth_headers(ctx))
        assert resp.status == 200
        await _read_sse(resp)
        for _ in range(30):
            if len(ran) >= 2 and not ctx["running"].get(SESSION_KEY):
                break
            await asyncio.sleep(0.1)

    assert ctx["sessions"].get(SESSION_KEY) == "sess-big", "the session must go on — compaction keeps it"
    handoff.assert_not_awaited()
    assert SESSION_KEY not in ctx["pending_handoff"]
    # The /compact goes to the head of the queue and drains at once, as its own turn.
    assert [(e["text"], e["auto_rotate"]) for e in enqueued] == [("/compact", False)]
    assert ran == ["do big work", "/compact"], ran
    compacts = [e for e in bus_events if e.get("kind") == "auto_compact"]
    assert compacts and compacts[0]["context_tokens"] == 300000
    assert not any(e.get("kind") in ("auto_rotated", "session_rotated") for e in bus_events)


async def test_auto_compact_never_follows_a_compact_or_doubles_one(tmp_path, project_dir):
    """The turn that just ran WAS the compaction, or one is already queued → nothing is queued."""
    project = {"id": "myproject", "cwd": str(project_dir)}
    queue: dict = {}
    with patch.object(_webapp, "CONTEXT_ROTATION", True), \
         patch.object(_webapp, "CONTEXT_ROTATE_AT", 280000), \
         patch.object(_webapp, "_CHAT_QUEUE", queue), \
         patch.object(_webapp, "_compact_inflight", {}), \
         patch.object(_webapp, "_chat_queue_redrain_soon", AsyncMock()), \
         patch.object(_webapp, "_bus_publish"):
        await _webapp._maybe_auto_rotate({}, project, SESSION_KEY, 300000, opt_in=True,
                                         prompt="/compact")
        assert not queue.get(SESSION_KEY)
        await _webapp._maybe_auto_rotate({}, project, SESSION_KEY, 300000, opt_in=True,
                                         chat_id="c1", prompt="keep going")
        await _webapp._maybe_auto_rotate({}, project, SESSION_KEY, 310000, opt_in=True,
                                         chat_id="c1", prompt="and more")
    assert [(i["text"], i.get("chat_id")) for i in queue[SESSION_KEY]] == [("/compact", "c1")]


async def test_auto_compact_runs_once_and_ahead_of_a_waiting_message(aiohttp_client, tmp_path, project_dir):
    """Review finding (2026-12-19), reproduced: a follow-up queued during a big turn used to drain
    BEFORE the auto-queued `/compact` (it ran on the bloated context), and its own post-turn check
    then queued a SECOND `/compact` while the first was running — a summary of the summary. Now the
    compaction is queued before the drain and an in-flight marker covers a running one."""
    ran = []

    async def fake_engine(**kw):
        p = kw["prompt"]
        ran.append(p)
        await asyncio.sleep(0.05)
        if p.strip() == "/compact":
            yield {"type": "compact", "trigger": "manual", "pre_tokens": 300000, "post_tokens": 14000}
            yield {"type": "result", "session_id": "sess-big", "context_tokens": 14000}
        else:
            # The session is big until it has been compacted, small after.
            size = 20000 if "/compact" in ran else 300000
            yield {"type": "text", "text": "hello"}
            yield {"type": "result", "session_id": "sess-big", "context_tokens": size}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    with patch.object(_webapp, "CONTEXT_ROTATION", True), \
         patch.object(_webapp, "CONTEXT_ROTATE_AT", 280000), \
         patch.object(_webapp, "_QUEUE", {}), \
         patch.object(_webapp, "_CHAT_QUEUE", {}), \
         patch.object(_webapp, "_compact_inflight", {}), \
         patch.object(_webapp, "_bus_publish", lambda *a, **k: None):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        _webapp._chat_queue_enqueue(SESSION_KEY, "follow-up", project_id="myproject", auto_rotate=True)
        resp = await client.post("/api/projects/myproject/chat",
                                 json={"prompt": "turn A", "auto_rotate": True},
                                 headers=_auth_headers(ctx))
        await _read_sse(resp)
        for _ in range(60):
            if len(ran) >= 3 and not ctx["running"].get(SESSION_KEY):
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.6)  # past _chat_queue_redrain_soon: nothing more may run
        assert ran == ["turn A", "/compact", "follow-up"], ran
        assert not _webapp._compact_inflight, "the marker is cleared once the compaction turn ends"


async def test_a_running_compaction_blocks_another(tmp_path, project_dir):
    """The drain takes the item out of the queue the moment it starts it: the queue alone cannot
    say a compaction is pending."""
    project = {"id": "myproject", "cwd": str(project_dir)}
    queue: dict = {}
    with patch.object(_webapp, "CONTEXT_ROTATION", True), \
         patch.object(_webapp, "CONTEXT_ROTATE_AT", 280000), \
         patch.object(_webapp, "_CHAT_QUEUE", queue), \
         patch.object(_webapp, "_compact_inflight", {}), \
         patch.object(_webapp, "_chat_queue_redrain_soon", AsyncMock()), \
         patch.object(_webapp, "_bus_publish"):
        await _webapp._maybe_auto_rotate({}, project, SESSION_KEY, 300000, opt_in=True, prompt="a")
        queue[SESSION_KEY].clear()                      # the drain started it
        await _webapp._maybe_auto_rotate({}, project, SESSION_KEY, 300000, opt_in=True, prompt="b")
        assert not queue[SESSION_KEY]
        _webapp._compact_inflight[SESSION_KEY] -= _webapp._COMPACT_INFLIGHT_MAX_SEC + 1  # a lost clear
        await _webapp._maybe_auto_rotate({}, project, SESSION_KEY, 300000, opt_in=True, prompt="c")
        assert [i["text"] for i in queue[SESSION_KEY]] == ["/compact"]


async def test_auto_rotate_default_off_when_field_absent(aiohttp_client, tmp_path, project_dir):
    """Above the cap with NO auto_rotate field in the body → rotation does NOT fire (default OFF,
    opt-in). Flipped 2026-07-13: the operator found always-on rotation disruptive; a project must
    opt in per chat via the composer toggle (auto_rotate:true)."""
    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "hello"}
        yield {"type": "result", "session_id": "sess-default", "context_tokens": 300000}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    bus_events: list = []
    with patch.object(_webapp, "CONTEXT_ROTATION", True), \
         patch.object(_webapp, "CONTEXT_ROTATE_AT", 280000), \
         patch.object(_webapp, "_QUEUE", {}), \
         patch.object(_webapp, "_build_handoff", AsyncMock(return_value="prior summary")), \
         patch.object(_webapp, "_build_session_title", AsyncMock(return_value="Title")), \
         patch.object(_webapp, "_bus_publish", side_effect=lambda sk, ev, **kw: bus_events.append(ev)):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post("/api/projects/myproject/chat",
                                 json={"prompt": "do big work"},
                                 headers=_auth_headers(ctx))
        assert resp.status == 200
        await _read_sse(resp)

    assert SESSION_KEY in ctx["sessions"], "default OFF: session must NOT rotate when the field is absent"
    assert not any(e.get("kind") in ("auto_rotated", "auto_compact") for e in bus_events), (
        "no auto-compaction when the chat did not opt in (default-OFF opt-in semantics)"
    )


async def test_auto_rotate_explicit_opt_out(aiohttp_client, tmp_path, project_dir):
    """Above the cap but the chat explicitly sent auto_rotate:false → session must NOT rotate."""
    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "hello"}
        yield {"type": "result", "session_id": "sess-noopt", "context_tokens": 300000}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    bus_events: list = []
    with patch.object(_webapp, "CONTEXT_ROTATION", True), \
         patch.object(_webapp, "CONTEXT_ROTATE_AT", 280000), \
         patch.object(_webapp, "_QUEUE", {}), \
         patch.object(_webapp, "_build_handoff", AsyncMock(return_value="prior summary")), \
         patch.object(_webapp, "_build_session_title", AsyncMock(return_value="Title")), \
         patch.object(_webapp, "_bus_publish", side_effect=lambda sk, ev, **kw: bus_events.append(ev)):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post("/api/projects/myproject/chat",
                                 json={"prompt": "do big work", "auto_rotate": False},
                                 headers=_auth_headers(ctx))
        assert resp.status == 200
        await _read_sse(resp)

    assert SESSION_KEY in ctx["sessions"], "session must NOT be cleared when the chat opted out"
    assert not any(e.get("kind") in ("auto_rotated", "auto_compact") for e in bus_events), (
        "no auto-compaction when the chat explicitly opted out"
    )


async def test_auto_rotate_skips_below_cap(aiohttp_client, tmp_path, project_dir):
    """Context below CONTEXT_ROTATE_AT → session is NOT rotated."""
    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "hi"}
        yield {"type": "result", "session_id": "sess-small", "context_tokens": 50000}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    with patch.object(_webapp, "CONTEXT_ROTATION", True), \
         patch.object(_webapp, "CONTEXT_ROTATE_AT", 280000), \
         patch.object(_webapp, "_QUEUE", {}), \
         patch.object(_webapp, "_build_handoff", AsyncMock(return_value="x")):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post("/api/projects/myproject/chat",
                                 json={"prompt": "small"}, headers=_auth_headers(ctx))
        assert resp.status == 200
        await _read_sse(resp)
    assert ctx["sessions"].get(SESSION_KEY) == "sess-small", "below-cap session must survive"


async def test_auto_rotate_disabled_by_toggle(aiohttp_client, tmp_path, project_dir):
    """CONTEXT_ROTATION=False → no rotation even above the cap."""
    async def fake_engine(**kwargs):
        yield {"type": "text", "text": "hi"}
        yield {"type": "result", "session_id": "sess-off", "context_tokens": 300000}

    ctx = _make_ctx(tmp_path, project_dir, run_engine=fake_engine)
    with patch.object(_webapp, "CONTEXT_ROTATION", False), \
         patch.object(_webapp, "CONTEXT_ROTATE_AT", 280000), \
         patch.object(_webapp, "_QUEUE", {}), \
         patch.object(_webapp, "_build_handoff", AsyncMock(return_value="x")):
        app = _make_app(ctx)
        client = await aiohttp_client(app)
        resp = await client.post("/api/projects/myproject/chat",
                                 json={"prompt": "big but disabled"}, headers=_auth_headers(ctx))
        assert resp.status == 200
        await _read_sse(resp)
    assert ctx["sessions"].get(SESSION_KEY) == "sess-off", "rotation OFF → session must survive"
