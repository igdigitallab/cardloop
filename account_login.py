"""Log a Claude subscription in from the cockpit, with no terminal.

The flow is the CLI's own, unchanged: ``claude auth login --claudeai`` prints a sign-in URL
and waits for the code the browser shows after the operator approves. This module runs that
command inside the account's config dir, hands the URL to the UI, and writes the pasted code
to the command's stdin. The CLI does the token exchange and writes the credentials exactly
where a terminal login would, so nothing here knows the OAuth endpoints, the client id or the
credentials format — and nothing breaks when the CLI changes them.

Measured against CLI 2.1.332 (2026-11-29):
  * stdin may be a pipe; the prompt ``Paste code here if prompted >`` has no trailing newline,
    so stdout is read in chunks, not lines;
  * a wrong code prints ``Couldn't log in: …`` and exits 1 — the URL is single-use, so a retry
    needs a fresh session;
  * an abandoned or failed attempt leaves an existing ``.credentials.json`` byte-for-byte
    unchanged, so starting a login is never destructive;
  * ``claude auth status --json`` answers in ~0.4 s, exit 1 + ``"loggedIn": false`` when
    signed out. It is the ground truth for "does this account need a login": it also sees a
    macOS keychain login, which a check of the credentials file would miss.

The code is never logged and never stored; only its length reaches the journal.
"""
from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable

import accounts
import fsutil
import runtime

_REPO = Path(__file__).resolve().parent

URL_WAIT_SEC = 25.0        # spawn -> sign-in URL on stdout
EXCHANGE_WAIT_SEC = 45.0   # code written -> CLI exits
SESSION_TTL_SEC = 600.0    # an unanswered sign-in is killed after this
STATUS_TTL_SEC = 90.0      # cache of `claude auth status` per account (the UI polls every 60 s)
STATUS_TIMEOUT_SEC = 8.0
MAX_CODE_LEN = 4096
_OUTPUT_CAP = 16_000       # bytes of CLI output kept per session (for the error line)

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
_URL_RE = re.compile(r"https://\S+/oauth/authorize\S*")


class LoginError(Exception):
    """A login that could not start or finish; the message is safe to show the operator."""


# ---------------------------------------------------------------------------------------------
# Which binary, which env
# ---------------------------------------------------------------------------------------------

def cli_binary() -> "str | None":
    """The CLI the cockpit's runs use: CLAUDE_CLI_PATH, else the SDK's bundle, else PATH.

    Logging in with a different binary than the one that later reads the credentials would
    be harmless today (same file format) but is the kind of drift that bites on a CLI bump.
    """
    override = runtime.cli_path()
    if override:
        return override
    try:
        import claude_agent_sdk  # noqa: WPS433 — optional at import time for tests
        bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
        if bundled.is_file() and os.access(bundled, os.X_OK):
            return str(bundled)
    except Exception:
        pass
    hits = glob.glob(str(_REPO / "venv/lib/python*/site-packages/claude_agent_sdk/_bundled/claude"))
    if hits:
        return hits[0]
    return shutil.which("claude")


def account_config_dir(account_id: str) -> "str | None":
    """Config dir the login must write into. None for `main` with no CLAUDE_CONFIG_DIR set.

    Deliberately NOT `accounts.env_overrides()`: that returns {} for an account that cannot
    run — which is every account that needs this login — and the CLI would then log the
    operator into `main` instead.
    """
    if account_id == accounts.MAIN_ID:
        return os.environ.get("CLAUDE_CONFIG_DIR") or None
    cdir = accounts.config_dir(account_id)
    if not cdir:
        raise LoginError(f"unknown account {account_id!r}")
    return cdir


def account_env(account_id: str) -> dict[str, str]:
    """Environment for a CLI bound to this account, and to nothing else."""
    env = dict(os.environ)
    # An API key or a foreign endpoint would make the CLI log in to (or report on) something
    # other than the subscription — the cockpit pops the key at boot, this is belt and braces.
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
              "CLAUDE_CODE_OAUTH_TOKEN"):
        env.pop(k, None)
    cdir = account_config_dir(account_id)
    if cdir:
        env["CLAUDE_CONFIG_DIR"] = cdir
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)
    # Never pop a browser on the SERVER: the operator is usually on another device, and the
    # CLI prints the manual sign-in URL either way.
    env["BROWSER"] = shutil.which("true") or "true"
    env["NO_COLOR"] = "1"
    env["TERM"] = "dumb"
    return env


