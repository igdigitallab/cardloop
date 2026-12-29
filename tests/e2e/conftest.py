"""
Shared fixtures for the E2E Playwright suite (spec-072).

Boots a REAL cockpit subprocess — its own private copy of the app under a fresh tmp
"data/" dir, a random port, a random password, E2E_FAKE_ENGINE=1 (see
e2e_fake_engine.py) — and drives it with a real (headless) browser via Playwright.
Never touches the prod service or prod data/: the subprocess's HERE/DATA resolve
entirely inside a tmp_path_factory directory (see _build_app_copy for why a plain
symlink would NOT achieve this).

Run only via:  venv/bin/python -m pytest tests/e2e -m e2e   (see CLAUDE.md Operations)
The default `pytest tests/` run excludes this suite (pytest.ini: addopts = -m "not e2e").
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
# Reuse the interpreter that is running pytest right now, rather than assuming
# REPO_ROOT/venv exists: a git worktree checkout (as used by this project's agent
# workflow) shares one venv from the main checkout and does not have its own
# venv/ directory. Whoever invokes `.../venv/bin/python -m pytest ...` already
# picked the right (shared) venv — sys.executable is exactly that interpreter.
VENV_PYTHON = Path(sys.executable)

# One scripted "e2e-<name>" project per scenario keeps each Playwright test's
# transcript pristine — no bubbles bleeding in from another scenario's run.
E2E_PROJECT_IDS = ["e2e-text", "e2e-tool", "e2e-slow", "e2e-busy", "e2e-multiblock",
                   "e2e-plan", "e2e-plan-reload", "e2e-plan-two-devices", "e2e-plan-two-chats", "e2e-plan-choice",
                   "e2e-hold", "e2e-hold-queue",
                   "e2e-popout-a", "e2e-popout-b", "e2e-files", "e2e-mermaid", "e2e-rules"]

# The project-health pill scenarios (test_project_health.py) own one project.
E2E_PROJECT_IDS.append("e2e-health")

# Signing a subscription in from the cockpit (test_account_login.py).
E2E_PROJECT_IDS.append("e2e-acctlogin")

# The agent file-drop + option-picker scenario (test_chat_file_drop.py).
E2E_PROJECT_IDS.append("e2e-filedrop")

# spec-098: deleting a whole session from the session list (test_forget_session.py).
E2E_PROJECT_IDS.append("e2e-forget")

# spec-098 P4: Forget from here on a reply (test_forget_turn.py).
E2E_PROJECT_IDS.append("e2e-forget-turn")

# The bus-lag race scenario (test_bus_lag_no_duplicate.py).
E2E_PROJECT_IDS += ["e2e-buslag", "e2e-buslag-multi", "e2e-buslag-error", "e2e-buslag-toolonly"]

# Scrolling a long session back past the last 100 messages (test_history_scrollback.py).
E2E_PROJECT_IDS.append("e2e-history")

# Scrolling back across a context reset into the session before (test_history_session_reset.py).
E2E_PROJECT_IDS += ["e2e-reset", "e2e-older-session", "e2e-reset-click", "e2e-switch-history"]

# A native compaction in the feed: a divider, not an operator bubble (test_history_compaction.py).
E2E_PROJECT_IDS.append("e2e-compact")

# The reset button of a Claude chat runs /compact in place (test_compact_now.py).
E2E_PROJECT_IDS.append("e2e-compactnow")

# Project tabs mount on first open (test_lazy_project_tabs.py); these get turns sent to them.
E2E_PROJECT_IDS += ["e2e-lazy-probe", "e2e-lazy-busy"]

# Links from a messenger into a project and a past session (test_go_link.py).
E2E_PROJECT_IDS += ["e2e-golink", "e2e-golink-app", "e2e-golink-other"]

# The connection drops mid-turn; the reply still arrives (test_chat_connection_drop.py).
E2E_PROJECT_IDS.append("e2e-netdrop")

# The progress-notes scenario (test_progress_notes.py).
E2E_PROJECT_IDS.append("e2e-notes")

# Text typed before the chat list loads (test_composer_early_typing.py).
E2E_PROJECT_IDS.append("e2e-draft-early")

# A message queued while the answer is still being written (test_queued_bubble.py).
E2E_PROJECT_IDS.append("e2e-queued-bubble")
E2E_PROJECT_IDS += ["e2e-limit", "e2e-limit-asleep"]

# A second chat's message in the queue: Stop, and the strip of the chat on screen (test_stop_button.py).
E2E_PROJECT_IDS += ["e2e-stop-queue", "e2e-other-queue"]


# The session list inside the viewport (test_session_list_fits.py).
E2E_PROJECT_IDS.append("e2e-sesslist")

# Stopping background tasks from the monitors panel (test_monitor_stop.py).
E2E_PROJECT_IDS.append("e2e-monstop")


def _free_port() -> int:
    """Binds to port 0 to let the OS pick a free one, then releases it. Small
    TOCTOU race (another process could grab it before we launch) — acceptable for
    a local test harness; retried implicitly by pytest on the rare flake."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _build_app_copy(dest: Path) -> None:
    """Populates `dest` with a private, runnable copy of the app.

    Every top-level *.py module computes its own module directory via
    Path(__file__).resolve().parent — and .resolve() FOLLOWS symlinks back to the
    real file. So a symlinked bot.py would still compute HERE (and therefore
    DATA = HERE/"data") as the real worktree, defeating the whole point of this
    harness (it must never touch the developer's real data/). Real copies of the
    small .py files are the only way to get an isolated HERE/DATA for a full
    subprocess boot; web/dist and other static asset dirs are only ever joined
    onto an already-resolved HERE (no further .resolve() on them), so symlinking
    those is safe and avoids duplicating the ~5MB frontend bundle per test run.
    """
    dest.mkdir(parents=True, exist_ok=True)
    for py in REPO_ROOT.glob("*.py"):
        shutil.copy2(py, dest / py.name)
    for name in ("templates", "features", "tools", "roles"):
        src = REPO_ROOT / name
        if src.is_dir():
            (dest / name).symlink_to(src, target_is_directory=True)

    dist_src = REPO_ROOT / "web" / "dist"
    if not (dist_src / "index.html").exists():
        pytest.fail(
            f"web/dist is missing or unbuilt at {dist_src} — the e2e harness serves the "
            "built cockpit UI and cannot run without it. Build it first: "
            "(cd web && npm run build), or copy an existing build into web/dist "
            "(it is gitignored, never committed).",
            pytrace=False,
        )
    (dest / "web").mkdir(exist_ok=True)
    (dest / "web" / "dist").symlink_to(dist_src, target_is_directory=True)


