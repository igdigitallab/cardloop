"""
External-key deep link + embedded chat (web/src/lib/extOpen.ts, components/PopoutApp.tsx).

A host page on ANOTHER origin (same site, different port - what a CRM on a sibling subdomain
looks like to the browser) frames `/?open=<key>&archetype=..&embed=1`. Proved here, in a real
browser against a real cockpit:
  - the cockpit allows the frame only because EMBED_ALLOWED_ORIGINS lists the host origin;
  - the first open creates the project from the user archetype, the address is traded for
    ?popout=<id>&embed=1, and a reload does not create a second project;
  - the frame shows ONLY the chat (no sidebar, tabs, divider) and a turn works at 400 px;
  - signed out, the frame shows the sign-in message, and Retry works after signing in elsewhere.

Run with:  venv/bin/python -m pytest tests/e2e -m e2e
"""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from playwright.sync_api import expect

from .conftest import (
    _build_app_copy, _claude_cli_env, _cockpit_process, _free_port, _seed_data, send_chat,
)

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def embed_world(tmp_path_factory):
    app_dir = tmp_path_factory.mktemp("e2e-embed-app")
    _build_app_copy(app_dir)
    fake_home = tmp_path_factory.mktemp("e2e-embed-home")
    arch = tmp_path_factory.mktemp("e2e-embed-arch") / "client-chat"
    arch.mkdir()
    (arch / "archetype.json").write_text(json.dumps({"base": "content", "group": "Clients"}))
    (arch / "CLAUDE.md.tpl").write_text("# {{name}}\n\nExternal id {{ext_id}}\n")
    _seed_data(app_dir, {})

    port, host_port = _free_port(), _free_port()
    password = "e2e-" + os.urandom(8).hex()
    env = dict(os.environ)
    env.update({
        "COPS_NO_DOTENV": "1", "WEB_PORT": str(port), "WEB_PASSWORD": password,
        "E2E_FAKE_ENGINE": "1", "CLAUDE_AUTH_MODE": "subscription", "HOME": str(fake_home),
        "CARDLOOP_ARCHETYPES_DIR": str(arch.parent),
        "EMBED_ALLOWED_ORIGINS": f"http://127.0.0.1:{host_port}",
    })
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("WEB_COOKIE_SALT", None)
    _claude_cli_env(env, fake_home, tmp_path_factory.mktemp("e2e-embed-bin"))
    for k in [k for k in env if k.startswith("GROK_")]:
        env.pop(k)

    base = f"http://127.0.0.1:{port}"
    src = f"{base}/?open=crm-firm%3A12&archetype=client-chat&slug=acme&name=Acme%20Corp&embed=1"
    page_html = (f'<!doctype html><body style="margin:0"><iframe id="f" src="{src}" '
                 f'style="width:400px;height:700px;border:1px solid #888"></iframe></body>').encode()

    class Host(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(page_html)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", host_port), Host)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield from _cockpit_process(app_dir, env, port, {
            "base_url": base, "password": password, "app_dir": app_dir, "home": fake_home,
            "host_url": f"http://127.0.0.1:{host_port}/",
        })
    finally:
        srv.shutdown()


def _sign_in(page, world):
    page.goto(world["base_url"])
    page.fill("#password", world["password"])
    page.click("button.btn-primary[type=submit]")
    page.wait_for_selector(".project-item, .sidebar", timeout=10_000)


def _topics(world):
    return json.loads((world["app_dir"] / "data" / "topics.json").read_text())


def test_framed_open_creates_project_and_chats(embed_world, page):
    w = embed_world
    page.set_default_timeout(15_000)
    page.set_viewport_size({"width": 700, "height": 800})
    _sign_in(page, w)

    page.goto(w["host_url"])
    frame = page.frame_locator("#f")
    # Chat only, under the slim bar: no sidebar, no tabs, no divider.
    frame.locator(".embed-bar-title").wait_for()
    expect(frame.locator(".embed-bar-title")).to_have_text("Acme Corp")
    expect(frame.locator(".embed-bar-link")).to_contain_text("Open in cockpit")
    expect(frame.locator(".sidebar")).to_have_count(0)
    expect(frame.locator("nav.tabs")).to_have_count(0)
    expect(frame.locator(".project-split-divider")).to_have_count(0)
    expect(frame.locator(".chat-textarea")).to_have_count(1)

    # The project exists, bound to the key, made from the archetype; the group was assigned.
    topics = _topics(w)
    keyed = [b for b in topics.values() if b.get("ext_key") == "crm-firm:12"]
    assert len(keyed) == 1 and keyed[0]["archetype"] == "client-chat" and keyed[0]["type"] == "content"
    claude_md = (w["home"] / "projects" / "acme" / "CLAUDE.md").read_text()
    assert claude_md.startswith("# Acme Corp") and "External id 12" in claude_md
    groups = json.loads((w["app_dir"] / "data" / "project_groups.json").read_text()) \
        if (w["app_dir"] / "data" / "project_groups.json").exists() else {}
    assert "Clients" in json.dumps(groups)

    # The address was traded for ?popout=<id>&embed=1 (no second request on reload).
    inner = next(f for f in page.frames if "popout=" in f.url)
    assert "popout=acme" in inner.url and "embed=1" in inner.url and "open=" not in inner.url

    # A turn works in the narrow frame.
    send_chat(frame, "e2e:text")
    frame.locator(".chat-msg-assistant .chat-msg-body:has-text('a scripted e2e reply.')").wait_for()

    # Reload the host page: same project, still exactly one.
    page.goto(w["host_url"])
    frame.locator(".embed-bar-title").wait_for()
    assert len([b for b in _topics(w).values() if b.get("ext_key") == "crm-firm:12"]) == 1


def test_framed_signed_out_shows_message_and_retry_works(embed_world, browser):
    w = embed_world
    ctx = browser.new_context(viewport={"width": 700, "height": 800})
    page = ctx.new_page()
    page.set_default_timeout(15_000)
    try:
        page.goto(w["host_url"])
        frame = page.frame_locator("#f")
        frame.locator(".embed-center").wait_for()
        expect(frame.locator(".embed-center")).to_contain_text("Sign in to the cockpit")
        link = frame.locator(".embed-center a")
        assert link.get_attribute("target") == "_blank"
        expect(frame.locator("#password")).to_have_count(0)

        # Sign in in another tab of the same browser, then Retry in the frame.
        other = ctx.new_page()
        _sign_in(other, w)
        other.close()
        frame.get_by_role("button", name="Retry").click()
        frame.locator(".embed-bar-title").wait_for()
        expect(frame.locator(".chat-textarea")).to_have_count(1)
    finally:
        ctx.close()