def _known_account(account_id: str) -> bool:
    return account_id == accounts.MAIN_ID or account_id in accounts.load_state()["accounts"]


# ---------------------------------------------------------------------------------------------
# `claude auth status` — does this account need a login?
# ---------------------------------------------------------------------------------------------

_status_cache: dict[str, tuple[float, "dict | None"]] = {}
_status_inflight: dict[str, "asyncio.Future"] = {}

# Test seam: replace with an async fn(account_id) -> dict | None.
_status_probe: "Callable[[str], Any] | None" = None


def _file_says_logged_in(account_id: str) -> "dict | None":
    """The cheap answer: a credentials file with a token whose refresh deadline is ahead.

    `claude auth status` costs ~140 MB RSS for ~0.35 s (measured on ops, CLI 2.1.332), on a
    host whose cgroup has hit MemoryMax before; polled for every account every minute, that is
    real. So the CLI is asked only when the file is NOT conclusive: missing (a macOS keychain
    login has no file), blanked by a failed refresh, or past `refreshTokenExpiresAt`.
    Returns a status dict for the healthy case, None for "ask the CLI".
    """
    try:
        path = accounts.creds_path(account_id)
        if not path:
            return None
        oauth = json.loads(Path(path).read_text(encoding="utf-8")).get("claudeAiOauth") or {}
    except Exception:
        return None
    if not oauth.get("accessToken"):
        return None
    rexp = oauth.get("refreshTokenExpiresAt")
    if isinstance(rexp, (int, float)) and rexp / 1000 <= time.time():
        return None
    expires = None
    if isinstance(rexp, (int, float)):
        expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(rexp / 1000))
    return {"logged_in": True, "method": "claude.ai", "email": "", "expires_at": expires,
            "source": "file"}


async def _probe_status(account_id: str) -> "dict | None":
    if _status_probe is not None:
        return await _status_probe(account_id)
    quick = _file_says_logged_in(account_id)
    if quick is not None:
        return quick
    cli = cli_binary()
    if not cli:
        return None
    try:
        env = account_env(account_id)
    except LoginError:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            cli, "auth", "status", "--json",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=env, start_new_session=True,
        )
    except Exception as exc:
        print(f"[account-login] status probe for {account_id!r} could not start: {exc!r}")
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=STATUS_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        _kill(proc)
        print(f"[account-login] status probe for {account_id!r} timed out")
        return None
    try:
        raw = json.loads(out.decode("utf-8", "replace"))
    except Exception:
        return None
    if not isinstance(raw, dict) or "loggedIn" not in raw:
        return None
    return {
        "logged_in": bool(raw.get("loggedIn")),
        "method": str(raw.get("authMethod") or ""),
        "email": str(raw.get("email") or ""),
        "expires_at": raw.get("loginExpiresAt"),
    }


async def auth_status(account_id: str, *, max_age: float = STATUS_TTL_SEC) -> "dict | None":
    """Cached `claude auth status` for one account; None = could not tell (never "logged out").

    Unknown must never read as signed out: a probe that times out on a loaded host would
    otherwise refuse every turn of a perfectly good subscription.
    """
    now = time.monotonic()
    hit = _status_cache.get(account_id)
    if hit and now - hit[0] < max_age:
        return hit[1]
    fut = _status_inflight.get(account_id)
    if fut is not None:
        return await asyncio.shield(fut)
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    _status_inflight[account_id] = fut
    try:
        result = await _probe_status(account_id)
    except Exception as exc:
        print(f"[account-login] status probe for {account_id!r} failed: {exc!r}")
        result = None
    finally:
        _status_inflight.pop(account_id, None)
    _status_cache[account_id] = (time.monotonic(), result)
    if not fut.done():
        fut.set_result(result)
    return result


def cached_status(account_id: str) -> "dict | None":
    """The last probe result without probing (None = never probed or unknown)."""
    hit = _status_cache.get(account_id)
    return hit[1] if hit else None


def needs_login(status: "dict | None") -> bool:
    """True only on a POSITIVE "signed out" answer from the CLI."""
    return bool(status) and not status.get("logged_in") and status.get("method") in ("", "none")


def invalidate_status(account_id: "str | None" = None) -> None:
    if account_id is None:
        _status_cache.clear()
    else:
        _status_cache.pop(account_id, None)


# ---------------------------------------------------------------------------------------------
# "This login ends in N days" — once per login
# ---------------------------------------------------------------------------------------------

