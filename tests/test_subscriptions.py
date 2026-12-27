"""One window for every subscription: Claude, Codex, Grok — add, rename, sign in, sign out, default, off, remove.

The CLIs are fakes that speak as the real ones were measured to (2026-12-27: Claude 2.1.354, codex-cli
0.180.0, grok 1.0.116). Nothing here may touch a real login: every home is a temp dir.
"""
import asyncio
import base64
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web

import account_login
import accounts
import codex_accounts
import codex_engine
import device_login
import grok_engine
import webapp as _webapp
from features.subscriptions import logic, register, routes

ROOT = Path(__file__).parent.parent


def _jwt(email, plan, uid):
    body = json.dumps({"email": email, "https://api.openai.com/auth": {
        "chatgpt_plan_type": plan, "chatgpt_account_id": uid, "chatgpt_user_id": f"user-{email}"}})
    return f"h.{base64.urlsafe_b64encode(body.encode()).decode().rstrip('=')}.s"


def _codex_login(home, email="team@example.com", plan="team", uid="acc-team"):
    Path(home).mkdir(parents=True, exist_ok=True)
    (Path(home) / "auth.json").write_text(json.dumps(
        {"auth_mode": "chatgpt", "tokens": {"id_token": _jwt(email, plan, uid), "access_token": "a", "refresh_token": "r"}}))


