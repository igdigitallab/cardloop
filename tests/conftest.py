"""
Shared fixtures for Cardloop tests.
"""
import os
import sys
from pathlib import Path

# Add the project root to sys.path so webapp can be imported without installation
ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

# The aiohttp test client talks plain HTTP, so a Secure-flagged auth cookie set
# by api_login is never echoed back → every authenticated request 401s. Unset the
# override for tests (CI does not set it either) so the cookie follows the request
# scheme and suites stay deterministic regardless of the operator's .env. Must run
# before webapp is imported anywhere, as the mode is read into a module-level string
# at import time.
os.environ.pop("WEB_COOKIE_SECURE", None)

# Same class of leak: engine reads CROSS_SESSION_INBOUND into a module-level constant
# at import time, and several suites assert the pre-feature invariant "options.settings
# is None". An operator who set it in .env would turn those red on their machine only.
# The three tests that exercise the feature monkeypatch the constant directly.
os.environ.pop("CROSS_SESSION_INBOUND", None)

# GROK_ENABLED is read live by grok_engine.grok_enabled(), and the operator's .env reached the
# suite twice: an agent shell inside the cockpit inherits the service env, and any test that
# imports bot.py ran its _load_env() against the real .env. With Grok switched on there, four
# "Grok off" tests went red on that machine only (2026-10-07). COPS_NO_DOTENV is bot.py's own
# opt-out (the e2e harness already sets it); the tests that exercise the .env merge delenv it.
# Tests that need Grok on set it with monkeypatch.
os.environ["COPS_NO_DOTENV"] = "1"
os.environ.pop("GROK_ENABLED", None)
# Same leak for GROK_ACCESS (read live by grok_engine.full_access()): the suite pins the isolated
# default; the tests of full access set it with monkeypatch.
os.environ.pop("GROK_ACCESS", None)
# The names of the operator's own MCP servers (.env): a Codex thread's settings are asserted exactly.
os.environ.pop("CODEX_MCP_SERVERS", None)
# Same leak for the CLI's auto-compact window: webapp derives CONTEXT_WINDOW from it at import, and
# an agent shell inside the cockpit inherits the service's value. Its tests pass the env explicitly.
os.environ.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)

# SCHEDULES_FEED is read live too: inherited from the service env it would flip every
# scanner test into feed mode. The feed tests set it with monkeypatch.
os.environ.pop("SCHEDULES_FEED", None)

# The SDK release watch is the one component that would reach the network from a test.
# Force it off for the whole suite; the tests that exercise it flip _SDK_CHECK_ENABLED
# back on and monkeypatch the fetch, so no test can ever actually call PyPI.
os.environ["SDK_UPDATE_CHECK"] = "0"

import pytest


@pytest.fixture(scope="session")
def _suite_audit_dir(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("audit")


@pytest.fixture(autouse=True)
def _isolate_engine_audit(_suite_audit_dir, monkeypatch):
    """engine.audit() appends to the REAL data/audit/ log, and tests that fire a hook with a
    made-up project ("proj", "myproject", "t") wrote ~500 lines a month into the operator's
    permanent trail: 479 of the 486 "native auto-compact" entries there were one test. Every
    test now writes into a throw-away dir; tests that assert on the log still swap
    AUDIT_DIR themselves, which overrides this."""
    import engine
    monkeypatch.setattr(engine, "AUDIT_DIR", _suite_audit_dir)


@pytest.fixture(autouse=True)
def _no_open_plan(monkeypatch):
    """An open plan outlives the turn that asked for it, by design, and the tests share their chat ids:
    a later test's message would have run in plan mode."""
    webapp = sys.modules.get("webapp")
    if webapp is not None:
        monkeypatch.setattr(webapp, "_planning", set())
        monkeypatch.setattr(webapp, "_plan_words", {})


@pytest.fixture(autouse=True)
def _cold_codex_registry(monkeypatch):
    """The Codex default model comes from the live registry cache (codex_engine.default_model).
    With CODEX_ENABLED=true in the shell, a route test that reaches the real provider_info fills
    that cache with whatever OpenAI serves today, and every later test in the run saw it. Each
    test starts with an empty cache."""
    import codex_engine
    monkeypatch.setattr(codex_engine, "_registry_cache", {"ts": 0.0, "data": None})
    monkeypatch.setattr(codex_engine, "_limits_state", {"checked": 0.0, "task": None, "error": ""})
    monkeypatch.setattr(codex_engine, "_extra_limits", {})


@pytest.fixture(autouse=True)
def _one_codex_account(monkeypatch, tmp_path_factory):
    """The Codex accounts of the machine running the suite must not decide a test: with an extra one as
    the default, every faked client would be built with a config."""
    import codex_accounts
    path = tmp_path_factory.mktemp("codex-accounts") / "codex_accounts.json"
    monkeypatch.setattr(codex_accounts, "_state_path", lambda: path)
    # The residue reader also enumerates homes no longer present in the registry.
    monkeypatch.setenv("CODEX_ACCOUNTS_DIR", str(path.parent / "homes"))


@pytest.fixture
def tmp_cwd(tmp_path: Path) -> Path:
    """Temporary directory — simulates a project cwd."""
    return tmp_path


@pytest.fixture
def fake_ctx(tmp_path: Path) -> dict:
    """Minimal ctx (dict-injected state) sufficient for most tests.
    Does not start a real PTB/SDK — only file operations."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    return {
        "topics": {},
        "sessions": {},
        "running": {},
        "password": "test-password",
        "DATA": data_dir,
        "HERE": ROOT,
        "VAULT_PROJECTS": tmp_path / "vault" / "01-Projects",
        "DEFAULT_MODEL": "sonnet",
        "save_sessions": lambda: None,
        "save_topics": lambda: None,
        "run_engine": None,
        "ptb_app": None,
    }