EXPIRY_WATCH_SEC = 6 * 3600


async def announce_ending_logins(data: Path, announce: "Callable[[str, str, int], Any]") -> None:
    """One pass: `announce(account id, label, calendar days left)` for every login inside the warning window
    that was not announced yet. A new sign-in moves the deadline by weeks, so it is announced in its own
    time; a deadline rewritten a little differently for the same login is not a new one."""
    told_file = data / "login-expiry-told.json"
    try:
        told = json.loads(told_file.read_text(encoding="utf-8"))
        assert isinstance(told, dict)
    except Exception:
        told = {}
    for row in accounts.list_accounts():
        aid, deadline = row["id"], accounts.login_deadline(row["id"])
        left = (deadline or 0) - time.time()
        if left <= 0 or not accounts.login_ends_soon(aid) or abs(told.get(aid, 0) - deadline) < 86400:
            continue
        told[aid] = deadline
        fsutil.atomic_write(told_file, json.dumps(told), 0o600)
        await announce(aid, row["label"], (date.fromtimestamp(deadline) - date.today()).days)


async def expiry_watch_loop(data: Path, announce: "Callable[[str, str, int], Any]") -> None:
    await asyncio.sleep(90)                 # let the service settle and the first browser connect
    while True:
        try:
            await announce_ending_logins(data, announce)
        except Exception as exc:
            print(f"[account-login] login-expiry watch failed: {exc!r}")
        await asyncio.sleep(EXPIRY_WATCH_SEC)


# ---------------------------------------------------------------------------------------------
# Login sessions
# ---------------------------------------------------------------------------------------------

@dataclass
class LoginSession:
    id: str
    account_id: str
    proc: Any
    started: float
    url: str = ""
    state: str = "starting"      # starting | waiting_code | exchanging | done | failed | cancelled
    error: str = ""
    email: str = ""
    output: str = ""
    url_ready: asyncio.Event = field(default_factory=asyncio.Event)
    reader: "asyncio.Task | None" = None
    reaper: "asyncio.Task | None" = None

    def public(self) -> dict[str, Any]:
        return {
            "login_id": self.id,
            "account": self.account_id,
            "state": self.state,
            "url": self.url if self.state in ("waiting_code", "exchanging") else "",
            "error": self.error,
            "email": self.email,
            "expires_in": max(0, int(self.started + SESSION_TTL_SEC - time.monotonic())),
        }


_sessions: dict[str, LoginSession] = {}

# Test seam: replace with an async fn(cli, env, cwd) -> process-like object.
_spawn: "Callable[..., Any] | None" = None

# Called with the account id after a successful login (webapp evicts idle live clients).
on_success: "Callable[[str], Any] | None" = None


def _kill(proc: Any) -> None:
    try:
        if proc.returncode is None:
            proc.kill()
    except Exception:
        pass


async def _default_spawn(cli: str, env: dict, cwd: str) -> Any:
    return await asyncio.create_subprocess_exec(
        cli, "auth", "login", "--claudeai",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, env=env, cwd=cwd, start_new_session=True,
    )


async def _read_output(sess: LoginSession) -> None:
    """Accumulate the CLI's stdout (ANSI stripped) and publish the URL the moment it appears."""
    stream = sess.proc.stdout
    while True:
        try:
            chunk = await stream.read(4096)
        except Exception:
            break
        if not chunk:
            break
        text = _ANSI_RE.sub("", chunk.decode("utf-8", "replace")).replace("\r", "")
        sess.output = (sess.output + text)[-_OUTPUT_CAP:]
        if not sess.url:
            m = _URL_RE.search(sess.output)
            if m:
                sess.url = m.group(0).rstrip(".,;)")
                sess.url_ready.set()
    sess.url_ready.set()


def _failure_line(output: str) -> str:
    """The CLI's own one-line reason, e.g. "Couldn't log in: That code wasn't accepted…"."""
    lines = [ln.strip() for ln in output.replace(">", "\n").splitlines() if ln.strip()]
    for ln in reversed(lines):
        low = ln.lower()
        if "couldn't log in" in low or "error" in low or "failed" in low or "invalid" in low:
            return ln[:400]
    return (lines[-1][:400] if lines else "the CLI exited without saying why")