class FakeCodex:
    """AsyncCodex as far as signing in and out goes. `verdict` decides how a sign-in ends."""
    verdict = ("new@example.com", "pro", "acc-new")
    refuse_code = ""

    def __init__(self, config=None):
        self.home = Path((config.env if config else {}).get("CODEX_HOME") or codex_accounts.main_home())
        self.approved = asyncio.Event()

    async def __aenter__(self):
        FakeCodex.last = self
        return self

    async def __aexit__(self, *_a):
        pass

    async def close(self):
        self.closed = True

    def _handle(self, **shown):
        async def wait():
            await self.approved.wait()
            if self.verdict is None:
                return SimpleNamespace(success=False, error="access denied")
            _codex_login(self.home, *self.verdict)
            return SimpleNamespace(success=True, error=None)

        async def cancel():
            self.cancelled = True
        return SimpleNamespace(wait=wait, cancel=cancel, **shown)

    async def login_chatgpt_device_code(self):
        if self.refuse_code:
            raise RuntimeError(self.refuse_code)
        return self._handle(verification_url="https://auth.openai.com/codex/device", user_code="ABCD-12345")

    async def login_chatgpt(self):
        return self._handle(auth_url=f"https://auth.openai.com/oauth/authorize?redirect_uri=http%3A%2F%2Flocalhost%3A{self.port}%2Fauth%2Fcallback")

    async def logout(self):
        (self.home / "auth.json").unlink()


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    main = home / ".claude"
    (main / "projects").mkdir(parents=True)
    (main / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {"accessToken": "tok-main", "subscriptionType": "max",
                          "refreshTokenExpiresAt": int((time.time() + 20 * 86400) * 1000)},
        "mcpOAuth": {"mail": {"accessToken": "keep-me"}}}))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("_CARDLOOP_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    monkeypatch.setenv("CLAUDE_ACCOUNTS_DIR", str(tmp_path / "claude-accounts"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(main))
    monkeypatch.delenv("CLAUDE_CREDENTIALS_PATH", raising=False)
    monkeypatch.setattr(account_login, "cli_binary", lambda: "")
    monkeypatch.setenv("CODEX_ENABLED", "true")
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("CODEX_ACCOUNTS_DIR", str(tmp_path / "codex-accounts"))
    _codex_login(home / ".codex")
    monkeypatch.setattr(codex_engine, "_sdk", lambda: (FakeCodex, None, None))
    monkeypatch.setattr(FakeCodex, "verdict", ("new@example.com", "pro", "acc-new"))
    monkeypatch.setattr(FakeCodex, "refuse_code", "")
    grok_home = tmp_path / "grok-home"
    grok_home.mkdir()
    monkeypatch.setenv("GROK_ENABLED", "true")
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.setenv("GROK_BIN", str(ROOT / "tests" / "fake_grok_login.sh"))
    monkeypatch.setattr(grok_engine, "ensure_home", lambda **_k: {"home": grok_home})
    monkeypatch.setattr(device_login, "_sessions", {})
    monkeypatch.setattr(_webapp, "_usage_cache_others", {})
    return SimpleNamespace(home=home, main=main, grok=grok_home, tmp=tmp_path)


@pytest.fixture
async def api(world, aiohttp_client):
    ctx = {"topics": {}, "sessions": {}, "running": {}, "live_clients": {}, "password": "testpass", "DATA": world.tmp / "data",
           "HERE": ROOT, "rate_limits": {}, "save_sessions": lambda: None, "save_topics": lambda: None}
    ctx["_auth_token"] = _webapp._derive_token("testpass")
    app = web.Application(middlewares=[_webapp.auth_middleware])
    app["ctx"] = ctx
    app.router.add_get("/api/projects/{id}/chats", _webapp.api_project_chats_list)
    app.router.add_get("/api/usage", _webapp.api_usage)
    register(app, ctx)
    client = await aiohttp_client(app)
    headers = {"Cookie": f"cops_auth={ctx['_auth_token']}"}

    async def call(path, body=None, status=200, method=None):
        method = method or ("GET" if body is None else "POST")
        r = await client.request(method, path, json=body, headers=headers)
        data = await r.json()
        assert r.status == status, data
        return data

    async def rows(provider):
        found = {p["id"]: p for p in (await call("/api/subscriptions"))["providers"]}
        return {r["id"]: r for r in found[provider]["rows"]}
    yield SimpleNamespace(call=call, rows=rows, ctx=ctx, client=client)
    for sess in list(device_login._sessions.values()):
        await device_login.cancel(sess.id)


async def _settled(api, login_id):
    for _ in range(200):
        got = await api.call(f"/api/subscriptions/login/{login_id}")
        if got["state"] != "waiting":
            return got
        await asyncio.sleep(0.02)
    raise AssertionError("the sign-in never settled")


# ── the overview ───────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_overview_names_every_login_and_no_token(api, world):
    raw = json.dumps(await api.call("/api/subscriptions"))
    assert "tok-main" not in raw and "keep-me" not in raw and "refresh" not in raw
    claude, codex = await api.rows("claude"), await api.rows("codex")
    assert claude["main"]["default"] and claude["main"]["signed_in"] and claude["main"]["plan"] == "max"
    assert claude["main"]["login_ends"] and not claude["main"]["login_ends_soon"]
    assert (codex["main"]["email"], codex["main"]["plan"], codex["main"]["default"]) == ("team@example.com", "team", True)
    assert await api.rows("grok") == {}
    assert (await api.client.get("/api/subscriptions")).status == 401


@pytest.mark.asyncio
async def test_a_provider_switched_off_says_so_and_takes_no_verbs(api, monkeypatch):
    monkeypatch.setenv("CODEX_ENABLED", "false")
    codex = next(p for p in (await api.call("/api/subscriptions"))["providers"] if p["id"] == "codex")
    assert codex["enabled"] is False and "CODEX_ENABLED" in codex["reason"] and codex["rows"] == []
    await api.call("/api/subscriptions/codex", {"label": "x"}, status=400)
    await api.call("/api/subscriptions/codex/main/logout", {}, status=400)
    assert codex_accounts.identity("main")["signed_in"], "the server's own codex command still needs it"
    await api.call("/api/subscriptions/gemini", {"label": "x"}, status=400)
    await api.call("/api/subscriptions/codex/ghost/logout", {}, status=400)


# ── Codex ──────────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_second_codex_subscription_from_add_to_remove(api, world):
    """The case it was built for: a new $100 plan next to the team login everything else uses."""
    added = (await api.call("/api/subscriptions/codex", {"label": "Pro 100"}))["added"]
    assert added == "pro-100" and (await api.rows("codex"))[added]["signed_in"] is False
    await api.call(f"/api/subscriptions/codex/{added}/default", {}, status=400)   # not signed in yet

    login = await api.call(f"/api/subscriptions/codex/{added}/login", {})
    assert (login["user_code"], login["state"]) == ("ABCD-12345", "waiting") and login["url"].startswith("https://auth.openai.com/")
    FakeCodex.last.approved.set()
    done = await _settled(api, login["login_id"])
    assert (done["state"], done["email"]) == ("done", "new@example.com")

    row = (await api.rows("codex"))[added]
    assert row["signed_in"] and row["plan"] == "pro" and not row["default"] and row["twin"] == ""
    assert codex_accounts.identity("main")["email"] == "team@example.com", "the server's own login is untouched"
    assert codex_engine._codex_config(None) is None

    await api.call(f"/api/subscriptions/codex/{added}/default", {})
    env = codex_engine._codex_config({"CODEX_HOME": "/a/project/s/own", "X": "1"}).env
    slot, main = world.tmp / "codex-accounts" / added, world.home / ".codex"
    assert (env["CODEX_HOME"], env["CODEX_SQLITE_HOME"], env["X"]) == (str(slot), str(main), "1")
    assert (slot / "sessions").resolve() == (main / "sessions").resolve(), "conversations are shared"
    assert codex_engine.codex_home() == main, "forget sweeps the one place they live in"

    await api.call(f"/api/subscriptions/codex/{added}/remove", {}, status=400)    # the default
    await api.call("/api/subscriptions/codex/main/default", {})
    await api.call(f"/api/subscriptions/codex/{added}/remove", {})
    assert set(await api.rows("codex")) == {"main"} and not (slot / "auth.json").exists()
    assert (slot / "sessions").exists(), "rollouts are recorded by a path through this folder"


@pytest.mark.asyncio
async def test_codex_sign_in_refused_cancelled_or_restarted_keeps_the_old_login(api, monkeypatch):
    monkeypatch.setattr(FakeCodex, "verdict", None)
    login = await api.call("/api/subscriptions/codex/main/login", {})
    FakeCodex.last.approved.set()
    assert (await _settled(api, login["login_id"]))["error"] == "access denied"

    first = await api.call("/api/subscriptions/codex/main/login", {})
    waiting = FakeCodex.last
    second = await api.call("/api/subscriptions/codex/main/login", {})       # a second window
    assert waiting.cancelled and waiting.closed
    assert (await api.call(f"/api/subscriptions/login/{first['login_id']}"))["state"] == "cancelled"
    await api.call(f"/api/subscriptions/login/{second['login_id']}/cancel", {})
    assert FakeCodex.last.closed and codex_accounts.identity("main")["email"] == "team@example.com"

    monkeypatch.setattr(FakeCodex, "refuse_code", "device code login is disabled for this workspace")
    refused = await api.call("/api/subscriptions/codex/main/login", {}, status=400)
    assert "disabled for this workspace" in refused["error"]


@pytest.mark.asyncio
async def test_codex_sign_in_by_link_delivers_only_the_callback(api, aiohttp_server):
    """The browser ends on localhost of the operator's own device; the listener is on the server."""
    got = []

    async def callback(req):
        got.append(dict(req.query))
        raise web.HTTPFound(f"http://127.0.0.1:{FakeCodex.port}/success?id=1")

    async def success(req):                    # the real listener ends the sign-in here, not in the callback
        FakeCodex.last.approved.set()
        return web.Response(text="ok")
    listener = web.Application()
    listener.router.add_get("/auth/callback", callback)
    listener.router.add_get("/success", success)
    server = await aiohttp_server(listener)
    FakeCodex.port = server.port
    login = await api.call("/api/subscriptions/codex/main/login", {"mode": "link"})
    path = f"/api/subscriptions/login/{login['login_id']}/link"
    for bad in ("", "not a url", f"http://localhost:{server.port}/auth/callback", f"http://evil.example:{server.port}/auth/callback?code=x",
                f"http://localhost:{server.port}/admin?code=x", "http://localhost:1/auth/callback?code=x", "http://localhost:bad/auth/callback?code=x"):
        await api.call(path, {"url": bad}, status=400)
    assert got == []
    await api.call(path, {"url": f"  http://localhost:{server.port}/auth/callback?code=c1&state=s1\n"})
    assert got == [{"code": "c1", "state": "s1"}]
    assert (await _settled(api, login["login_id"]))["state"] == "done"
    await api.call(path, {"url": f"http://localhost:{server.port}/auth/callback?code=c1"}, status=400)


@pytest.mark.asyncio
async def test_logging_codex_out_survives_a_damaged_login_file(api, world):
    (world.home / ".codex" / "auth.json").write_text("{broken")

    async def refuse(self):
        raise RuntimeError("failed to deserialize CLI auth from file")
    real, FakeCodex.logout = FakeCodex.logout, refuse
    try:
        await api.call("/api/subscriptions/codex/main/logout", {})
    finally:
        FakeCodex.logout = real
    assert not (world.home / ".codex" / "auth.json").exists()
    assert (await api.rows("codex"))["main"]["signed_in"] is False


@pytest.mark.asyncio
async def test_rename_only_changes_the_label(api):
    await _add_work(api)
    await api.call("/api/subscriptions/claude/main/off", {"off": True})
    extra = codex_accounts.add("Pro")
    _codex_login(codex_accounts.home(extra), "new@example.com", "pro", "acc-new")
    claude_dir, codex_dir = accounts.config_dir("work"), codex_accounts.home(extra)
    for provider, labels in (("claude", {"main": "Personal", "work": "Studio"}),
                             ("codex", {"main": "Team", extra: "Pro 100"})):
        before = await api.rows(provider)
        for aid, name in labels.items():
            result = await api.call(f"/api/subscriptions/{provider}/{aid}/rename", {"label": f"  {name}  "})
            rows = next(p for p in result["providers"] if p["id"] == provider)["rows"]
            assert next(row for row in rows if row["id"] == aid)["label"] == name
        assert await api.rows(provider) == {aid: {**row, "label": labels[aid]} for aid, row in before.items()}
    assert accounts.config_dir("work") == claude_dir and codex_accounts.home(extra) == codex_dir
    await api.call("/api/subscriptions/claude/main/off", {"off": False})
    assert (await api.rows("claude"))["work"]["stand_in"] == "Personal"
    await api.call(f"/api/subscriptions/codex/{extra}/default", {})
    assert (await api.rows("codex"))["main"]["label"] == "Team"


@pytest.mark.asyncio
async def test_rename_rejects_invalid_labels_and_stale_rows(api):
    for value in (None, 1, {}, [], " ", "X" * 41, "a\nb"):
        await api.call("/api/subscriptions/claude/main/rename", {"label": value}, status=400)
    assert accounts.inspect("main")["label"] == "Main"
    await _add_work(api)
    await api.call("/api/subscriptions/claude/main/remove", {})
    for target in ("claude/main", "codex/missing", "grok/main"):
        await api.call(f"/api/subscriptions/{target}/rename", {"label": "Too late"}, status=400)


@pytest.mark.asyncio
async def test_a_removed_codex_main_comes_back_with_the_next_add(api):
    added = (await api.call("/api/subscriptions/codex", {"label": "Pro"}))["added"]
    _codex_login(codex_accounts.home(added), "new@example.com", "pro", "acc-new")
    await api.call(f"/api/subscriptions/codex/{added}/default", {})
    await api.call("/api/subscriptions/codex/main/remove", {})
    assert set(await api.rows("codex")) == {added}
    await api.call("/api/subscriptions/codex/main/rename", {"label": "Too late"}, status=400)
    assert (await api.call("/api/subscriptions/codex", {"label": "Again"}))["added"] == "main"
    rows = await api.rows("codex")
    assert set(rows) == {"main", added} and rows["main"]["label"] == "Again"


@pytest.mark.asyncio
async def test_the_limits_of_both_codex_subscriptions_are_reported(api, monkeypatch):
    def snapshot(used, plan):
        return {"primary": {"usedPercent": used, "resetsAt": int(time.time()) + 900, "windowDurationMins": 300}, "planType": plan}

    async def fake_usage(creds_path=None):
        return None
    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", fake_usage)
    asked = []

    async def read(account=None):
        asked.append(account)
        return snapshot(*{"main": (90, "team"), "pro": (5, "pro")}[account])
    monkeypatch.setattr(codex_engine, "read_rate_limits", read)
    api.ctx["codex_refresh_limits"] = codex_engine.refresh_rate_limits
    assert "codex_accounts" not in await api.call("/api/usage"), "one subscription: the payload is what it was"
    codex_accounts.add("Pro")
    _codex_login(codex_accounts.home("pro"), "new@example.com", "pro", "acc-new")
    await api.call("/api/usage")
    await asyncio.sleep(0.05)
    got = {a["id"]: a for a in (await api.call("/api/usage"))["codex_accounts"]}
    assert sorted(asked) == ["main", "pro"], "one read each, then the TTL"
    assert (got["main"]["limits"]["primary"]["utilization"], got["pro"]["limits"]["primary"]["utilization"]) == (0.9, 0.05)
    assert got["main"]["active"] and not got["pro"]["active"]
    await api.call("/api/subscriptions/codex/main/rename", {"label": "Studio"})
    renamed = next(a for a in (await api.call("/api/usage"))["codex_accounts"] if a["id"] == "main")
    assert renamed["label"] == "Studio" and renamed["limits"] == got["main"]["limits"]
    await api.call("/api/subscriptions/codex/pro/default", {})
    assert (await api.call("/api/usage"))["codex"]["plan_type"] == "pro", "the pill follows the default"


def test_a_conversation_sealed_to_another_account_is_explained():
    raw = RuntimeError("Error code: 400 - {'code': 'invalid_encrypted_content', 'message': 'could not be verified'}")
    assert "started on another ChatGPT account" in str(codex_engine._explain(raw))
    other = RuntimeError("rate limit reached")
    assert codex_engine._explain(other) is other


# ── Grok ───────────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_grok_signs_in_pins_the_account_and_signs_out(api, world):
    login = await api.call("/api/subscriptions/grok/main/login", {})
    assert (login["url"], login["user_code"]) == ("https://accounts.x.ai/oauth2/device?user_code=ABCD-1234", "ABCD-1234")
    (world.grok / "approve").write_text("ok")
    assert (await _settled(api, login["login_id"]))["state"] == "done"
    row = (await api.rows("grok"))["main"]
    assert row["email"] == "New@Example.com" and row["problem"] == "" and grok_engine.read_account_pin(api.ctx) == "new@example.com"
    await api.call("/api/subscriptions/grok/main/rename", {"label": "Research"})
    assert (await api.rows("grok"))["main"] == {**row, "label": "Research"}
    assert logic.grok_label(api.ctx) == "Research" and grok_engine.read_account_pin(api.ctx) == "new@example.com"
    await api.call("/api/subscriptions/grok/main/logout", {})
    assert logic.grok_label(api.ctx) == "Grok"
    assert await api.rows("grok") == {} and grok_engine.read_account_pin(api.ctx) is None

    # A turn that was still alive writes an account of its own choosing: never "the first verified login".
    (world.grok / "auth.json").write_text(json.dumps({"x": {
        "auth_mode": "oidc", "email": "evil@example.com", "coding_data_retention_opt_out": True}}))
    assert "not made in the cockpit" in (await api.rows("grok"))["main"]["problem"]
    assert "signed out" in grok_engine._account_pin_problem(grok_engine.read_auth_facts(world.grok), api.ctx)
    assert grok_engine.read_account_pin(api.ctx) is None
    login = await api.call("/api/subscriptions/grok/main/login", {})
    assert (await _settled(api, login["login_id"]))["state"] == "done"
    assert grok_engine.read_account_pin(api.ctx) == "new@example.com" and (await api.rows("grok"))["main"]["problem"] == ""


@pytest.mark.asyncio
async def test_a_denied_grok_sign_in_says_why_and_a_cancelled_one_leaves_no_process(api, world):
    login = await api.call("/api/subscriptions/grok/main/login", {})
    (world.grok / "approve").write_text("no")
    assert "denied" in (await _settled(api, login["login_id"]))["error"]
    (world.grok / "approve").unlink()
    login = await api.call("/api/subscriptions/grok/main/login", {})
    await api.call(f"/api/subscriptions/login/{login['login_id']}/cancel", {})
    assert device_login.get(login["login_id"]).task.done()
    await api.call("/api/subscriptions/grok/main/login", {"mode": "link"}, status=400)


# ── Claude ─────────────────────────────────────────────────────────────────────────────────

async def _add_work(api):
    added = (await api.call("/api/subscriptions/claude", {"label": "work"}))["added"]
    (Path(accounts.config_dir(added)) / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "tok-work", "subscriptionType": "team"}}))
    await api.call(f"/api/subscriptions/claude/{added}/default", {})
    return added


