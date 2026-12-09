"""
External-key open-or-create (POST /api/projects/open), key binding, user archetypes and the
embed framing header. Everything runs against a tmp HOME, a tmp archetype dir and a tmp dist.
"""
import asyncio
import json
import sys
from pathlib import Path

import pytest
from aiohttp import web

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import webapp as _webapp
from webapp import _derive_token


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(_webapp.Path, "home", staticmethod(lambda: tmp_path))
    arch_dir = tmp_path / "archetypes"
    arch_dir.mkdir()
    monkeypatch.setenv("CARDLOOP_ARCHETYPES_DIR", str(arch_dir))
    monkeypatch.delenv("EMBED_ALLOWED_ORIGINS", raising=False)
    data = tmp_path / "data"
    data.mkdir()
    dist = tmp_path / "app" / "web" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><html><body>app</body></html>")
    (dist / "assets" / "x.js").write_text("console.log(1)")
    ctx = {
        "topics": {}, "sessions": {}, "running": {}, "password": "pw",
        "DATA": data, "HERE": ROOT, "DEFAULT_MODEL": "sonnet",
        "save_sessions": lambda: None, "save_topics": lambda: None,
        "run_engine": None, "ptb_app": None, "GROUP_CHAT_ID": 0, "rate_limits": {},
    }
    ctx["_auth_token"] = _derive_token("pw")

    app = web.Application(middlewares=[_webapp.security_headers_middleware, _webapp.auth_middleware])
    app["ctx"] = ctx
    app.router.add_post("/api/projects/new", _webapp.api_new_project)
    app.router.add_post("/api/projects/open", _webapp.api_open_project)
    app.router.add_post("/api/projects/{id}/ext-key", _webapp.api_project_ext_key)
    app.router.add_get("/api/archetypes", _webapp.api_archetypes)
    app.router.add_get("/api/health", _webapp.api_health)
    return app, ctx, tmp_path, arch_dir, dist


def H(ctx):
    return {"Cookie": f"cops_auth={ctx['_auth_token']}"}


def make_arch(arch_dir, name="client-chat", meta=None, claude="# {{name}} / {{slug}} / {{ext_key}} / {{ext_id}} / {{type}}",
              extra=None):
    d = arch_dir / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "archetype.json").write_text(json.dumps(meta if meta is not None else {"base": "content"}))
    (d / "CLAUDE.md.tpl").write_text(claude)
    for fn, text in (extra or {}).items():
        (d / fn).write_text(text)
    return d


async def post_open(client, ctx, **body):
    return await client.post("/api/projects/open", json=body, headers=H(ctx))


# ───────────────────────────── open / create ─────────────────────────────

async def test_requires_login(aiohttp_client, world):
    app, ctx, *_ = world
    c = await aiohttp_client(app)
    r = await c.post("/api/projects/open", json={"key": "crm:1"})
    assert r.status == 401
    assert (await c.get("/api/archetypes")).status == 401
    assert (await c.post("/api/projects/x/ext-key", json={"key": "a"})).status == 401


async def test_create_then_repeat_returns_same_project(aiohttp_client, world):
    app, ctx, tmp, *_ = world
    c = await aiohttp_client(app)
    r = await post_open(c, ctx, key="crm-firm:12", slug="acme corp", name="Acme Corp")
    assert r.status == 200
    a = await r.json()
    assert a["created"] is True and a["id"] == "acme-corp" and a["name"] == "Acme Corp"
    assert a["group"] is None and a["session_key"] == "acme-corp"
    cwd = Path(a["cwd"])
    assert cwd == tmp / "projects" / "acme-corp" and (cwd / "CLAUDE.md").is_file()
    entry = ctx["topics"]["acme-corp"]
    assert entry["ext_key"] == "crm-firm:12" and entry["type"] == "software" and "archetype" not in entry
    # the repeat touches nothing and returns the same project
    before = sorted(p.name for p in (tmp / "projects").iterdir())
    r2 = await post_open(c, ctx, key="crm-firm:12", slug="other", name="Other")
    b = await r2.json()
    assert b == {"id": "acme-corp", "cwd": a["cwd"], "name": "Acme Corp", "session_key": "acme-corp", "created": False}
    assert sorted(p.name for p in (tmp / "projects").iterdir()) == before


