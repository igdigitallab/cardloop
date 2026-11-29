"""Sign a Claude subscription in from the cockpit (account_login.py).

Drives the REAL subprocess plumbing against tests/fake_claude_cli.py (CLAUDE_CLI_PATH), so the
things that broke in practice are what is tested: a prompt with no trailing newline, a code that
must reach stdin, a CLI that exits 1 on a bad code, the env the CLI is started with.

Every test runs with CLAUDE_CONFIG_DIR / HOME / the accounts root inside tmp_path, and the fake
CLI refuses to write outside FAKE_CLAUDE_CLI_ROOT — the agent shell that runs this suite exports
the REAL CLAUDE_CONFIG_DIR, and a leak here would overwrite a live subscription's credentials.
"""
import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

FAKE = Path(__file__).resolve().parent / "fake_claude_cli.py"


@pytest.fixture
def world(tmp_path, monkeypatch):
    import accounts
    import account_login as al

    home = tmp_path / "home"
    (home / ".claude" / "projects").mkdir(parents=True)
    data = tmp_path / "data"
    data.mkdir()
    root = home / ".claude-accounts"
    root.mkdir()
    wrapper = tmp_path / "bin" / "claude"
    wrapper.parent.mkdir()
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CREDENTIALS_PATH", raising=False)
    monkeypatch.setenv("CLAUDE_ACCOUNTS_DIR", str(root))
    monkeypatch.setenv("_CARDLOOP_DATA_DIR", str(data))
    monkeypatch.setenv("CLAUDE_CLI_PATH", str(wrapper))
    monkeypatch.setenv("FAKE_CLAUDE_CLI_ROOT", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-must-not-reach-the-cli")
    monkeypatch.setattr(al, "_status_probe", None)
    monkeypatch.setattr(al, "_spawn", None)
    monkeypatch.setattr(al, "on_success", None)
    monkeypatch.setattr(al, "URL_WAIT_SEC", 10.0)
    al._sessions.clear()
    al.invalidate_status()
    yield {"al": al, "accounts": accounts, "home": home, "root": root, "tmp": tmp_path}
    for s in list(al._sessions.values()):
        al._kill(s.proc)
    al._sessions.clear()
    al.invalidate_status()


def _extra(world, aid="work"):
    accounts = world["accounts"]
    cdir, _ = accounts.scaffold(aid)
    ok, reason = accounts.register(aid, aid.title(), str(cdir))
    assert ok, reason
    return cdir


def run(coro):
    """One loop per call, closed after it — sessions left pending are killed by the fixture."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        for t in asyncio.all_tasks(loop):
            t.cancel()
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()


# ── the happy path ────────────────────────────────────────────────────────────────────────────

def test_extra_account_login_end_to_end(world):
    al = world["al"]
    cdir = _extra(world)
    accounts = world["accounts"]
    assert accounts.validate("work")[0] is False          # scaffolded, never logged in

    async def go():
        sess = await al.start("work")
        assert sess.state == "waiting_code"
        assert sess.url.startswith("https://claude.ai/oauth/authorize?")
        done = await al.submit(sess.id, "  good-code#state \n")
        return sess, done

    sess, done = run(go())
    assert done.state == "done", done.error
    assert done.email == "fake@example.com"
    assert accounts.validate("work") == (True, "")
    # The credentials landed in THIS account's dir, not in ~/.claude.
    assert (cdir / ".credentials.json").exists()
    assert not (world["home"] / ".claude" / ".credentials.json").exists()
    assert al.get(sess.id) is None                        # finished sessions are dropped


def test_cli_env_is_bound_to_the_account_and_never_sees_an_api_key(world):
    al = world["al"]
    cdir = _extra(world)

    async def go():
        sess = await al.start("work")
        al.cancel(sess.id)

    run(go())
    seen = json.loads((cdir / ".fake-login-env.json").read_text())
    assert seen["CLAUDE_CONFIG_DIR"] == str(cdir)
    assert seen["ANTHROPIC_API_KEY"] is None
    assert seen["BROWSER"]                                  # never pops a browser on the server


def test_main_login_writes_to_home_claude_with_no_config_dir_override(world):
    al = world["al"]

    async def go():
        sess = await al.start("main")
        return await al.submit(sess.id, "good-main")

    done = run(go())
    assert done.state == "done", done.error
    main = world["home"] / ".claude"
    assert (main / ".credentials.json").exists()
    assert json.loads((main / ".fake-login-env.json").read_text())["CLAUDE_CONFIG_DIR"] is None


# ── failures keep what was there ─────────────────────────────────────────────────────────────

def test_a_wrong_code_fails_with_the_clis_reason_and_keeps_old_credentials(world):
    al = world["al"]
    cdir = _extra(world)
    old = json.dumps({"claudeAiOauth": {"accessToken": "old-token"}})
    (cdir / ".credentials.json").write_text(old)

    async def go():
        sess = await al.start("work")
        return sess, await al.submit(sess.id, "bad-code#x")

    sess, done = run(go())
    assert done.state == "failed"
    assert "wasn't accepted" in done.error
    assert (cdir / ".credentials.json").read_text() == old
    # A refused code ends that CLI run: the session is gone, a retry must start a new one.
    with pytest.raises(al.LoginError):
        run(al.submit(sess.id, "good-again"))


def test_no_sign_in_link_is_a_clear_error(world, monkeypatch):
    al = world["al"]
    _extra(world)
    monkeypatch.setenv("FAKE_CLAUDE_NO_URL", "1")
    with pytest.raises(al.LoginError, match="did not offer a sign-in link"):
        run(al.start("work"))
    assert not al._sessions


def test_unknown_account_is_refused_before_spawning(world):
    al = world["al"]
    with pytest.raises(al.LoginError, match="unknown account"):
        run(al.start("nope"))


@pytest.mark.parametrize("bad", ["", "   ", "two words", "line\nbreak", "x" * 5000])
def test_a_code_with_spaces_or_breaks_is_not_sent(bad):
    import account_login as al
    with pytest.raises(al.LoginError):
        al.clean_code(bad)


def test_clean_code_trims_copy_artefacts():
    import account_login as al
    assert al.clean_code("  abc#def\n") == "abc#def"


def test_a_second_start_for_the_same_account_replaces_the_first(world):
    al = world["al"]
    _extra(world)

    async def go():
        first = await al.start("work")
        second = await al.start("work")
        await asyncio.sleep(0.2)
        return first, second

    first, second = run(go())
    assert first.state == "cancelled"
    assert first.proc.returncode is not None               # the old CLI was killed
    assert al.get(second.id) is second


def test_cancel_kills_the_waiting_cli(world):
    al = world["al"]
    _extra(world)

    async def go():
        sess = await al.start("work")
        assert al.cancel(sess.id)
        await asyncio.wait_for(sess.proc.wait(), 5)
        return sess

    sess = run(go())
    assert sess.state == "cancelled"
    assert al.get(sess.id) is None


def test_success_hook_runs_with_the_account(world, monkeypatch):
    al = world["al"]
    _extra(world)
    seen = []

    async def hook(aid):
        seen.append(aid)

    monkeypatch.setattr(al, "on_success", hook)

    async def go():
        sess = await al.start("work")
        await al.submit(sess.id, "good-1")

    run(go())
    assert seen == ["work"]


# ── auth status: "does this account need a login?" ──────────────────────────────────────────

def test_status_reads_signed_out_and_logged_in(world):
    al = world["al"]
    cdir = _extra(world)
    (cdir / ".fake-signed-out").write_text("")
    st = run(al.auth_status("work", max_age=0))
    assert st["logged_in"] is False and al.needs_login(st)
    (cdir / ".fake-signed-out").unlink()
    st = run(al.auth_status("work", max_age=0))
    assert st["logged_in"] is True and not al.needs_login(st)


def test_status_is_cached_until_invalidated(world):
    al = world["al"]
    cdir = _extra(world)
    first = run(al.auth_status("work"))
    assert first["logged_in"] is True
    (cdir / ".fake-signed-out").write_text("")
    assert run(al.auth_status("work"))["logged_in"] is True   # cached
    al.invalidate_status("work")
    assert run(al.auth_status("work"))["logged_in"] is False


def test_unknown_status_never_reads_as_signed_out(world, monkeypatch):
    al = world["al"]
    monkeypatch.setenv("CLAUDE_CLI_PATH", "/nonexistent/claude")
    monkeypatch.setattr(al, "cli_binary", lambda: None)
    st = run(al.auth_status("main", max_age=0))
    assert st is None
    assert al.needs_login(st) is False
    assert al.needs_login({"logged_in": False, "method": "api_key"}) is False


def test_a_healthy_credentials_file_answers_without_spawning_the_cli(world, monkeypatch):
    """`auth status` is ~140 MB for ~0.35 s; polled per account per minute it is not free."""
    import time as _t
    al = world["al"]
    cdir = _extra(world)
    (cdir / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "t", "refreshTokenExpiresAt": int((_t.time() + 86400) * 1000)}}))
    monkeypatch.setattr(al, "cli_binary", lambda: pytest.fail("the CLI must not be spawned"))
    st = run(al.auth_status("work", max_age=0))
    assert st["logged_in"] is True and st["source"] == "file"


@pytest.mark.parametrize("oauth", [
    {"accessToken": ""},                                        # blanked by a failed refresh
    {"accessToken": "t", "refreshTokenExpiresAt": 1000},       # refresh deadline passed
])
def test_a_suspicious_credentials_file_asks_the_cli(world, oauth):
    al = world["al"]
    cdir = _extra(world)
    (cdir / ".credentials.json").write_text(json.dumps({"claudeAiOauth": oauth}))
    (cdir / ".fake-signed-out").write_text("")
    st = run(al.auth_status("work", max_age=0))
    assert st["logged_in"] is False and "source" not in st