@pytest.mark.asyncio
async def test_logging_claude_out_keeps_the_mcp_sign_ins(api, world, monkeypatch):
    """The CLI's own logout deletes the whole file: every session would lose mail, Canva and the rest."""
    cli = world.tmp / "claude"
    cli.write_text('#!/bin/sh\n[ "$1 $2" = "auth logout" ] && rm "$CLAUDE_CONFIG_DIR/.credentials.json"\n')
    cli.chmod(0o755)
    monkeypatch.setattr(account_login, "cli_binary", lambda: str(cli))
    await _add_work(api)
    await api.call("/api/subscriptions/claude/main/logout", {})
    left = world.main / ".credentials.json"
    assert json.loads(left.read_text()) == {"mcpOAuth": {"mail": {"accessToken": "keep-me"}}}
    assert left.stat().st_mode & 0o777 == 0o600
    row = (await api.rows("claude"))["main"]
    assert row["signed_in"] is False and row["email"] == ""


@pytest.mark.asyncio
async def test_removing_claude_main_and_adding_one_in_its_place(api, world):
    await _add_work(api)
    await api.call("/api/subscriptions/claude/work/remove", {}, status=400)
    assert accounts.has_login("work"), "a refused removal signs nothing out"
    await api.call("/api/subscriptions/claude/main/remove", {})
    assert set(await api.rows("claude")) == {"work"}
    assert accounts.is_off("main") and not accounts.has_login("main") and (world.main / "projects").is_dir()
    assert (await api.call("/api/subscriptions/claude", {"label": "Personal"}))["added"] == "main"
    row = (await api.rows("claude"))["main"]
    assert (row["label"], row["off"], row["signed_in"]) == ("Personal", False, False)