async def test_create_false_is_404_and_creates_nothing(aiohttp_client, world):
    app, ctx, tmp, *_ = world
    c = await aiohttp_client(app)
    r = await post_open(c, ctx, key="crm-firm:99", create=False)
    assert r.status == 404
    assert not (tmp / "projects").exists() or not list((tmp / "projects").iterdir())
    assert ctx["topics"] == {}


@pytest.mark.parametrize("key", ["", "a b", "a/b", "x" * 81, "é", None, 5])
async def test_bad_key_is_400(aiohttp_client, world, key):
    app, ctx, *_ = world
    c = await aiohttp_client(app)
    assert (await post_open(c, ctx, key=key)).status == 400


async def test_taken_folder_is_never_adopted_uses_key_tail(aiohttp_client, world):
    app, ctx, tmp, *_ = world
    (tmp / "projects" / "acme").mkdir(parents=True)
    (tmp / "projects" / "acme" / "mine.txt").write_text("keep")
    c = await aiohttp_client(app)
    r = await post_open(c, ctx, key="crm-firm:12", slug="acme")
    a = await r.json()
    assert r.status == 200 and a["id"] == "acme-12"
    assert list((tmp / "projects" / "acme").iterdir()) == [tmp / "projects" / "acme" / "mine.txt"]
    # deterministic: the same call again is the same project, not a new suffix
    a2 = await (await post_open(c, ctx, key="crm-firm:12", slug="acme")).json()
    assert a2["id"] == "acme-12" and a2["created"] is False


async def test_both_names_taken_is_409(aiohttp_client, world):
    app, ctx, tmp, *_ = world
    (tmp / "projects" / "acme").mkdir(parents=True)
    (tmp / "projects" / "acme-12").mkdir()
    c = await aiohttp_client(app)
    r = await post_open(c, ctx, key="crm-firm:12", slug="acme")
    assert r.status == 409 and "taken" in (await r.json())["error"]
    assert ctx["topics"] == {}


async def test_two_concurrent_calls_make_one_project(aiohttp_client, world):
    app, ctx, tmp, *_ = world
    c = await aiohttp_client(app)
    rs = await asyncio.gather(*[post_open(c, ctx, key="crm-firm:7", slug="dup") for _ in range(4)])
    bodies = [await r.json() for r in rs]
    assert all(r.status == 200 for r in rs)
    assert sorted(b["created"] for b in bodies) == [False, False, False, True]
    assert {b["id"] for b in bodies} == {"dup"}
    assert [p.name for p in (tmp / "projects").iterdir()] == ["dup"]
    assert len(ctx["topics"]) == 1


async def test_archived_binding_is_409(aiohttp_client, world):
    app, ctx, tmp, *_ = world
    c = await aiohttp_client(app)
    await post_open(c, ctx, key="k:1", slug="arch-me")
    (ctx["DATA"] / "archived.json").write_text(json.dumps(["arch-me"]))
    r = await post_open(c, ctx, key="k:1")
    assert r.status == 409 and "archived" in (await r.json())["error"]


# ───────────────────────────── binding an existing project ─────────────────────────────

