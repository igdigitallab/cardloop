"""device_login — sign Codex or Grok in from the cockpit, on whatever device the operator holds.

Both CLIs print an address and a short code: open the page anywhere, type the code, and the CLI on the
server finishes by itself. The cockpit only shows the two and waits (the UI polls `get`).

Codex has a second way, `mode="link"`: OpenAI's code page is off until the ChatGPT account allows it
(Settings → Security → device code), and a workspace admin can forbid it. The ordinary link then works from
any device too: the browser ends on http://localhost:<port>/auth/callback?…, which opens nothing there
because the listener is on THIS server, and the operator pastes that address back (`finish_link`).

An abandoned or refused sign-in never touches the login that was there (measured: codex-cli 0.180.0, grok
1.0.116). Claude's own flow, where the code travels the other way, is account_login.py.
"""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlsplit

import codex_accounts
import codex_engine
import grok_engine
import grok_jsonl

SESSION_TTL_SEC = 900.0          # both providers let a code live for about 15 minutes
START_WAIT_SEC = 25.0
_KEEP_SEC = 120.0                # a finished session stays readable for the poll that reports it

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_GROK_URL_RE = re.compile(r"https://(?:[a-z0-9-]+\.)*x\.ai/\S+")
_GROK_CODE_RE = re.compile(r"\b[A-Z0-9]{4}-[A-Z0-9]{4}\b")


class LoginError(RuntimeError):
    """A sign-in that cannot start or go on; the text is for the operator."""


@dataclass
class Session:
    provider: str
    account: str
    mode: str                    # "code" | "link"
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    started: float = field(default_factory=time.monotonic)
    url: str = ""
    user_code: str = ""
    state: str = "waiting"       # waiting | done | failed | cancelled
    error: str = ""
    email: str = ""
    task: "asyncio.Task | None" = None

    def public(self) -> "dict[str, Any]":
        return {"login_id": self.id, "provider": self.provider, "account": self.account, "mode": self.mode,
                "url": self.url, "user_code": self.user_code, "state": self.state, "error": self.error,
                "email": self.email, "expires_in": max(0, int(self.started + SESSION_TTL_SEC - time.monotonic()))}


_sessions: "dict[str, Session]" = {}

# Set by the web layer: called with (provider, account) after a sign-in succeeded.
on_success: "Callable[[str, str], Awaitable[None]] | None" = None


def get(login_id: str) -> "Session | None":
    return _sessions.get(login_id)


async def start(provider: str, account: str, mode: str = "code") -> Session:
    """Start a sign-in and return once its address (and code) are known."""
    run = {"codex": _codex, "grok": _grok}.get(provider)
    if run is None:
        raise LoginError(f"{provider!r} has no sign-in of this kind")
    if mode not in ("code", "link") or (mode == "link" and provider != "codex"):
        raise LoginError(f"unknown sign-in mode {mode!r}")
    sess = Session(provider, account, mode)
    older = [s for s in _sessions.values() if (s.provider, s.account) == (provider, account)]
    ready: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
    # Known before the first await: a second window starting now has to see this one.
    sess.task = asyncio.create_task(_run(sess, run, ready, older))
    _sessions[sess.id] = sess
    try:
        await asyncio.wait_for(asyncio.shield(ready), START_WAIT_SEC)
    except asyncio.TimeoutError:
        await cancel(sess.id)
        raise LoginError(f"{provider} gave no sign-in address within {int(START_WAIT_SEC)}s") from None
    print(f"[device-login] {provider}/{account}: sign-in started ({mode}, session {sess.id})")
    return sess


async def _run(sess: Session, provider_flow, ready: "asyncio.Future[None]", older: "list[Session]") -> None:
    try:
        for other in older:
            await cancel(other.id)
        await asyncio.wait_for(provider_flow(sess, ready), SESSION_TTL_SEC)
        sess.state = "done"
        print(f"[device-login] {sess.provider}/{sess.account}: signed in as {sess.email or 'unknown'}")
        if on_success is not None:
            await on_success(sess.provider, sess.account)
    except asyncio.CancelledError:
        sess.state = "cancelled"
        raise
    except asyncio.TimeoutError:
        sess.state, sess.error = "failed", "the code expired — start again"
    except Exception as exc:
        if sess.state != "done":                 # a failing hook does not undo a login that worked
            sess.state, sess.error = "failed", str(exc) or type(exc).__name__
        print(f"[device-login] {sess.provider}/{sess.account}: {exc!r}")
    finally:
        if not ready.done():
            ready.set_exception(LoginError(sess.error or (
                "replaced by a newer sign-in" if sess.state == "cancelled" else "no sign-in address was offered")))
            ready.exception()                    # nobody may be waiting any more; do not log it as lost
        asyncio.get_running_loop().call_later(_KEEP_SEC, _sessions.pop, sess.id, None)


async def cancel_for(provider: str, account: str) -> None:
    """End every sign-in waiting for this account: approved later, it would put a login back."""
    for sess in [s for s in _sessions.values() if (s.provider, s.account) == (provider, account)]:
        await cancel(sess.id)


async def cancel(login_id: str) -> bool:
    sess = _sessions.get(login_id)
    if sess is None or sess.task is None or sess.task.done():
        return False
    sess.task.cancel()
    await asyncio.wait({sess.task}, timeout=10)
    return True


# ── Codex ────────────────────────────────────────────────────────────────────────────────────

