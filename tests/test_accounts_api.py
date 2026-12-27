"""HTTP surface of the multi-subscription switch.

The endpoint-level invariants:
- /api/usage keeps its exact old shape on a single-account install (no `accounts` block).
- Switching invalidates the usage cache, so the badge can never show the previous
  subscription's percentages after a move.
- An unusable account is refused with a reason instead of being silently activated.
- A non-active account's limits are read from ITS credentials file, never the main one's.
"""
import json
import sys
from pathlib import Path

import pytest
from aiohttp import web

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import webapp as _webapp
import accounts as _accounts
from webapp import _derive_token


@pytest.fixture
def acct_env(tmp_path, monkeypatch):
    """Isolated DATA + accounts root + a fake ~/.claude holding the main credentials."""
    data = tmp_path / "data"
    data.mkdir()
    root = tmp_path / "accts"
    root.mkdir()
    home = tmp_path / "home"
    main_cfg = home / ".claude"
    (main_cfg / "projects").mkdir(parents=True)
    (main_cfg / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "tok-main", "subscriptionType": "max"}}))

    monkeypatch.setenv("_CARDLOOP_DATA_DIR", str(data))
    monkeypatch.setenv("CLAUDE_ACCOUNTS_DIR", str(root))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(main_cfg))
    monkeypatch.delenv("CLAUDE_CREDENTIALS_PATH", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    # Never let a test touch the real usage endpoint or leak cache between tests.
    _webapp._usage_cache.update({"data": None, "ts": 0.0, "account": _accounts.MAIN_ID})
    _webapp._usage_cache_others.clear()
    yield tmp_path
    _webapp._usage_cache.update({"data": None, "ts": 0.0, "account": _accounts.MAIN_ID})
    _webapp._usage_cache_others.clear()


@pytest.fixture
def app(tmp_path, acct_env):
    ctx = {
        "topics": {}, "sessions": {}, "running": {}, "password": "testpass",
        "DATA": tmp_path / "data", "HERE": ROOT, "rate_limits": {},
        "save_sessions": lambda: None, "save_topics": lambda: None,
        "run_engine": None, "ptb_app": None,
    }
    ctx["_auth_token"] = _derive_token("testpass")
    application = web.Application(middlewares=[_webapp.auth_middleware])
    application["ctx"] = ctx
    application.router.add_get("/api/usage", _webapp.api_usage)
    application.router.add_get("/api/accounts", _webapp.api_accounts)
    application.router.add_post("/api/accounts", _webapp.api_accounts_create)
    application.router.add_post("/api/accounts/active", _webapp.api_accounts_activate)
    application.router.add_post("/api/accounts/off", _webapp.api_accounts_off)
    application.router.add_post("/api/accounts/remove", _webapp.api_accounts_remove)
    application.router.add_get("/api/projects/{id}/chats", _webapp.api_project_chats_list)
    return application


def _hdr(app):
    return {"Cookie": f"cops_auth={app['ctx']['_auth_token']}"}


def _login(aid, token="tok-second"):
    cdir = _accounts.accounts_root() / aid
    (cdir / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": token, "subscriptionType": "max"}}))


async def test_single_account_usage_payload_is_unchanged(aiohttp_client, app, monkeypatch):
    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", lambda *a, **k: _noop())
    client = await aiohttp_client(app)
    body = await (await client.get("/api/usage", headers=_hdr(app))).json()
    assert body["accounts"] is None          # nothing extra registered
    assert body["account"] == "main"
    assert "limits" in body and "codex" in body


async def _noop():
    return None


async def test_create_then_activate_flow(aiohttp_client, app, monkeypatch):
    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", lambda *a, **k: _noop())
    client = await aiohttp_client(app)

    r = await client.post("/api/accounts", json={"id": "work", "label": "Work"}, headers=_hdr(app))
    created = await r.json()
    assert r.status == 200 and created["ok"]
    assert "projects" in created["linked"]          # history stays shared
    assert created["account"]["ok"] is False        # not logged in yet

    # Activating before login must be refused, with a reason the UI can show.
    r = await client.post("/api/accounts/active", json={"id": "work"}, headers=_hdr(app))
    assert r.status == 400
    assert "not logged in" in (await r.json())["error"]
    assert _accounts.active_id() == "main"

    _login("work")
    r = await client.post("/api/accounts/active", json={"id": "work"}, headers=_hdr(app))
    assert r.status == 200 and (await r.json())["active"] == "work"
    assert _accounts.active_id() == "work"
    assert _accounts.env_overrides()["CLAUDE_CONFIG_DIR"].endswith("/work")


async def test_switch_invalidates_the_usage_cache(aiohttp_client, app, monkeypatch):
    """After a switch the badge must not keep showing the old subscription's numbers."""
    seen: list = []

    async def fake_fetch(creds_path=None):
        seen.append(creds_path)
        pct = 90 if creds_path and creds_path.endswith("home/.claude/.credentials.json") else 10
        return {"five_hour": {"utilization": pct, "resets_at": None}}

    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", fake_fetch)
    client = await aiohttp_client(app)

    body = await (await client.get("/api/usage", headers=_hdr(app))).json()
    assert body["limits"]["five_hour"]["utilization"] == pytest.approx(0.9)

    await client.post("/api/accounts", json={"id": "work"}, headers=_hdr(app))
    _login("work")
    await client.post("/api/accounts/active", json={"id": "work"}, headers=_hdr(app))

    body = await (await client.get("/api/usage", headers=_hdr(app))).json()
    assert body["account"] == "work"
    assert body["limits"]["five_hour"]["utilization"] == pytest.approx(0.1)   # the OTHER account
    # The active account's own credentials were read (main is also polled, for its row).
    assert any(p.endswith("/work/.credentials.json") for p in seen)


async def test_accounts_block_reports_both_subscriptions(aiohttp_client, app, monkeypatch):
    async def fake_fetch(creds_path=None):
        pct = 12 if creds_path and creds_path.endswith("/work/.credentials.json") else 77
        return {"five_hour": {"utilization": pct, "resets_at": None}}

    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", fake_fetch)
    client = await aiohttp_client(app)
    await client.post("/api/accounts", json={"id": "work", "label": "Work"}, headers=_hdr(app))
    _login("work")

    body = await (await client.get("/api/usage", headers=_hdr(app))).json()
    rows = {a["id"]: a for a in body["accounts"]}
    assert rows["main"]["active"] is True
    assert rows["main"]["limits"]["five_hour"]["utilization"] == pytest.approx(0.77)
    # The inactive account is polled with its OWN credentials.
    assert rows["work"]["limits"]["five_hour"]["utilization"] == pytest.approx(0.12)


async def test_inactive_account_with_stale_token_shows_no_numbers(aiohttp_client, app, monkeypatch):
    """A sleeping account's token expires — showing nothing beats inventing a 0%."""
    async def fake_fetch(creds_path=None):
        if creds_path and creds_path.endswith("/work/.credentials.json"):
            return None                       # 401 from the usage endpoint
        return {"five_hour": {"utilization": 50, "resets_at": None}}

    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", fake_fetch)
    client = await aiohttp_client(app)
    await client.post("/api/accounts", json={"id": "work"}, headers=_hdr(app))
    _login("work")

    body = await (await client.get("/api/usage", headers=_hdr(app))).json()
    rows = {a["id"]: a for a in body["accounts"]}
    assert rows["work"]["ok"] is True          # usable for runs…
    assert rows["work"]["limits"] is None      # …but its quota is simply unknown
    assert rows["work"]["limits_ts"] is None


async def test_remove_account_returns_to_main(aiohttp_client, app, monkeypatch):
    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", lambda *a, **k: _noop())
    client = await aiohttp_client(app)
    await client.post("/api/accounts", json={"id": "work"}, headers=_hdr(app))
    _login("work")
    await client.post("/api/accounts/active", json={"id": "work"}, headers=_hdr(app))

    r = await client.post("/api/accounts/remove", json={"id": "work"}, headers=_hdr(app))
    assert r.status == 200 and (await r.json())["active"] == "main"
    assert _accounts.env_overrides() == {}


async def test_accounts_requires_auth(aiohttp_client, app):
    client = await aiohttp_client(app)
    assert (await client.get("/api/accounts")).status in (401, 403)
    assert (await client.post("/api/accounts/active", json={"id": "work"})).status in (401, 403)


# ── per-project pinning over HTTP ───────────────────────────────────────────────────────────

async def test_project_settings_reject_unknown_account(aiohttp_client, tmp_path, acct_env, monkeypatch):
    """Pinning a project to an account that cannot run must fail loudly, not silently."""
    ctx = {
        "topics": {"1:1": {"project": "proj", "cwd": str(tmp_path / "proj"), "model": "sonnet"}},
        "sessions": {}, "running": {}, "password": "testpass",
        "DATA": tmp_path / "data", "HERE": ROOT, "rate_limits": {},
        "save_sessions": lambda: None, "save_topics": lambda: None,
        "run_engine": None, "ptb_app": None,
    }
    (tmp_path / "proj").mkdir()
    ctx["_auth_token"] = _derive_token("testpass")
    application = web.Application(middlewares=[_webapp.auth_middleware])
    application["ctx"] = ctx
    application.router.add_get("/api/projects/{id}/settings", _webapp.api_project_settings_get)
    application.router.add_post("/api/projects/{id}/settings", _webapp.api_project_settings_post)
    client = await aiohttp_client(application)
    hdr = {"Cookie": f"cops_auth={ctx['_auth_token']}"}

    r = await client.post("/api/projects/proj/settings", json={"account": "ghost"}, headers=hdr)
    assert r.status == 400 and "not registered" in (await r.json())["error"]

    # main is always valid; storing it pins the project even if the global switch moves.
    r = await client.post("/api/projects/proj/settings", json={"account": "main"}, headers=hdr)
    assert r.status == 200 and (await r.json())["settings"]["account"] == "main"
    assert ctx["topics"]["1:1"]["account"] == "main"

    # Empty string clears the pin back to "inherit global".
    r = await client.post("/api/projects/proj/settings", json={"account": ""}, headers=hdr)
    assert r.status == 200 and (await r.json())["settings"]["account"] is None
    assert "account" not in ctx["topics"]["1:1"]


async def _work_on_mains_login(client, app, slots=("work",)):
    for aid in slots:
        await client.post("/api/accounts", json={"id": aid}, headers=_hdr(app))
        _login(aid)
    for aid in ("main", *slots):
        path = Path(_accounts.creds_path(aid))
        creds = json.loads(path.read_text())
        creds["claudeAiOauth"].update(accountUuid="p1", organizationUuid="o1")
        path.write_text(json.dumps(creds))


async def test_a_slot_on_mains_login_is_marked_in_the_payload(aiohttp_client, app, monkeypatch):
    """Two rows with one number must say they are one subscription."""
    async def fake_fetch(creds_path=None):
        return {"seven_day": {"utilization": 83, "resets_at": None}}

    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", fake_fetch)
    client = await aiohttp_client(app)
    await _work_on_mains_login(client, app)
    body = await (await client.get("/api/usage", headers=_hdr(app))).json()
    assert {a["id"]: a["same_login_as"] for a in body["accounts"]} == {"main": "", "work": "main"}


async def test_slots_on_one_login_share_the_reading_that_worked(aiohttp_client, app, monkeypatch):
    """Everything runs on work, so main's token lapses. The menu prints the shared number on main's
    row only: without the live reading there it would print none at all."""
    async def fake_fetch(creds_path=None):
        if creds_path and creds_path.endswith("/work/.credentials.json"):
            return {"seven_day": {"utilization": 83, "resets_at": None}}
        return None                                     # main: 401

    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", fake_fetch)
    client = await aiohttp_client(app)
    await _work_on_mains_login(client, app)
    await client.post("/api/accounts/active", json={"id": "work"}, headers=_hdr(app))
    body = await (await client.get("/api/usage", headers=_hdr(app))).json()
    rows = {a["id"]: a for a in body["accounts"]}
    assert rows["main"]["limits"]["seven_day"]["utilization"] == pytest.approx(0.83)
    assert rows["main"]["limits_ts"] == rows["work"]["limits_ts"]


async def test_every_slot_on_one_login_gets_the_reading_that_worked(aiohttp_client, app, monkeypatch):
    async def fake_fetch(creds_path=None):
        if creds_path and creds_path.endswith("/zeta/.credentials.json"):
            return {"seven_day": {"utilization": 83, "resets_at": None}}
        return None

    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", fake_fetch)
    client = await aiohttp_client(app)
    await _work_on_mains_login(client, app, slots=("alpha", "zeta"))
    body = await (await client.get("/api/usage", headers=_hdr(app))).json()
    assert {a["id"]: a["limits"]["seven_day"]["utilization"] for a in body["accounts"]} == {
        "main": 0.83, "alpha": 0.83, "zeta": 0.83}


async def test_an_old_reading_never_hides_that_the_running_slot_is_cut_off(aiohttp_client, app, monkeypatch):
    """The usage endpoint answers 429 for both slots; the CLI just reported the week as spent. The
    other slot's two-day-old 20 % must not win over that."""
    import time
    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", lambda *a, **k: _noop())
    now, old = time.time(), time.time() - 48 * 3600
    app["ctx"]["rate_limits"] = {"seven_day": {"status": "rejected", "utilization": 1.0, "resets_at": None, "ts": now}}
    client = await aiohttp_client(app)
    await _work_on_mains_login(client, app)
    await client.post("/api/accounts/active", json={"id": "work"}, headers=_hdr(app))
    _webapp._usage_cache_others["main"] = {"ts": old, "checked": now, "limits": {
        "seven_day": {"status": "allowed", "utilization": 0.2, "resets_at": None, "ts": old}}}
    body = await (await client.get("/api/usage", headers=_hdr(app))).json()
    assert [a["limits"]["seven_day"]["utilization"] for a in body["accounts"]] == [1.0, 1.0]


async def test_a_reading_that_was_on_its_way_during_a_sign_in_is_asked_again(aiohttp_client, app, monkeypatch):
    """The answer to the old token arrives after the slot changed hands: it is the old subscription's."""
    creds = Path(_accounts.creds_path("main"))

    async def usage(req):
        token = req.headers["Authorization"].removeprefix("Bearer ")
        if token == "tok-main":
            creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok-new"}}))   # signed in meanwhile
        return web.json_response({"seven_day": {"utilization": 83 if token == "tok-main" else 23}})
    upstream = web.Application()
    upstream.router.add_get("/usage", usage)
    server = (await aiohttp_client(upstream)).server
    monkeypatch.setattr(_webapp, "_OAUTH_USAGE_URL", str(server.make_url("/usage")))
    assert (await _webapp._fetch_oauth_usage(str(creds)))["seven_day"]["utilization"] == 23


@pytest.mark.parametrize("active", ["main", "work"])
async def test_a_new_login_drops_the_previous_subscriptions_numbers(aiohttp_client, app, monkeypatch, active):
    """The slot was signed in to another subscription; its cached percentages belong to the old one."""
    pct = {"value": 83}

    async def fake_fetch(creds_path=None):
        return {"seven_day": {"utilization": pct["value"], "resets_at": None}}

    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", fake_fetch)
    client = await aiohttp_client(app)
    await client.post("/api/accounts", json={"id": "work"}, headers=_hdr(app))
    _login("work")
    await client.post("/api/accounts/active", json={"id": active}, headers=_hdr(app))
    await client.get("/api/usage", headers=_hdr(app))
    pct["value"] = 23
    await _webapp._evict_after_login("work", app["ctx"])
    body = await (await client.get("/api/usage", headers=_hdr(app))).json()
    work = next(a for a in body["accounts"] if a["id"] == "work")
    assert work["limits"]["seven_day"]["utilization"] == pytest.approx(0.23)


# ── Codex limits ride in the same payload ───────────────────────────────────────────────────

def _codex_snapshot(used):
    return {"planType": "team", "ordinaryUsageAllowed": True,
            "primary": {"usedPercent": used, "resetsAt": 4_102_444_800, "windowDurationMins": 300}}


async def _codex_block(client, app):
    return (await (await client.get("/api/usage", headers=_hdr(app))).json())["codex"]


async def test_the_first_codex_reading_is_already_in_the_first_answer(aiohttp_client, app, monkeypatch):
    import codex_engine
    monkeypatch.setenv("CODEX_ENABLED", "true")
    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", lambda *a, **k: _noop())

    async def read():
        return _codex_snapshot(37)
    monkeypatch.setattr(codex_engine, "read_rate_limits", read)
    app["ctx"]["codex_refresh_limits"] = codex_engine.refresh_rate_limits
    client = await aiohttp_client(app)
    block = await _codex_block(client, app)
    assert block["limits"]["primary"]["utilization"] == pytest.approx(0.37)


async def test_a_slow_codex_never_holds_the_claude_numbers(aiohttp_client, app, monkeypatch):
    """With a stored reading the answer goes out at once; the new one is there on the next poll."""
    import asyncio
    import time
    import codex_engine
    monkeypatch.setenv("CODEX_ENABLED", "true")
    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", lambda *a, **k: _noop())
    codex_engine._save_rate_limits(app["ctx"]["DATA"], _codex_snapshot(10))
    release = asyncio.Event()

    async def read():
        await release.wait()
        return _codex_snapshot(55)
    monkeypatch.setattr(codex_engine, "read_rate_limits", read)
    app["ctx"]["codex_refresh_limits"] = codex_engine.refresh_rate_limits
    client = await aiohttp_client(app)
    t0 = time.monotonic()
    block = await _codex_block(client, app)
    assert time.monotonic() - t0 < 1.0 and block["limits"]["primary"]["utilization"] == pytest.approx(0.10)
    release.set()
    await codex_engine._limits_state["task"]
    assert (await _codex_block(client, app))["limits"]["primary"]["utilization"] == pytest.approx(0.55)


async def test_a_disabled_codex_is_never_started(aiohttp_client, app, monkeypatch):
    monkeypatch.setenv("CODEX_ENABLED", "false")
    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", lambda *a, **k: _noop())

    def boom(*_a, **_k):
        raise AssertionError("a disabled provider must not be asked")
    app["ctx"]["codex_refresh_limits"] = boom
    client = await aiohttp_client(app)
    assert await _codex_block(client, app) is None


# ── turning a subscription off ─────────────────────────────────────────────────────────────

async def _main_and_work(client, app, monkeypatch, tmp_path):
    """`work` is the default; one project and one of its two chats are pinned to `main`."""
    async def _fake(creds_path=None):
        return {"limits": [{"kind": "session", "percent": 5, "severity": "normal", "resets_at": "2026-08-21T14:10:00Z"}]}
    monkeypatch.setattr(_webapp, "_fetch_oauth_usage", _fake)
    await client.post("/api/accounts", json={"id": "work"}, headers=_hdr(app))
    _login("work")
    assert (await client.post("/api/accounts/active", json={"id": "work"}, headers=_hdr(app))).status == 200
    app["ctx"]["topics"]["1:1"] = {"project": "p", "cwd": str(tmp_path), "account": "main"}
    pid = _webapp._project_id(str(tmp_path))
    _webapp._save_chats(app["ctx"], {
        pid: {"active": "aaaaaa", "chats": [{"id": "aaaaaa", "name": "Main", "provider": "claude", "account": "main"},
                                            {"id": "bbbbbb", "name": "Two", "provider": "claude"}]},
        "deleted-project": {"active": "cccccc", "chats": [{"id": "cccccc", "name": "x", "account": "main"}]},
    })
    return pid


async def _turn(client, app, aid, off):
    return await client.post("/api/accounts/off", json={"id": aid, "off": off}, headers=_hdr(app))


@pytest.mark.asyncio
async def test_turning_a_subscription_off_and_on(aiohttp_client, app, monkeypatch, tmp_path):
    client = await aiohttp_client(app)
    pid = await _main_and_work(client, app, monkeypatch, tmp_path)
    chats_file = _webapp._chats_path(app["ctx"])
    before = chats_file.read_text()

    async def chat_accounts():
        r = await client.get(f"/api/projects/{pid}/chats", headers=_hdr(app))
        return [c.get("account") for c in (await r.json())["chats"]]

    assert await chat_accounts() == ["main", None]
    r = await _turn(client, app, "main", True)
    body = await r.json()
    assert r.status == 200 and body["active"] == "work"
    assert body["pins"] == {"chats": 1, "projects": 1}, "chats of a deleted project are nobody's"

    assert await chat_accounts() == [None, None]
    assert _webapp._find_project_by_id(app["ctx"], pid)["account"] is None
    usage = await (await client.get("/api/usage", headers=_hdr(app))).json()
    assert usage["account"] == "work" and usage["accounts"] is None, "one subscription left: the plain payload"
    rows = {a["id"]: a for a in (await (await client.get("/api/accounts", headers=_hdr(app))).json())["accounts"]}
    assert rows["main"]["off"] is True and rows["main"]["pins"] == {"chats": 1, "projects": 1}
    assert rows["work"]["off"] is False and rows["work"]["pins"] == {"chats": 0, "projects": 0}

    assert (await _turn(client, app, "main", False)).status == 200
    assert await chat_accounts() == ["main", None]
    assert chats_file.read_text() == before, "no chat record is rewritten either way"


@pytest.mark.asyncio
async def test_the_off_switch_refuses_the_default_and_nonsense(aiohttp_client, app, monkeypatch, tmp_path):
    client = await aiohttp_client(app)
    await _main_and_work(client, app, monkeypatch, tmp_path)
    r = await _turn(client, app, "work", True)
    assert r.status == 400 and "default" in (await r.json())["error"]
    for body in ({"id": "ghost", "off": True}, {"id": "main"}, {"id": "main", "off": "yes"}, []):
        r = await client.post("/api/accounts/off", json=body, headers=_hdr(app))
        assert r.status == 400, body
    assert (await client.post("/api/accounts/off", json={"id": "main", "off": True})).status in (401, 403)
    assert _accounts.is_off("main") is False


@pytest.mark.asyncio
async def test_an_off_subscription_is_not_probed(aiohttp_client, app, monkeypatch, tmp_path):
    client = await aiohttp_client(app)
    await _main_and_work(client, app, monkeypatch, tmp_path)
    await _turn(client, app, "main", True)
    asked = []

    async def probe(aid, max_age=90.0):
        asked.append(aid)
    app["ctx"]["account_auth_status"] = probe
    assert (await client.get("/api/accounts", headers=_hdr(app))).status == 200
    assert asked == ["work"]