async def test_bind_conflict_and_unbind(aiohttp_client, world):
    app, ctx, tmp, *_ = world
    c = await aiohttp_client(app)
    await post_open(c, ctx, key="k:1", slug="one-proj")
    await post_open(c, ctx, key="k:2", slug="two-proj")
    # an existing project that has no key yet
    legacy = tmp / "projects" / "legacy"
    legacy.mkdir()
    ctx["topics"]["legacy"] = {"project": "Legacy", "cwd": str(legacy), "model": "sonnet"}
    ctx["topics"]["legacy-dup"] = {"project": "Legacy", "cwd": str(legacy), "model": "sonnet"}

    r = await c.post("/api/projects/legacy/ext-key", json={"key": "k:3"}, headers=H(ctx))
    assert r.status == 200 and (await r.json())["ext_key"] == "k:3"
    assert ctx["topics"]["legacy"]["ext_key"] == "k:3" and ctx["topics"]["legacy-dup"]["ext_key"] == "k:3"
    assert (await (await post_open(c, ctx, key="k:3")).json())["id"] == "legacy"
    # rebinding the same project to the same key is fine; another project's key is a conflict
    assert (await c.post("/api/projects/legacy/ext-key", json={"key": "k:3"}, headers=H(ctx))).status == 200
    r = await c.post("/api/projects/legacy/ext-key", json={"key": "k:1"}, headers=H(ctx))
    assert r.status == 409
    assert ctx["topics"]["legacy"]["ext_key"] == "k:3"
    # unbind
    r = await c.post("/api/projects/legacy/ext-key", json={"key": ""}, headers=H(ctx))
    assert r.status == 200
    assert "ext_key" not in ctx["topics"]["legacy"] and "ext_key" not in ctx["topics"]["legacy-dup"]
    assert (await post_open(c, ctx, key="k:3", create=False)).status == 404
    assert (await c.post("/api/projects/nope/ext-key", json={"key": "k:9"}, headers=H(ctx))).status == 404
    assert (await c.post("/api/projects/legacy/ext-key", json={"key": "bad key"}, headers=H(ctx))).status == 400


# ───────────────────────────── archetypes ─────────────────────────────

async def test_archetype_substitution_group_model_and_no_autostart(aiohttp_client, world, monkeypatch):
    app, ctx, tmp, arch_dir, _ = world
    make_arch(arch_dir, meta={"base": "content", "group": "Clients/Firms", "model": "haiku",
                              "autostart": False, "onboarding": "first.md"},
              claude="# {{name}} | {{slug}} | {{ext_key}} | {{ext_id}} | {{type}} | {{date}}",
              extra={"TASKS.md.tpl": "# Tasks\n\n## Backlog\n- [ ] Call {{name}}\n\n## In Progress\n\n## Review\n\n## Done\n",
                     "first.md": "Hello {{name}}"})
    ctx["run_engine"] = object()  # present, but the archetype must not start it
    started = []

    async def fake_run_card(*a, **k):
        started.append(a)
    monkeypatch.setattr(_webapp, "_run_card", fake_run_card)
    c = await aiohttp_client(app)
    r = await post_open(c, ctx, key="crm-firm:12", archetype="client-chat", slug="acme", name="Acme")
    a = await r.json()
    assert r.status == 200 and a["group"] == "Clients/Firms" and a["created"] is True
    md = (Path(a["cwd"]) / "CLAUDE.md").read_text()
    assert md.startswith("# Acme | acme | crm-firm:12 | 12 | content | 20")
    assert "Call Acme" in (Path(a["cwd"]) / "TASKS.md").read_text()
    assert "In Progress" in (Path(a["cwd"]) / "TASKS.md").read_text()
    assert not (Path(a["cwd"]) / ".gitignore").exists()  # content base
    entry = ctx["topics"]["acme"]
    assert entry["archetype"] == "client-chat" and entry["type"] == "content" and entry["model"] == "haiku"
    assert entry["type"] in _webapp._PROJECT_ARCHETYPES
    await asyncio.sleep(0)
    assert started == [] and ctx["running"] == {}


async def test_archetype_falls_back_to_builtin_templates(aiohttp_client, world):
    app, ctx, tmp, arch_dir, _ = world
    make_arch(arch_dir, meta={"base": "software"})
    c = await aiohttp_client(app)
    a = await (await post_open(c, ctx, key="k:5", archetype="client-chat", slug="soft")).json()
    cwd = Path(a["cwd"])
    assert (cwd / "README.md").is_file() and (cwd / "TASKS.md").is_file() and (cwd / ".gitignore").is_file()
    assert (cwd / "docs" / "agents" / "issue-tracker.md").is_file()
    assert ctx["topics"]["soft"]["model"] == "sonnet"


