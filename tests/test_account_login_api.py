"""HTTP side of the cockpit sign-in, and the send-path refusal for a signed-out subscription.

Invariants:
  1. A turn on a subscription the CLI says is signed out is refused BEFORE the engine runs, with
     `login_required` + the account, so the chat can offer the login in place.
  2. A cached "signed out" is re-checked fresh before refusing (a terminal login a minute ago
     must not bounce a message), and "could not tell" never refuses.
  3. With no probe in ctx (unit tests, a ctx not built by bot.py) nothing changes.
  4. A chat pinned to an extra account with no credentials gets the same structured refusal;
     a broken config dir (which a login cannot fix) does not claim it can be fixed by one.
  5. /api/agent-providers greys out a signed-out `main` and marks every login-fixable row.
  6. The login endpoints map the module's outcomes to clear HTTP answers.
  7. After a login, only IDLE live clients of THAT account are evicted.
"""
import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).parent))

import account_login as _al
import webapp as _webapp

from test_spec092_runtime_wiring import (  # noqa: F401 — fixtures are used by name
    _auth, chats_app, fake_ctx, reset_chat_queue, reset_monitors_and_bg,
)


@pytest.fixture(autouse=True)
def _own_accounts_registry(tmp_path, monkeypatch):
    """The accounts.json of the machine running the suite must not decide a test: on a cockpit whose
    active account is an extra one, a signed-out `main` refused nothing and the first test failed."""
    monkeypatch.setenv("_CARDLOOP_DATA_DIR", str(tmp_path / "accounts-registry"))


def _probe(answers):
    """A fake `auth_status`: answers[(account, fresh?)] -> status; records every call."""
    calls = []

    async def probe(aid, max_age=90.0):
        fresh = max_age == 0
        calls.append((aid, fresh))
        return answers.get((aid, fresh), answers.get(aid))
    probe.calls = calls
    return probe


SIGNED_OUT = {"logged_in": False, "method": "none", "email": "", "expires_at": None}
LOGGED_IN = {"logged_in": True, "method": "claude.ai", "email": "a@b.c", "expires_at": None}


def _engine_spy():
    calls = []

    async def engine(**kwargs):
        calls.append(kwargs)
        yield {"type": "text", "text": "hi"}
        yield {"type": "result", "session_id": "s1"}
    return engine, calls


def _chat(fake_ctx, **extra):
    _webapp._save_chats(fake_ctx, {
        "myproject": {"active": "aaaaaa",
                      "chats": [{"id": "aaaaaa", "name": "Main", "provider": "claude", **extra}]},
    })


async def _send(client, fake_ctx):
    return await client.post("/api/projects/myproject/chat",
                             json={"prompt": "hello there", "chat_id": "aaaaaa"},
                             headers=_auth(fake_ctx))


# ── 1-3: the send path ──────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_signed_out_main_refuses_the_turn_with_the_account(aiohttp_client, fake_ctx, chats_app):
    engine, calls = _engine_spy()
    fake_ctx["run_engine"] = engine
    probe = _probe({"main": SIGNED_OUT})
    fake_ctx["account_auth_status"] = probe
    _chat(fake_ctx)
    client = await aiohttp_client(chats_app)
    resp = await _send(client, fake_ctx)
    assert resp.status == 409
    body = await resp.json()
    assert body["login_required"] is True and body["account"] == "main"
    assert "signed out" in body["error"]
    assert calls == [], "the engine must not start on a signed-out subscription"
    assert ("main", True) in probe.calls, "a refusal must be confirmed by a FRESH probe"


@pytest.mark.asyncio
async def test_stale_signed_out_is_rechecked_and_the_turn_runs(aiohttp_client, fake_ctx, chats_app):
    engine, calls = _engine_spy()
    fake_ctx["run_engine"] = engine
    fake_ctx["account_auth_status"] = _probe({("main", False): SIGNED_OUT, ("main", True): LOGGED_IN})
    _chat(fake_ctx)
    client = await aiohttp_client(chats_app)
    resp = await _send(client, fake_ctx)
    assert resp.status == 200
    await resp.text()
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("probe", [None, _probe({"main": None}), _probe({"main": LOGGED_IN})])
async def test_no_probe_unknown_or_logged_in_never_refuses(aiohttp_client, fake_ctx, chats_app, probe):
    engine, calls = _engine_spy()
    fake_ctx["run_engine"] = engine
    if probe is not None:
        fake_ctx["account_auth_status"] = probe
    _chat(fake_ctx)
    client = await aiohttp_client(chats_app)
    resp = await _send(client, fake_ctx)
    assert resp.status == 200
    await resp.text()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_local_backend_turn_is_not_gated_on_the_subscription(aiohttp_client, fake_ctx, chats_app, monkeypatch):
    """An all-local chat spends no subscription; a signed-out Claude login must not block it."""
    engine, calls = _engine_spy()
    fake_ctx["run_engine"] = engine
    fake_ctx["account_auth_status"] = _probe({"main": SIGNED_OUT})

    async def backend_ok(ctx, chat, provider, project):
        return "ollama", ""

    async def no_coerce(ctx, backend, model):
        return model, ""
    monkeypatch.setattr(_webapp, "_resolve_run_backend", backend_ok)
    monkeypatch.setattr(_webapp, "_coerce_model_for_backend", no_coerce)
    _chat(fake_ctx, backend="ollama")
    client = await aiohttp_client(chats_app)
    resp = await _send(client, fake_ctx)
    assert resp.status == 200
    await resp.text()
    assert len(calls) == 1