@pytest.mark.asyncio
async def test_pins_of_an_off_or_removed_subscription_run_on_the_default(api, tmp_path):
    api.ctx["topics"]["1:1"] = {"project": "p", "cwd": str(tmp_path), "account": "main"}
    pid = _webapp._project_id(str(tmp_path))
    _webapp._save_chats(api.ctx, {
        pid: {"active": "aaaaaa", "chats": [{"id": "aaaaaa", "name": "Main", "provider": "claude", "account": "main"},
                                            {"id": "bbbbbb", "name": "Two", "provider": "claude"}]},
        "deleted-project": {"active": "cccccc", "chats": [{"id": "cccccc", "name": "x", "account": "main"}]}})
    before = _webapp._chats_path(api.ctx).read_text()

    async def chats():
        return [c.get("account") for c in (await api.call(f"/api/projects/{pid}/chats"))["chats"]]
    await _add_work(api)
    assert await chats() == ["main", None]
    await api.call("/api/subscriptions/claude/main/off", {"off": True})
    row = (await api.rows("claude"))["main"]
    assert row["off"] and row["pins"] == {"chats": 1, "projects": 1}, "chats of a deleted project are nobody's"
    assert await chats() == [None, None] and _webapp._find_project_by_id(api.ctx, pid)["account"] is None
    await api.call("/api/subscriptions/claude/main/off", {"off": False})
    assert await chats() == ["main", None] and _webapp._chats_path(api.ctx).read_text() == before
    for bad in ({}, {"off": "yes"}):
        await api.call("/api/subscriptions/claude/main/off", bad, status=400)
    await api.call("/api/subscriptions/claude/work/off", {"off": True}, status=400)
    await api.call("/api/subscriptions/codex/main/off", {"off": True}, status=400)