async def test_archetype_autostart_runs_onboarding(aiohttp_client, world, monkeypatch):
    app, ctx, tmp, arch_dir, _ = world
    make_arch(arch_dir, meta={"base": "content", "autostart": True, "onboarding": "first.md"},
              extra={"first.md": "Welcome {{name}} ({{ext_id}})"})
    ctx["run_engine"] = object()
    calls = []

    async def fake_run_card(ctx_, app_, project, card, session_key, *a, **k):
        calls.append((project["id"], card, session_key))
    monkeypatch.setattr(_webapp, "_run_card", fake_run_card)
    c = await aiohttp_client(app)
    a = await (await post_open(c, ctx, key="crm-firm:12", archetype="client-chat", slug="auto", name="Auto Co")).json()
    await asyncio.sleep(0.05)
    assert len(calls) == 1
    pid, card, sk = calls[0]
    assert pid == "auto" and sk == "auto" and card["text"] == "Welcome Auto Co (12)"
    assert ctx["running"]["auto"] is True
    assert "Initialise project" in (Path(a["cwd"]) / "TASKS.md").read_text()


@pytest.mark.parametrize("name", ["../x", "a/b", "A", "x" * 41, ".hidden", ""])
async def test_archetype_name_cannot_escape(aiohttp_client, world, name):
    app, ctx, tmp, arch_dir, _ = world
    make_arch(arch_dir)
    c = await aiohttp_client(app)
    r = await post_open(c, ctx, key="k:6", archetype=name, slug="esc") if name else None
    if r is not None:
        assert r.status == 400
        assert ctx["topics"] == {} and not (tmp / "projects" / "esc").exists()


async def test_archetype_symlink_out_of_dir_refused(aiohttp_client, world):
    app, ctx, tmp, arch_dir, _ = world
    outside = tmp / "outside"
    outside.mkdir()
    (outside / "archetype.json").write_text('{"base":"content"}')
    (outside / "CLAUDE.md.tpl").write_text("x")
    (arch_dir / "evil").symlink_to(outside)
    c = await aiohttp_client(app)
    r = await post_open(c, ctx, key="k:7", archetype="evil", slug="sym")
    assert r.status == 400 and ctx["topics"] == {}


async def test_unknown_and_broken_archetypes_are_400_and_create_nothing(aiohttp_client, world):
    app, ctx, tmp, arch_dir, _ = world
    c = await aiohttp_client(app)
    r = await post_open(c, ctx, key="k:8", archetype="nope", slug="un")
    assert r.status == 400 and "not found" in (await r.json())["error"]
    make_arch(arch_dir, "badjson")
    (arch_dir / "badjson" / "archetype.json").write_text("{not json")
    make_arch(arch_dir, "badbase", meta={"base": "wizard"})
    make_arch(arch_dir, "badmodel", meta={"base": "content", "model": "gpt"})
    make_arch(arch_dir, "autono", meta={"base": "content", "autostart": True})
    make_arch(arch_dir, "badonb", meta={"base": "content", "onboarding": "../../etc/passwd"})
    d = make_arch(arch_dir, "notpl")
    (d / "CLAUDE.md.tpl").unlink()
    for n in ("badjson", "badbase", "badmodel", "autono", "badonb", "notpl"):
        r = await post_open(c, ctx, key=f"k:{n}", archetype=n, slug="bad")
        assert r.status == 400, n
        assert (await r.json())["error"].startswith(f"archetype {n!r}")
    assert ctx["topics"] == {} and not (tmp / "projects" / "bad").exists()


async def test_list_archetypes(aiohttp_client, world):
    app, ctx, tmp, arch_dir, _ = world
    make_arch(arch_dir, "client-chat", meta={"base": "content", "group": "Clients"})
    make_arch(arch_dir, "broken", meta={"base": "nope"})
    c = await aiohttp_client(app)
    rows = (await (await c.get("/api/archetypes", headers=H(ctx))).json())["archetypes"]
    by = {r["name"]: r for r in rows}
    assert by["client-chat"]["base"] == "content" and by["client-chat"]["group"] == "Clients"
    assert by["broken"]["base"] is None and "error" in by["broken"]


async def test_missing_archetype_dir_lists_empty(aiohttp_client, world, monkeypatch, tmp_path):
    app, ctx, *_ = world
    monkeypatch.setenv("CARDLOOP_ARCHETYPES_DIR", str(tmp_path / "does-not-exist"))
    c = await aiohttp_client(app)
    assert (await (await c.get("/api/archetypes", headers=H(ctx))).json()) == {"archetypes": []}