async def _codex(sess: Session, ready: "asyncio.Future[None]") -> None:
    codex = codex_engine.client(account=sess.account)
    handle = None
    try:
        await codex.__aenter__()
        if sess.mode == "link":
            handle = await codex.login_chatgpt()
            sess.url = handle.auth_url
        else:
            handle = await codex.login_chatgpt_device_code()
            sess.url, sess.user_code = handle.verification_url, handle.user_code
        ready.set_result(None)
        result = await handle.wait()
        if not result.success:
            raise LoginError(result.error or "Codex did not finish the sign-in")
        handle = None
    finally:
        if handle is not None:
            try:
                await asyncio.wait_for(handle.cancel(), 5)
            except Exception:
                pass
        await codex.close()
    who = codex_accounts.identity(sess.account)
    if not who["signed_in"]:
        raise LoginError("Codex reported success but wrote no login")
    sess.email = who["email"]


async def finish_link(login_id: str, pasted: str) -> None:
    """Deliver the address the operator's browser ended on to the listener on this server.

    Only the query travels: host and port come from the sign-in we started, so a pasted address cannot
    point the cockpit at anything else."""
    import aiohttp
    sess = _sessions.get(login_id)
    if sess is None or sess.mode != "link" or sess.state != "waiting":
        raise LoginError("this sign-in is no longer active — start again")
    target = urlsplit(parse_qs(urlsplit(sess.url).query).get("redirect_uri", [""])[0])
    try:
        got = urlsplit(pasted.strip())
        same = got.path == target.path and got.port == target.port and got.hostname in ("localhost", "127.0.0.1")
    except ValueError:
        same = False
    if not same or not ({"code", "error"} & set(parse_qs(got.query))):
        raise LoginError(f"that is not the address: it starts with http://{target.netloc}{target.path}?code=")
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
            base = f"http://127.0.0.1:{target.port}"
            async with http.get(f"{base}{target.path}?{got.query}", allow_redirects=False) as r:
                if r.status >= 400:
                    raise LoginError(f"Codex refused that address (HTTP {r.status}) — start again")
                onward = urlsplit(r.headers.get("Location", ""))
            # The listener ends the sign-in when its own /success page is fetched, as a browser would.
            if onward.hostname in ("localhost", "127.0.0.1") and onward.port == target.port:
                async with http.get(f"{base}{onward.path}?{onward.query}", allow_redirects=False):
                    pass
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise LoginError(f"the sign-in on the server stopped waiting ({type(exc).__name__}) — start again") from exc


async def codex_logout(account: str) -> None:
    codex = codex_engine.client(account=account)
    try:
        await asyncio.wait_for(codex.__aenter__(), 30)       # a start can hang; close() below ends it
        await asyncio.wait_for(codex.logout(), 30)
    except Exception as exc:                     # a damaged auth.json is refused, and it has to go as well
        print(f"[device-login] codex/{account}: `logout` failed: {exc!r}")
    finally:
        await codex.close()
    (codex_accounts.home(account) / "auth.json").unlink(missing_ok=True)


# ── Grok ─────────────────────────────────────────────────────────────────────────────────────

def _grok_command() -> "tuple[str, dict, str]":
    binary = grok_engine.grok_bin()
    if not binary:
        raise LoginError("Grok CLI not found on this server — install it: curl -fsSL https://x.ai/cli/install.sh | bash")
    try:
        home = grok_engine.ensure_home(bin_path=binary)["home"]
    except (grok_engine.GrokUnavailableError, OSError) as exc:
        raise LoginError(str(exc)) from exc
    # From the home itself, never from a project: a repo's own .grok must not even be discovered.
    return binary, grok_engine.child_env(home, sandbox=False), str(home)


async def _grok(sess: Session, ready: "asyncio.Future[None]") -> None:
    binary, env, home = _grok_command()
    auth = Path(home) / "auth.json"
    before = grok_jsonl.read_small(auth, grok_engine.AUTH_MAX_BYTES)
    proc = await asyncio.create_subprocess_exec(
        binary, "login", "--device-auth", cwd=home, env=env, start_new_session=True,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    said = ""
    try:
        while chunk := await proc.stdout.read(4096):
            said = (said + _ANSI_RE.sub("", chunk.decode("utf-8", "replace")))[-8000:]
            if not ready.done():
                url, code = _GROK_URL_RE.search(said), _GROK_CODE_RE.search(said)
                if url and code:
                    sess.url, sess.user_code = url.group(0), code.group(0)
                    ready.set_result(None)
        if await proc.wait() != 0:
            raise LoginError(next((ln.strip()[:300] for ln in reversed(said.splitlines()) if ln.strip()),
                                  "Grok did not finish the sign-in"))
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if grok_jsonl.read_small(auth, grok_engine.AUTH_MAX_BYTES) == before:
        raise LoginError("Grok reported success but wrote no new login")     # never pin what was lying there
    facts = grok_engine.read_auth_facts(Path(home))
    if facts["email"] and facts["oidc_logins"] == 1:
        # The account this names becomes THE account of the cockpit (grok_engine._account_pin_problem).
        grok_engine.pin_account(facts["email"])
    problem = grok_engine._auth_problem(facts, Path(home))
    if problem:
        raise LoginError(problem)
    sess.email = facts["email"] or ""


async def grok_logout() -> None:
    binary, env, home = _grok_command()
    proc = await asyncio.create_subprocess_exec(
        binary, "logout", cwd=home, env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 30)
    except asyncio.TimeoutError:
        proc.kill()
        raise LoginError("Grok did not answer the sign-out within 30 s") from None
    if proc.returncode != 0:
        raise LoginError(out.decode("utf-8", "replace").strip()[-300:] or f"grok logout failed ({proc.returncode})")
    grok_engine.mark_signed_out()