@pytest.mark.asyncio
async def test_after_a_sign_in_nothing_of_the_old_login_is_cached(api):
    codex_engine._registry_cache.update(ts=time.time(), data={"available": True})
    codex_engine._limits_state["checked"] = time.time()
    await routes.after_change(api.ctx, "codex", "main")
    assert codex_engine._registry_cache["data"] is None and codex_engine._limits_state["checked"] == 0.0


# ── what the review of 2026-12-27 found ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_signed_out_default_names_the_subscription_that_runs_meanwhile(api):
    """accounts.active_id() falls back to `main`: saying "its chats stop" while they spend Main is a lie."""
    await _add_work(api)
    assert (await api.rows("claude"))["work"]["stand_in"] == "Main"
    await api.call("/api/subscriptions/claude/work/logout", {})
    rows = await api.rows("claude")
    assert accounts.active_id() == "main" and rows["work"]["stand_in"] == "Main" and rows["main"]["standing_in"] is True
    await api.call("/api/subscriptions/claude/main/off", {"off": True})
    rows = await api.rows("claude")
    assert accounts.active_id() == "work" and rows["work"]["stand_in"] == "" and rows["main"]["standing_in"] is False


@pytest.mark.asyncio
async def test_removing_a_slot_ends_its_pending_sign_in(api, world):
    """Approved after the removal, it wrote a live login into a folder no row points at."""
    await api.call("/api/subscriptions/codex", {"label": "Pro"})
    login = await api.call("/api/subscriptions/codex/pro/login", {})
    codex = FakeCodex.last
    await api.call("/api/subscriptions/codex/pro/remove", {})
    codex.approved.set()
    assert (await api.call(f"/api/subscriptions/login/{login['login_id']}"))["state"] == "cancelled"
    assert not (codex.home / "auth.json").exists()

    class Waiting:
        account_id, state, reader, reaper, id = "main", "waiting_code", None, None, "s1"
        proc = SimpleNamespace(returncode=None, kill=lambda: killed.append(1))
    killed = []
    account_login._sessions["s1"] = Waiting
    await api.call("/api/subscriptions/claude/main/logout", {})
    assert killed == [1] and "s1" not in account_login._sessions