async def _reap_after_ttl(sess: LoginSession) -> None:
    try:
        await asyncio.sleep(SESSION_TTL_SEC)
    except asyncio.CancelledError:
        return
    if sess.state in ("starting", "waiting_code"):
        sess.state = "failed"
        sess.error = "the sign-in link expired — start again"
        _kill(sess.proc)
        print(f"[account-login] {sess.account_id}: sign-in abandoned after {int(SESSION_TTL_SEC)}s")
    _sessions.pop(sess.id, None)


def _drop(sess: LoginSession) -> None:
    _kill(sess.proc)
    try:
        current = asyncio.current_task()
    except RuntimeError:          # called with no loop running (shutdown, a test teardown)
        current = None
    for t in (sess.reader, sess.reaper):
        if t is not None and not t.done() and t is not current:
            try:
                t.cancel()
            except RuntimeError:  # its loop is already closed
                pass
    _sessions.pop(sess.id, None)


async def start(account_id: str) -> LoginSession:
    """Spawn `claude auth login` for this account and wait for its sign-in URL."""
    account_id = (account_id or "").strip()
    if not _known_account(account_id):
        raise LoginError(f"unknown account {account_id!r}")
    cdir = account_config_dir(account_id)
    if cdir and not Path(cdir).is_dir():
        raise LoginError(f"the config dir of {account_id!r} is missing ({cdir}) — "
                         f"recreate it with: tools/claude-acct new {account_id}")
    cli = cli_binary()
    if not cli:
        raise LoginError("no Claude CLI found (bundled with claude-agent-sdk, CLAUDE_CLI_PATH or PATH)")
    # One sign-in per account at a time: a second tab's start replaces the first.
    for other in [s for s in _sessions.values() if s.account_id == account_id]:
        other.state = "cancelled"
        _drop(other)
    env = account_env(account_id)
    cwd = cdir or str(Path.home())
    spawn = _spawn or _default_spawn
    try:
        proc = await spawn(cli, env, cwd)
    except Exception as exc:
        raise LoginError(f"could not start the Claude CLI: {exc}") from exc
    sess = LoginSession(id=uuid.uuid4().hex[:16], account_id=account_id, proc=proc,
                        started=time.monotonic())
    _sessions[sess.id] = sess
    sess.reader = asyncio.ensure_future(_read_output(sess))
    try:
        await asyncio.wait_for(sess.url_ready.wait(), timeout=URL_WAIT_SEC)
    except asyncio.TimeoutError:
        pass
    if not sess.url:
        reason = _failure_line(sess.output) if sess.output.strip() else "no sign-in link within " \
            f"{int(URL_WAIT_SEC)}s"
        _drop(sess)
        print(f"[account-login] {account_id}: could not get a sign-in link ({reason})")
        raise LoginError(f"the Claude CLI did not offer a sign-in link: {reason}")
    sess.state = "waiting_code"
    sess.reaper = asyncio.ensure_future(_reap_after_ttl(sess))
    print(f"[account-login] {account_id}: sign-in link issued (session {sess.id})")
    return sess


def get(login_id: str) -> "LoginSession | None":
    return _sessions.get(login_id)


def clean_code(code: str) -> str:
    """The code as the browser shows it. Surrounding whitespace is a copy artefact; anything
    else that could not be part of a code (a newline would submit early) is refused."""
    code = (code or "").strip()
    if not code:
        raise LoginError("paste the code from the browser")
    if len(code) > MAX_CODE_LEN:
        raise LoginError("that is not a sign-in code (too long)")
    if any(ch.isspace() for ch in code) or any(ord(ch) < 32 for ch in code):
        raise LoginError("that is not a sign-in code (it contains spaces or line breaks)")
    return code


