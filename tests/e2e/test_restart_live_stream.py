"""
A cockpit restart while a chat page stays open: replies after the restart must still stream
into that page without a reload.

The live event numbers (`seq`) the page de-duplicates by are allocated in the server's memory,
so a restarted server numbers from zero again while the page still remembers the last number
it applied from the old process. Found 2026-12-13: after `restart-self.sh` the operator saw
only his own messages until he reloaded the page.

This file boots its OWN cockpit (the shared `e2e_server` lives for the whole session and must
not be restarted under other tests), restarts it on the same port and data, and keeps the
browser page open across the restart.

Run with:  venv/bin/python -m pytest tests/e2e -m e2e
"""
import os

import pytest

from .conftest import (VENV_PYTHON, _build_app_copy, _claude_cli_env, _free_port, _seed_data,
                       _stop, _wait_for_health, open_project, send_chat)

pytestmark = pytest.mark.e2e

PROJECT = "e2e-restart"


class _Cockpit:
    def __init__(self, app_dir, env, port):
        self.app_dir, self.env, self.port = app_dir, env, port
        self.base_url = f"http://127.0.0.1:{port}"
        self.proc = self.log_f = None
        self.boots = 0

    def start(self):
        import subprocess
        self.boots += 1
        self.log_f = open(self.app_dir / f"server-{self.boots}.log", "w")
        self.proc = subprocess.Popen([str(VENV_PYTHON), str(self.app_dir / "bot.py")],
                                     cwd=str(self.app_dir), env=self.env,
                                     stdout=self.log_f, stderr=subprocess.STDOUT)
        _wait_for_health(self.base_url)

    def stop(self):
        if self.proc is not None:
            _stop(self.proc, self.log_f)
            self.proc = None


@pytest.fixture(scope="module")
def restartable_cockpit(tmp_path_factory):
    app_dir = tmp_path_factory.mktemp("e2e-restart-app")
    _build_app_copy(app_dir)
    home = tmp_path_factory.mktemp("e2e-restart-home")
    _seed_data(app_dir, {PROJECT: tmp_path_factory.mktemp("e2e-restart-proj")})
    port = _free_port()
    env = dict(os.environ)
    env.update({
        "COPS_NO_DOTENV": "1", "WEB_PORT": str(port), "WEB_PASSWORD": "e2e-" + os.urandom(8).hex(),
        "E2E_FAKE_ENGINE": "1", "CLAUDE_AUTH_MODE": "subscription", "HOME": str(home),
        "FILES_EXTRA_ROOTS": str(tmp_path_factory.mktemp("e2e-restart-scratch")),
    })
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("WEB_COOKIE_SALT", None)
    _claude_cli_env(env, home, tmp_path_factory.mktemp("e2e-restart-bin"))
    for k in [k for k in env if k.startswith("GROK_")]:
        env.pop(k)
    cockpit = _Cockpit(app_dir, env, port)
    cockpit.start()
    try:
        yield cockpit
    finally:
        cockpit.stop()


def _reply(page, text: str, timeout: int):
    page.wait_for_selector(f".chat-msg-assistant .chat-msg-body:has-text('{text}')", timeout=timeout)


def test_replies_after_a_restart_reach_the_open_page_without_a_reload(restartable_cockpit, page):
    cockpit = restartable_cockpit
    page.goto(cockpit.base_url)
    page.fill("#password", cockpit.env["WEB_PASSWORD"])
    page.click("button.btn-primary[type=submit]")
    page.wait_for_selector(".project-item", timeout=10_000)
    open_project(page, PROJECT)

    # A few turns before the restart, so the page's remembered event number is well above
    # what a freshly started server hands out first.
    for i in range(3):
        send_chat(page, f"before restart {i}")
        _reply(page, f"e2e fake ack: before restart {i}", timeout=15_000)

    cockpit.stop()
    cockpit.start()
    page.wait_for_timeout(4_000)          # the page notices the drop and reconnects on its own

    send_chat(page, "after restart")
    # The page is never reloaded: the reply has to arrive through the live stream.
    _reply(page, "e2e fake ack: after restart", timeout=20_000)