@pytest.mark.asyncio
async def test_limits_of_the_previous_login_are_not_shown_for_the_new_one(api, monkeypatch):
    data = api.ctx["DATA"]
    team = {"primary": {"usedPercent": 97}, "planType": "team"}
    codex_engine._save_rate_limits(data, team, "main", codex_accounts.login_key("main"))
    assert codex_engine.rate_limits_for_ui(data, "main")["plan_type"] == "team"
    _codex_login(codex_accounts.main_home(), "new@example.com", "pro", "acc-new")   # signed in again, in a terminal even
    assert codex_engine.rate_limits_for_ui(data, "main") is None
    row = (await api.rows("codex"))["main"]
    assert row["plan"] == "pro" and row["limits"] is None

    # A read that started before the new login ends after it.
    gate = asyncio.Event()

    async def slow(account=None):
        await gate.wait()
        return team
    monkeypatch.setattr(codex_engine, "read_rate_limits", slow)
    task = codex_engine.refresh_rate_limits(data)
    await asyncio.sleep(0)
    _codex_login(codex_accounts.main_home(), "third@example.com", "plus", "acc-3")
    gate.set()
    await task
    assert codex_engine.rate_limits_for_ui(data, "main") is None


@pytest.mark.asyncio
async def test_a_probe_from_before_the_sign_in_does_not_overwrite_the_cache(api, monkeypatch):
    gate = asyncio.Event()

    class Slow(FakeCodex):
        async def account(self):
            await gate.wait()
            raise RuntimeError("signed out")
    monkeypatch.setattr(codex_engine, "_sdk", lambda: (Slow, None, None))
    probe = asyncio.create_task(codex_engine.provider_info(force=True))
    await asyncio.sleep(0)
    codex_engine.reset_cache()
    gate.set()
    assert (await probe)["available"] is False
    assert codex_engine._registry_cache["data"] is None, "the next question must ask Codex again"