# ── 4: a chat pinned to an extra account ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_pinned_account_without_credentials_offers_a_login(aiohttp_client, fake_ctx, chats_app, monkeypatch):
    monkeypatch.setattr(_webapp._accounts, "validate",
                        lambda aid: (False, "not logged in yet (no .credentials.json)"))
    monkeypatch.setattr(_webapp._accounts, "inspect", lambda aid: {"label": "Work"})
    engine, calls = _engine_spy()
    fake_ctx["run_engine"] = engine
    _chat(fake_ctx, account="work")
    client = await aiohttp_client(chats_app)
    resp = await _send(client, fake_ctx)
    assert resp.status == 409
    body = await resp.json()
    assert body["login_required"] is True and body["account"] == "work"
    assert "'Work'" in body["error"] and "no .credentials.json" in body["error"]
    assert calls == []


@pytest.mark.asyncio
async def test_pinned_account_with_a_missing_dir_does_not_promise_a_login(aiohttp_client, fake_ctx, chats_app, monkeypatch):
    monkeypatch.setattr(_webapp._accounts, "validate", lambda aid: (False, "config dir missing (/x)"))
    _chat(fake_ctx, account="work")
    client = await aiohttp_client(chats_app)
    resp = await _send(client, fake_ctx)
    assert resp.status == 409
    body = await resp.json()
    assert "login_required" not in body
    assert "config dir missing" in body["error"]


# ── 5: the picker's rows ─────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_agent_providers_greys_a_signed_out_main(aiohttp_client, fake_ctx, monkeypatch):
    from aiohttp import web

    monkeypatch.setattr(_webapp._accounts, "list_accounts", lambda: [
        {"id": "main", "label": "Main", "ok": True, "active": True, "email": "", "plan": "max"},
        {"id": "work", "label": "Work", "ok": False, "active": False,
         "reason": "credentials have no accessToken"},
        {"id": "odd", "label": "Odd", "ok": False, "active": False, "reason": "config dir missing (/x)"},
    ])
    fake_ctx["account_auth_status"] = _probe({"main": SIGNED_OUT, "work": SIGNED_OUT, "odd": None})
    app = web.Application(middlewares=[_webapp.auth_middleware])
    app["ctx"] = fake_ctx
    app.router.add_get("/api/agent-providers", _webapp.api_agent_providers)
    client = await aiohttp_client(app)
    resp = await client.get("/api/agent-providers", headers=_auth(fake_ctx))
    assert resp.status == 200
    claude = next(p for p in (await resp.json())["providers"] if p["provider"] == "claude")
    rows = {a["id"]: a for a in claude["accounts"]}
    assert rows["main"]["available"] is False and rows["main"]["login_required"] is True
    assert rows["main"]["reason"] == "signed out — log in"
    assert rows["work"]["login_required"] is True
    assert rows["odd"]["login_required"] is False, "a login cannot fix a missing config dir"
    # The server's swap rule is the FILE check, not the sign-out: main stays main.
    assert rows["main"]["falls_back"] is False
    assert rows["work"]["falls_back"] is True


# ── 6: the login endpoints ───────────────────────────────────────────────────────────────────

@pytest.fixture
def login_app(fake_ctx):
    from aiohttp import web

    app = web.Application(middlewares=[_webapp.auth_middleware])
    app["ctx"] = fake_ctx
    app.router.add_post("/api/accounts/{id}/login", _webapp.api_account_login_start)
    app.router.add_post("/api/accounts/login/{login_id}/code", _webapp.api_account_login_code)
    app.router.add_post("/api/accounts/login/{login_id}/cancel", _webapp.api_account_login_cancel)
    return app


class _Sess:
    def __init__(self, state="waiting_code", error="", email=""):
        self.id, self.account_id, self.state, self.error, self.email = "L1", "work", state, error, email

    def public(self):
        return {"login_id": self.id, "account": self.account_id, "state": self.state,
                "url": "https://claude.ai/oauth/authorize?z" if self.state == "waiting_code" else "",
                "error": self.error, "email": self.email, "expires_in": 600}