def _seed_data(dest: Path, project_cwds: dict, extras: "dict | None" = None) -> None:
    """Writes data/topics.json directly — this (not data/registry.json) is what
    _collect_projects()/api_projects reads to populate the sidebar and resolve a
    project id to a cwd+session_key (see webapp.py:_collect_projects). registry.json
    only matters for free-text alias resolution (resolve_project), which the
    Playwright scenarios below never exercise (they click a project row, they don't
    type its name), so it's intentionally left unwritten here."""
    data_dir = dest / "data"
    data_dir.mkdir(exist_ok=True)
    topics = {
        pid: {"project": pid, "cwd": str(cwd), "model": "sonnet", "git_enabled": False,
              **((extras or {}).get(pid) or {})}
        for pid, cwd in project_cwds.items()
    }
    (data_dir / "topics.json").write_text(json.dumps(topics, indent=2))
    (data_dir / "sessions.json").write_text("{}")


def _claude_cli_env(env: dict, fake_home: Path, bindir: Path) -> None:
    """Point the cockpit's `claude` at tests/fake_claude_cli.py, and its Claude dirs at fake_home.

    account_login asks the CLI whether an account is signed out before every turn; the real
    CLI against an empty fake HOME would say "signed out" and refuse every send in the suite.
    The fake only writes inside FAKE_CLAUDE_CLI_ROOT. CLAUDE_CONFIG_DIR & co. are dropped: an
    agent's shell exports the REAL one, and the cockpit would otherwise treat that live
    subscription as its `main` (it used to read its tokens for the usage badge).
    """
    import stat as _stat
    import sys as _sys

    fake = Path(__file__).resolve().parent.parent / "fake_claude_cli.py"
    wrapper = bindir / "claude"
    wrapper.write_text(f'#!/bin/sh\nexec "{_sys.executable}" "{fake}" "$@"\n')
    wrapper.chmod(wrapper.stat().st_mode | _stat.S_IXUSR)
    for k in ("CLAUDE_CONFIG_DIR", "CLAUDE_ACCOUNTS_DIR", "CLAUDE_CREDENTIALS_PATH",
              "CLAUDE_CODE_OAUTH_TOKEN"):
        env.pop(k, None)
    env["CLAUDE_CLI_PATH"] = str(wrapper)
    env["FAKE_CLAUDE_CLI_ROOT"] = str(fake_home)
    env["FAKE_CLAUDE_EMAIL"] = "e2e-login@example.com"