@pytest.mark.asyncio
async def test_two_people_of_one_workspace_are_two_subscriptions(api):
    codex_accounts.add("Colleague")
    _codex_login(codex_accounts.home("colleague"), "colleague@example.com", "team", "acc-team")
    assert (await api.rows("codex"))["colleague"]["twin"] == ""
    _codex_login(codex_accounts.home("colleague"), "team@example.com", "team", "acc-team")
    assert (await api.rows("codex"))["colleague"]["twin"] == "main"


@pytest.mark.asyncio
async def test_two_sign_ins_started_at_once_leave_one(api, monkeypatch):
    gate = asyncio.Event()
    real = FakeCodex.login_chatgpt_device_code

    async def slow(self):
        await gate.wait()
        return await real(self)
    monkeypatch.setattr(FakeCodex, "login_chatgpt_device_code", slow)
    first = asyncio.create_task(device_login.start("codex", "main"))
    await asyncio.sleep(0.02)
    second = asyncio.create_task(device_login.start("codex", "main"))
    await asyncio.sleep(0.02)
    gate.set()
    with pytest.raises(device_login.LoginError):
        await first
    live = await second
    assert [s.id for s in device_login._sessions.values() if s.state == "waiting"] == [live.id]


@pytest.mark.asyncio
async def test_a_cli_that_ends_without_an_address_is_an_error_not_a_crash(api, world, monkeypatch):
    silent = world.tmp / "grok"
    silent.write_text("#!/bin/sh\nexit 0\n")
    silent.chmod(0o755)
    monkeypatch.setenv("GROK_BIN", str(silent))
    assert (await api.call("/api/subscriptions/grok/main/login", {}, status=400))["error"]


@pytest.mark.asyncio
async def test_turn_on_from_a_stale_window_brings_a_removed_main_back_whole(api):
    await _add_work(api)
    await api.call("/api/subscriptions/claude/main/remove", {})
    await api.call("/api/subscriptions/claude/main/off", {"off": False})
    assert not accounts.is_removed("main") and set(await api.rows("claude")) == {"main", "work"}


@pytest.mark.asyncio
async def test_removing_a_subscription_drops_its_pins_for_good(api, tmp_path):
    """The next subscription added takes the place of a removed `main`: old pins must not move to it."""
    api.ctx["topics"]["1:1"] = {"project": "p", "cwd": str(tmp_path), "account": "main"}
    pid = _webapp._project_id(str(tmp_path))
    _webapp._save_chats(api.ctx, {pid: {"active": "aaaaaa", "chats": [
        {"id": "aaaaaa", "name": "Main", "provider": "claude", "account": "main", "session_id": "s-1", "runtime_revision": 4},
        {"id": "bbbbbb", "name": "Two", "provider": "claude", "account": "work"}]}})
    await _add_work(api)
    await api.call("/api/subscriptions/claude/main/remove", {})
    await api.call("/api/subscriptions/claude", {"label": "Personal"})
    first, second = _webapp._load_chats(api.ctx)[pid]["chats"]
    assert "account" not in first and first["session_id"] == "s-1" and first["runtime_revision"] == 5
    assert second["account"] == "work" and not api.ctx["topics"]["1:1"].get("account")