@pytest.mark.asyncio
async def test_login_start_and_code_success(aiohttp_client, fake_ctx, login_app, monkeypatch):
    async def start(aid):
        assert aid == "work"
        return _Sess()

    async def submit(lid, code):
        assert (lid, code) == ("L1", "abc#def")
        return _Sess(state="done", email="w@x.y")
    monkeypatch.setattr(_al, "start", start)
    monkeypatch.setattr(_al, "submit", submit)
    monkeypatch.setattr(_webapp._accounts, "inspect", lambda aid: {"id": aid, "ok": True})
    client = await aiohttp_client(login_app)
    r = await client.post("/api/accounts/work/login", json={}, headers=_auth(fake_ctx))
    assert r.status == 200
    body = await r.json()
    assert body["url"].startswith("https://") and body["login_id"] == "L1"
    r = await client.post("/api/accounts/login/L1/code", json={"code": "abc#def"}, headers=_auth(fake_ctx))
    assert r.status == 200
    body = await r.json()
    assert body["state"] == "done" and body["email"] == "w@x.y" and body["account_info"]["ok"] is True
    assert body["shares_login_with"] == ""


@pytest.mark.asyncio
async def test_login_into_an_already_used_subscription_says_which(aiohttp_client, fake_ctx, login_app, monkeypatch):
    """claude.ai approves whoever is signed in to the browser. Signing the work slot in with the
    personal account succeeds, so the success itself has to say both slots now spend one limit."""
    async def submit(lid, code):
        return _Sess(state="done", email="me@x.y")
    monkeypatch.setattr(_al, "submit", submit)
    monkeypatch.setattr(_webapp._accounts, "inspect", lambda aid: {"id": aid, "ok": True, "label": aid.title()})
    monkeypatch.setattr(_webapp._accounts, "twin_of", lambda aid: "main" if aid == "work" else "")
    client = await aiohttp_client(login_app)
    r = await client.post("/api/accounts/login/L1/code", json={"code": "abc#def"}, headers=_auth(fake_ctx))
    assert r.status == 200 and (await r.json())["shares_login_with"] == "Main"


@pytest.mark.asyncio
async def test_login_failures_are_400_with_the_reason(aiohttp_client, fake_ctx, login_app, monkeypatch):
    async def start(aid):
        raise _al.LoginError("unknown account 'zzz'")

    async def submit(lid, code):
        return _Sess(state="failed", error="Couldn't log in: That code wasn't accepted.")
    monkeypatch.setattr(_al, "start", start)
    monkeypatch.setattr(_al, "submit", submit)
    client = await aiohttp_client(login_app)
    r = await client.post("/api/accounts/zzz/login", json={}, headers=_auth(fake_ctx))
    assert r.status == 400 and "unknown account" in (await r.json())["error"]
    r = await client.post("/api/accounts/login/L1/code", json={"code": "nope"}, headers=_auth(fake_ctx))
    assert r.status == 400
    assert "wasn't accepted" in (await r.json())["error"]


@pytest.mark.asyncio
async def test_login_endpoints_require_auth(aiohttp_client, login_app):
    client = await aiohttp_client(login_app)
    r = await client.post("/api/accounts/main/login", json={})
    assert r.status == 401


# ── 7: post-login eviction ───────────────────────────────────────────────────────────────────

def test_evict_after_login_takes_only_idle_clients_of_that_account(monkeypatch):
    import engine

    evicted = []

    async def fake_evict(key, ctx):
        evicted.append(key)
        (ctx or {}).get("live_clients", {}).pop(key, None)
    monkeypatch.setattr(engine, "_evict_live_client", fake_evict)
    monkeypatch.setattr(engine, "_session_has_live_subagents", lambda k: k == "w-subagents")

    def entry(key, account):
        return engine._LiveEntry(client=None, fingerprint="f", last_used=0.0, idle_task=None,
                                 session_key=key, account=account)
    ctx = {
        "live_clients": {
            "w-idle": entry("w-idle", "work"),
            "w-busy": entry("w-busy", "work"),
            "w-subagents": entry("w-subagents", "work"),
            "m-idle": entry("m-idle", "main"),
            "m-legacy": entry("m-legacy", ""),
        },
        "running": {"w-busy": True},
    }
    out = asyncio.new_event_loop().run_until_complete(engine.evict_idle_clients_for_account("work", ctx))
    assert out == ["w-idle"] and evicted == ["w-idle"]
    evicted.clear()
    out = asyncio.new_event_loop().run_until_complete(engine.evict_idle_clients_for_account("main", ctx))
    assert sorted(out) == ["m-idle", "m-legacy"], "an entry with no recorded account is main's"