def _wait_for_health(base_url: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/health", timeout=2) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, ConnectionError, OSError) as exc:
            last_err = exc
        time.sleep(0.2)
    raise RuntimeError(f"e2e cockpit never became healthy at {base_url}: {last_err!r}")


def _cockpit_process(app_dir: Path, env: dict, port: int, info: dict):
    """Starts `bot.py` from `app_dir`, waits for /api/health, yields `info`, then stops it.
    Shared by the plain cockpit (`e2e_server`) and the Grok-enabled one (`e2e_grok_server`)."""
    log_path = app_dir / "server.log"
    log_f = open(log_path, "w")
    proc = subprocess.Popen(
        [str(VENV_PYTHON), str(app_dir / "bot.py")],
        cwd=str(app_dir),
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        _wait_for_health(base_url)
    except Exception:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_f.close()
        log_text = log_path.read_text(errors="replace")
        pytest.fail(f"e2e cockpit failed to start.\n--- server.log ---\n{log_text}", pytrace=False)

    try:
        yield info() if callable(info) else info
    finally:
        _stop(proc, log_f)


def _stop(proc, log_f) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    log_f.close()


@pytest.fixture(scope="session")
def e2e_server(tmp_path_factory):
    """Boots one cockpit subprocess for the whole e2e session. All scenarios share
    it (fast — no per-test process boot) but use distinct pre-seeded projects so
    transcripts never mix between tests."""
    app_dir = tmp_path_factory.mktemp("e2e-app")
    _build_app_copy(app_dir)

    # Isolated $HOME for the subprocess: webapp.py:_sdk_sessions_dir reads/writes SDK
    # conversation transcripts under Path.home()/".claude"/"projects"/<slug> — and
    # e2e_fake_engine.py writes a minimal transcript there too (see its module
    # docstring), so post-turn hydrates don't wipe the chat. Without overriding HOME,
    # both the real app code and the fake engine would touch the OPERATOR'S REAL
    # ~/.claude/projects/ on whatever machine runs this suite.
    fake_home = tmp_path_factory.mktemp("e2e-home")

    project_cwds = {pid: tmp_path_factory.mktemp(f"e2e-proj-{pid.replace('e2e-', '')}") for pid in E2E_PROJECT_IDS}
    # The Files explorer scenarios need a project BELOW $HOME, so its parent folder is
    # reachable ("go above the project") — see test_files_explorer.py.
    files_cwd = fake_home / "work" / "e2e-files"
    files_cwd.mkdir(parents=True)
    project_cwds["e2e-files"] = files_cwd
    _seed_data(app_dir, project_cwds)
    # A scratch root standing in for /tmp (FILES_EXTRA_ROOTS defaults to the real /tmp, where
    # pytest's own tmp dirs live, which would make every other project reachable).
    scratch = tmp_path_factory.mktemp("e2e-scratch")

    port = _free_port()
    password = "e2e-" + os.urandom(8).hex()
    sentinel = "sentinel-" + os.urandom(8).hex()
    env = dict(os.environ)
    env.update({
        "COPS_NO_DOTENV": "1",
        "WEB_PORT": str(port),
        "WEB_PASSWORD": password,
        "E2E_FAKE_ENGINE": "1",
        "CLAUDE_AUTH_MODE": "subscription",
        "HOME": str(fake_home),
        "FILES_EXTRA_ROOTS": str(scratch),
        # spec-096 P3b: a secret-shaped variable the cockpit must NOT hand to its terminal/agents.
        "E2E_SENTINEL_TOKEN": sentinel,
    })
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("WEB_COOKIE_SALT", None)   # a developer's real salt must not leak in (spec-096 P3.1 test)
    _claude_cli_env(env, fake_home, tmp_path_factory.mktemp("e2e-claude-bin"))
    # This cockpit is the "Grok switched OFF" half of the suite: a developer's own GROK_* must not turn it on.
    # The same for Codex: with a developer's CODEX_ENABLED the menu grew a second "Main" row
    # (test_subscriptions) and the cockpit would probe their real Codex login.
    for k in [k for k in env if k.startswith(("GROK_", "CODEX_"))]:
        env.pop(k)

    yield from _cockpit_process(app_dir, env, port, {
        "base_url": f"http://127.0.0.1:{port}",
        "password": password,
        "project_ids": E2E_PROJECT_IDS,
        "app_dir": app_dir,
        "home": fake_home,
        "scratch": scratch,
        "sentinel": sentinel,
    })


# Projects of the Grok-enabled cockpit. `g-*` ids double as the key the fake `grok` wrapper uses to
# pick a recorded wire fixture (tests/e2e/grok_support.py:FIXTURE_BY_PROJECT).
GROK_PROJECTS = ["g-text", "g-tool", "g-fail", "g-board", "g-handoff", "g-hand-desktop", "g-hand-360",
                 "g-hist", "g-new", "g-plain", "g-settings", "g-claude"]


@pytest.fixture(scope="session")
def e2e_grok_server(tmp_path_factory):
    """A SECOND cockpit with GROK_ENABLED=true (spec-095 P5b): the real grok_engine against the
    fake `grok` CLI (tests/fake_grok_acp.py). The plain `e2e_server` keeps GROK_ENABLED unset on
    purpose — it is the "nothing changes when the feature is off" half of the suite."""
    from . import grok_support as gs

    app_dir = tmp_path_factory.mktemp("e2e-grok-app")
    _build_app_copy(app_dir)
    fake_home = tmp_path_factory.mktemp("e2e-grok-home")
    projects_root = tmp_path_factory.mktemp("e2e-grok-projects")
    ids = list(GROK_PROJECTS)
    project_cwds = {}
    for pid in ids:
        cwd = projects_root / pid
        cwd.mkdir()
        project_cwds[pid] = cwd
    _seed_data(app_dir, project_cwds)          # no per-project Grok flag: choosing the provider IS the consent

    bindir = tmp_path_factory.mktemp("e2e-grok-bin")
    wrapper = gs.write_fake_cli(bindir)
    gs.write_login(app_dir / "data-grok-home")      # next to data/, never inside it

    port = _free_port()
    password = "e2e-" + os.urandom(8).hex()
    env = dict(os.environ)
    env.update({
        "COPS_NO_DOTENV": "1",
        "WEB_PORT": str(port),
        "WEB_PASSWORD": password,
        "E2E_FAKE_ENGINE": "1",
        "CLAUDE_AUTH_MODE": "subscription",
        "HOME": str(fake_home),
        "PYTHONUNBUFFERED": "1",   # server.log is read live (the Grok startup verdict) and on a failed boot
    })
    env.update(gs.grok_env(app_dir, bindir, wrapper, tmp_path_factory.mktemp("e2e-grok-denied")))
    env.pop("ANTHROPIC_API_KEY", None)
    for k in [k for k in env if k.startswith("CODEX_")]:
        env.pop(k)
    _claude_cli_env(env, fake_home, tmp_path_factory.mktemp("e2e-grok-claude-bin"))
    for k in [k for k in env if k.startswith("GROK_") and k not in ("GROK_ENABLED", "GROK_BIN", "GROK_SANDBOX_DENY")]:
        env.pop(k)  # a developer's own GROK_HOME / GROK_ENABLED must not leak in
    # `~/.claude` exists on every real host and the sandbox deny list names it when it does — the
    # cockpit creates it on first run. Create it BEFORE the verdict is seeded, or the seed and the
    # server would hash two different deny lists (the cache is keyed by that fingerprint).
    (fake_home / ".claude").mkdir(exist_ok=True)
    gs.seed_availability(app_dir, env)
    gs.seed_usage_rows(app_dir / "data", [
        gs.usage_row(session_id="seed-1", project="g-text", input=12000, output=3000, cached=4000,
                     reasoning=900, age_sec=3600),
        gs.usage_row(session_id="seed-2", project="g-tool", model="grok-4.6", input=8000, output=1500,
                     cached=2000, reasoning=300, age_sec=7200),
    ])

    def info_factory():
        gs.wait_until_available(app_dir / "server.log")
        return {
        "base_url": f"http://127.0.0.1:{port}",
        "password": password,
        "project_ids": ids,
        "app_dir": app_dir,
        "home": fake_home,
        "cwds": project_cwds,
        }

    yield from _cockpit_process(app_dir, env, port, info_factory)


@pytest.fixture(scope="session")
def e2e_context_server(tmp_path_factory):
    """A cockpit with Claude, Codex and Grok all scripted (tests/e2e/context_support.py, spec-102)."""
    from .context_support import build_context_server
    yield from build_context_server(tmp_path_factory)


def _login(page, server: dict):
    ui_state_path = server["app_dir"] / "data" / "ui_state.json"
    ui_state_path.unlink(missing_ok=True)
    page.goto(server["base_url"])
    page.fill("#password", server["password"])
    page.click("button.btn-primary[type=submit]")
    page.wait_for_selector(".project-item", timeout=10_000)
    return page


@pytest.fixture
def grok_page(e2e_grok_server, page):
    """A Playwright page logged in to the Grok-enabled cockpit."""
    page.set_default_timeout(10_000)
    return _login(page, e2e_grok_server)


@pytest.fixture
def logged_in_page(e2e_server, page):
    """A Playwright `page` already navigated to the e2e cockpit and authenticated.

    Cross-test isolation note: `e2e_server` is ONE shared subprocess for the whole
    session (fast — no per-test process boot), and each test uses its own project
    id so per-project state (queue/timeline/sessions) never mixes. But the cockpit's
    open-tabs layout (data/ui_state.json) is a single GLOBAL "default" namespace
    (see webapp.py:_ui_state_ns — single-tenant, not per-project) synced across
    devices/browsers. Without a reset, a fresh Playwright context still fetches the
    PREVIOUS test's open-tab list from the server and ends up with N tabs mounted
    (all ProjectViews stay mounted while open, just hidden — see App.tsx "All open
    ProjectViews — always mounted, inactive ones are hidden"), so `.chat-textarea`
    matches more than one element. Deleting the file before each test keeps every
    scenario's DOM to exactly the one project it opened.
    """
    ui_state_path = e2e_server["app_dir"] / "data" / "ui_state.json"
    ui_state_path.unlink(missing_ok=True)

    _track(page)
    page.goto(e2e_server["base_url"])
    page.fill("#password", e2e_server["password"])
    page.click("button.btn-primary[type=submit]")
    page.wait_for_selector(".project-item", timeout=10_000)
    return page


def open_project(page, project_id: str) -> None:
    """Clicks the sidebar row for `project_id` and waits for its chat composer."""
    page.click(f".project-item:has-text('{project_id}')")
    page.wait_for_selector(".chat-textarea", timeout=10_000)


def _track(page) -> None:
    """Records the page's requests and console so a timeout can say what the page was waiting
    for. CI-only failures (the send button never enabled after a reload, Dec 2026) cannot be
    reproduced locally, so the evidence has to come from the failing run's own log."""
    t0 = time.monotonic()
    log = {"pending": {}, "failed": [], "console": [], "errors": []}
    page._e2e_trace = log

    def _key(r):
        return id(r)

    page.on("request", lambda r: log["pending"].__setitem__(_key(r), (round(time.monotonic() - t0, 1), r.method, r.url)))
    page.on("requestfinished", lambda r: log["pending"].pop(_key(r), None))
    page.on("requestfailed", lambda r: (log["pending"].pop(_key(r), None),
                                        log["failed"].append((round(time.monotonic() - t0, 1), r.url, r.failure))))
    page.on("console", lambda m: log["console"].append((round(time.monotonic() - t0, 1), m.type, m.text[:300]))
            if m.type in ("error", "warning") else None)
    page.on("pageerror", lambda e: log["errors"].append(str(e)[:500]))


def _trace_report(page) -> str:
    log = getattr(page, "_e2e_trace", None)
    lines = []
    try:
        lines.append("send buttons: " + repr(page.evaluate(
            "() => [...document.querySelectorAll('.chat-send-btn')].map(b => b.className + (b.disabled ? ' [disabled]' : ''))")))
        lines.append("composers: %d, url: %s" % (page.locator(".chat-textarea").count(), page.url))
        # The button also stays disabled with an empty composer: say which of the two it is.
        lines.append("composer text: " + repr(page.evaluate(
            "() => [...document.querySelectorAll('.chat-textarea')].map(t => t.value.slice(0, 80))")))
    except Exception as exc:                       # a FrameLocator, or a closed page
        lines.append(f"(no page state: {exc!r})")
    if log:
        lines.append("still pending (started at s, method, url):")
        lines += [f"  {t} {m} {u}" for t, m, u in sorted(log["pending"].values())]
        lines.append("failed: " + repr(log["failed"][-10:]))
        lines.append("console errors/warnings: " + repr(log["console"][-20:]))
        lines.append("page errors: " + repr(log["errors"][-5:]))
    return "\n".join(lines)


def wait_composer_ready(page, timeout: int = 15_000) -> None:
    """Waits until a send would be taken: the composer is visible before the chat has loaded its
    history, and until then Enter is ignored (`composerReady` in ChatTab) — the Send button stays
    disabled, which is the operator's own cue. Busy, the primary button is Queue, enabled."""
    # locator(), not wait_for_selector(): send_chat also gets a FrameLocator (test_ext_open's embed frame)
    try:
        page.locator(".chat-send-btn.btn-primary:not([disabled])").first.wait_for(timeout=timeout)
    except Exception as exc:
        raise AssertionError(f"the composer never became ready ({exc.__class__.__name__})\n"
                             + _trace_report(page)) from exc


def send_chat(page, text: str) -> None:
    """Fills the composer and sends via Enter (handleKeyDown: Enter w/o Shift sends).

    Waits for the composer to be ready first: a test that pressed Enter while the chat was still
    hydrating sent nothing and timed out waiting for the turn — on a slow CI runner that was the
    most frequent e2e failure (test_bus_lag_no_duplicate, 12 of 25 red runs, Nov-Dec 2026)."""
    ta = page.locator(".chat-textarea")
    ta.fill(text)
    wait_composer_ready(page)
    ta.press("Enter")