async def submit(login_id: str, code: str) -> LoginSession:
    """Hand the browser's code to the waiting CLI and wait for its verdict."""
    sess = _sessions.get(login_id)
    if sess is None:
        raise LoginError("this sign-in is no longer active — start again")
    if sess.state != "waiting_code":
        raise LoginError(f"this sign-in is {sess.state} — start again")
    code = clean_code(code)
    sess.state = "exchanging"
    try:
        sess.proc.stdin.write((code + "\n").encode("utf-8"))
        await sess.proc.stdin.drain()
        sess.proc.stdin.close()
    except Exception as exc:
        sess.state = "failed"
        sess.error = f"the CLI stopped waiting for the code ({exc.__class__.__name__}) — start again"
        _drop(sess)
        raise LoginError(sess.error) from exc
    try:
        rc = await asyncio.wait_for(sess.proc.wait(), timeout=EXCHANGE_WAIT_SEC)
    except asyncio.TimeoutError:
        sess.state = "failed"
        sess.error = f"the CLI did not finish within {int(EXCHANGE_WAIT_SEC)}s — start again"
        _drop(sess)
        print(f"[account-login] {sess.account_id}: code exchange timed out")
        raise LoginError(sess.error)
    if sess.reader is not None:
        try:
            await asyncio.wait_for(sess.reader, timeout=2.0)
        except Exception:
            pass
    if rc != 0:
        sess.state = "failed"
        sess.error = _failure_line(sess.output.split("Paste code here", 1)[-1])
        print(f"[account-login] {sess.account_id}: login refused (exit {rc}, code len {len(code)}): "
              f"{sess.error[:160]}")
        _drop(sess)
        return sess
    sess.state = "done"
    invalidate_status(sess.account_id)
    status = await auth_status(sess.account_id, max_age=0)
    if status and not status.get("logged_in"):
        # The CLI said yes but cannot read what it wrote — say so instead of a green tick.
        sess.state = "failed"
        sess.error = "the CLI reported success but the account still reads as signed out"
    else:
        # The identity the CLI just wrote (`oauthAccount` in the account's state file); the
        # status fast path reads only the credentials file, which carries no email.
        try:
            sess.email = accounts.inspect(sess.account_id).get("email") or ""
        except Exception:
            sess.email = ""
        sess.email = sess.email or (status or {}).get("email") or ""
        if account_id_is_extra(sess.account_id):
            cdir = accounts.config_dir(sess.account_id)
            if cdir:
                try:
                    # The login rewrites the account's .claude.json; put the shared MCP list back.
                    accounts.sync_shared_config(Path(cdir))
                except Exception as exc:
                    print(f"[account-login] {sess.account_id}: MCP mirror after login failed: {exc!r}")
        print(f"[account-login] {sess.account_id}: logged in"
              + (f" as {sess.email}" if sess.email else ""))
        if on_success is not None:
            try:
                res = on_success(sess.account_id)
                if asyncio.iscoroutine(res):
                    await res
            except Exception as exc:
                print(f"[account-login] {sess.account_id}: post-login hook failed: {exc!r}")
    _drop(sess)
    return sess


async def log_out(account_id: str) -> None:
    """Sign a subscription out: the CLI's own `auth logout`, minus its side effect.

    The CLI deletes the whole credentials file, and with it `mcpOAuth` — the sign-ins of the MCP servers,
    which belong to the machine and are mirrored from `main` to every account (measured, CLI 2.1.354).
    They are put back. A CLI that is missing or fails still leaves the slot signed out here."""
    if not _known_account(account_id):
        raise LoginError(f"unknown account {account_id!r}")
    # A sign-in waiting for its code would put a login back after this one is gone.
    for sess in [s for s in _sessions.values() if s.account_id == account_id]:
        sess.state = "cancelled"
        _drop(sess)
    path = Path(accounts.creds_path(account_id))
    try:
        mcp = json.loads(path.read_text(encoding="utf-8")).get("mcpOAuth")
    except Exception:
        mcp = None
    cli = cli_binary()
    if cli:
        try:
            proc = await asyncio.create_subprocess_exec(
                cli, "auth", "logout", env=account_env(account_id), start_new_session=True,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                await asyncio.wait_for(proc.wait(), timeout=EXCHANGE_WAIT_SEC)
            except asyncio.TimeoutError:
                _kill(proc)
        except Exception as exc:
            print(f"[account-login] {account_id}: `claude auth logout` failed: {exc!r}")
    if mcp:
        fsutil.atomic_write(path, json.dumps({"mcpOAuth": mcp}, indent=2), 0o600)
    else:
        path.unlink(missing_ok=True)
    invalidate_status(account_id)
    print(f"[account-login] {account_id}: signed out")


def account_id_is_extra(account_id: str) -> bool:
    return bool(account_id) and account_id != accounts.MAIN_ID


def cancel(login_id: str) -> bool:
    sess = _sessions.get(login_id)
    if sess is None:
        return False
    sess.state = "cancelled"
    _drop(sess)
    print(f"[account-login] {sess.account_id}: sign-in cancelled")
    return True


__all__ = [
    "LoginError", "LoginSession", "cli_binary", "account_env", "account_config_dir",
    "auth_status", "cached_status", "needs_login", "invalidate_status",
    "start", "submit", "get", "cancel", "clean_code", "log_out",
]