# ───────────────────────────── api_new_project unchanged ─────────────────────────────

async def test_new_project_still_behaves_as_before(aiohttp_client, world):
    app, ctx, tmp, *_ = world
    c = await aiohttp_client(app)
    r = await c.post("/api/projects/new", json={"intent": "build a python api service"}, headers=H(ctx))
    d = await r.json()
    assert r.status == 200 and d["started"] is False and set(d) == {"id", "cwd", "name", "session_key", "started"}
    entry = ctx["topics"][d["id"]]
    assert entry["type"] == "software" and "ext_key" not in entry and "archetype" not in entry


# ───────────────────────────── embed framing header ─────────────────────────────

@pytest.fixture
def spa_app(world):
    app, ctx, tmp, arch_dir, dist = world
    ctx["HERE"] = tmp / "app"
    app.router.add_get("/{tail:.*}", _webapp.spa_handler)
    return app, ctx


async def test_default_is_deny_everywhere(aiohttp_client, spa_app):
    app, ctx = spa_app
    c = await aiohttp_client(app)
    for url in ("/", "/?embed=1", "/?popout=x&embed=1", "/assets/x.js", "/api/health"):
        r = await c.get(url)
        assert r.headers["X-Frame-Options"] == "DENY", url
        assert "Content-Security-Policy" not in r.headers, url


async def test_embed_document_gets_frame_ancestors_only(aiohttp_client, spa_app, monkeypatch):
    app, ctx = spa_app
    monkeypatch.setenv("EMBED_ALLOWED_ORIGINS", "https://crm.example.com, http://localhost:3000")
    c = await aiohttp_client(app)
    for url in ("/?embed=1", "/?popout=x&embed=1", "/index.html?embed=1", "/some/spa/route?embed=1"):
        r = await c.get(url)
        assert r.status == 200
        assert "X-Frame-Options" not in r.headers, url
        assert r.headers["Content-Security-Policy"] == \
            "frame-ancestors 'self' https://crm.example.com http://localhost:3000", url
    # everything else keeps DENY
    for url in ("/", "/?popout=x", "/?embed=0", "/assets/x.js?embed=1", "/api/health?embed=1"):
        r = await c.get(url)
        assert r.headers["X-Frame-Options"] == "DENY", url
        assert "Content-Security-Policy" not in r.headers, url
    r = await c.post("/api/projects/open?embed=1", json={"key": "k:1"})
    assert r.headers["X-Frame-Options"] == "DENY"


async def test_garbage_origins_are_ignored(aiohttp_client, spa_app, monkeypatch):
    app, ctx = spa_app
    c = await aiohttp_client(app)
    bad = "*, https://*.example.com, https://crm.example.com/path, https://crm.example.com/, ftp://x.com, " \
          "javascript:alert(1), https://a.com;script-src *, 'self', null, https://u:p@x.com"
    monkeypatch.setenv("EMBED_ALLOWED_ORIGINS", bad)
    assert _webapp._embed_allowed_origins() == []
    r = await c.get("/?embed=1")
    assert r.headers["X-Frame-Options"] == "DENY" and "Content-Security-Policy" not in r.headers
    monkeypatch.setenv("EMBED_ALLOWED_ORIGINS", bad + ", https://ok.example.com:8443")
    r = await c.get("/?embed=1")
    assert r.headers["Content-Security-Policy"] == "frame-ancestors 'self' https://ok.example.com:8443"


def test_frame_ancestors_merges_into_existing_csp():
    f = _webapp._with_frame_ancestors
    assert f(None, ["https://a.com"]) == "frame-ancestors 'self' https://a.com"
    assert f("default-src 'self'", ["https://a.com"]) == "default-src 'self'; frame-ancestors 'self' https://a.com"
    assert f("default-src 'self'; frame-ancestors 'none'; img-src *", ["https://a.com"]) == \
        "default-src 'self'; img-src *; frame-ancestors 'self' https://a.com"