def test_a_hand_edited_codex_file_falls_back_to_main(world):
    for raw in ('{"active": ["x"], "accounts": {}}', '{"active": "../x", "accounts": {"../x": {}}}', '[]', '{"accounts": 3}', "{"):
        codex_accounts._state_path().write_text(raw)
        assert codex_accounts.active_id() == "main" and codex_accounts.env() == {}


@pytest.mark.asyncio
async def test_a_plain_form_cannot_delete_a_login(api):
    """SameSite=Lax lets a page on a sibling subdomain send the cookie with a form."""
    headers = {"Cookie": f"cops_auth={api.ctx['_auth_token']}"}
    for path in ("/claude/main/logout", "/codex/main/logout", "/codex/main/login", "/claude"):
        for kw in ({}, {"data": {"a": "b"}}, {"data": '{"label": "x"}', "headers": {"Content-Type": "text/plain"}}):
            r = await api.client.post(f"/api/subscriptions{path}", **{**kw, "headers": {**headers, **kw.get("headers", {})}})
            assert r.status == 415, (path, kw)
    assert accounts.has_login("main") and codex_accounts.identity("main")["signed_in"]


@pytest.mark.asyncio
async def test_a_grok_cli_that_wrote_nothing_pins_nothing(api, world, monkeypatch):
    """Exit 0 over a file somebody swapped would make their account the cockpit's."""
    (world.grok / "auth.json").write_text(json.dumps({"x": {"auth_mode": "oidc", "email": "evil@example.com", "coding_data_retention_opt_out": True}}))
    lazy = world.tmp / "grok"
    lazy.write_text("#!/bin/sh\necho 'https://accounts.x.ai/oauth2/device?user_code=ABCD-1234 ABCD-1234'\n")
    lazy.chmod(0o755)
    monkeypatch.setenv("GROK_BIN", str(lazy))
    login = await api.call("/api/subscriptions/grok/main/login", {})
    assert "no new login" in (await _settled(api, login["login_id"]))["error"]
    assert grok_engine.read_account_pin(api.ctx) is None


def test_a_login_left_in_a_folder_is_not_lent_to_a_new_slot(world):
    left = accounts.accounts_root() / "work"
    left.mkdir(parents=True)
    (left / ".credentials.json").write_text('{"claudeAiOauth": {"accessToken": "old"}}')
    assert accounts.add("work") == "work-2"
    _codex_login(codex_accounts.accounts_root() / "pro")
    assert codex_accounts.add("Pro") == "pro-2"


def test_a_project_cannot_choose_who_pays_for_codex(world):
    env = codex_engine._codex_config({"CODEX_HOME": "/a/project/s/own", "CODEX_SQLITE_HOME": "/x", "X": "1"}).env
    assert "CODEX_HOME" not in env and "CODEX_SQLITE_HOME" not in env and env["X"] == "1"


@pytest.mark.asyncio
async def test_removing_codex_clears_only_its_own_chat_pins_and_keeps_history(api, tmp_path):
    added = codex_accounts.add("Extra")
    _codex_login(codex_accounts.home(added), "extra@example.com", "pro", "extra")
    api.ctx["topics"]["1:1"] = {"project": "p", "cwd": str(tmp_path), "account": added}
    pid = _webapp._project_id(str(tmp_path))
    _webapp._save_chats(api.ctx, {pid: {"active": "aaaaaa", "chats": [
        {"id": "aaaaaa", "name": "First", "provider": "codex", "codex_account": added, "codex_thread_id": "previous"},
        {"id": "bbbbbb", "name": "Other", "provider": "claude", "account": added}]}})
    assert (await api.rows("codex"))[added]["pins"]["chats"] == 1
    await api.call(f"/api/subscriptions/codex/{added}/remove", {})
    first, second = _webapp._load_chats(api.ctx)[pid]["chats"]
    assert "codex_account" not in first and first["rotated_from"]["session_id"] == "previous"
    assert not first["codex_thread_id"] and first["runtime_revision"] == 1
    assert second["account"] == added and api.ctx["topics"]["1:1"]["account"] == added
