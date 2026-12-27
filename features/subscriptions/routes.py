"""features/subscriptions/routes.py — /api/subscriptions (cookie-gated like every /api/ path).

Every verb answers with the fresh overview, so the window never shows a state it guessed. Signing in to
Claude stays on /api/accounts/{id}/login: there the code travels from the browser to the server."""
from __future__ import annotations

from typing import Any

from aiohttp import web

import account_login
import accounts
import codex_accounts
import codex_engine
import device_login
import fsutil
import grok_engine
from features.subscriptions import logic

PROVIDERS = ("claude", "codex", "grok")


class Refused(Exception):
    """The operator asked for something that would leave the cockpit without a subscription, or nonsense."""


def _ok(result: "tuple[bool, str]") -> None:
    if not result[0]:
        raise Refused(result[1])


async def after_change(ctx: dict, provider: str, account: str) -> None:
    """A login appeared, went or became the default: nothing cached about the old one may be shown or used."""
    if provider == "claude":
        import webapp
        await webapp._evict_after_login(account, ctx)
    elif provider == "codex":
        codex_engine.reset_cache()
    else:
        grok_engine.reset_cache()


async def _body(req: web.Request) -> "dict[str, Any]":
    try:
        body = await req.json()
    except Exception:
        body = None
    return body if isinstance(body, dict) else {}


def _target(req: web.Request) -> "tuple[str, str]":
    provider, account = req.match_info["provider"], req.match_info["account"]
    ids = {"claude": lambda: {accounts.MAIN_ID, *accounts.load_state()["accounts"]},
           "codex": lambda: {codex_accounts.MAIN_ID, *codex_accounts.load_state()["accounts"]},
           "grok": lambda: {"main"}}.get(provider)
    if provider == "codex" and not codex_engine.codex_enabled() or provider == "grok" and not grok_engine.grok_enabled():
        raise Refused(f"{provider!r} is not switched on in this cockpit")     # its login may serve other programs
    if ids is None or account not in ids():
        raise Refused(f"no such subscription: {provider}/{account}")
    return provider, account


async def _overview(ctx: dict, **extra: Any) -> web.Response:
    return web.json_response({"providers": await logic.overview(ctx), **extra})


def _verb(handler):
    async def run(req: web.Request) -> web.Response:
        # JSON only: these requests delete logins, and a page on a sibling subdomain carries the SameSite
        # cookie. A plain form cannot send this type, and a script that does is stopped by the preflight.
        if req.method == "POST" and req.content_type != "application/json":
            return web.json_response({"error": "this endpoint takes application/json only"}, status=415)
        try:
            return await handler(req)
        except (Refused, device_login.LoginError, account_login.LoginError, codex_engine.CodexUnavailableError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
    run.__name__, run.__doc__ = handler.__name__, handler.__doc__
    return run


@_verb
async def api_subscriptions(req: web.Request) -> web.Response:
    """Every subscription by provider: `{providers:[{id,enabled,reason,can_add,rows:[…]}]}`."""
    return await _overview(req.app["ctx"])


@_verb
async def api_subscription_add(req: web.Request) -> web.Response:
    """`{label}` → a new signed-out slot; answers `added` (its id) for the sign-in that follows."""
    provider, label = req.match_info["provider"], str((await _body(req)).get("label") or "").strip()
    if provider == "claude":
        added = accounts.add(label)
    elif provider == "codex" and codex_engine.codex_enabled():
        added = codex_accounts.add(label)
    elif provider == "grok" and grok_engine.grok_enabled():
        added = "main"
    else:
        raise Refused(f"{provider!r} is not switched on in this cockpit")
    return await _overview(req.app["ctx"], added=added)


@_verb
async def api_subscription_rename(req: web.Request) -> web.Response:
    """Change the display name only. Every chat keeps its pick and every limit stays with its login."""
    value = (await _body(req)).get("label")
    label = value.strip() if isinstance(value, str) else ""
    if not label or len(label) > 40 or not label.isprintable():
        raise Refused("Use a name with 1 to 40 printable characters.")
    provider, account = _target(req)
    ctx = req.app["ctx"]
    if provider == "claude":
        _ok(accounts.rename(account, label))
    elif provider == "codex":
        _ok(codex_accounts.rename(account, label))
    else:
        if not grok_engine.read_auth_facts(grok_engine.grok_home(ctx))["oidc"]:
            raise Refused("no such Grok subscription")
        fsutil.atomic_write(logic.grok_label_path(ctx), label)
    return await _overview(ctx)


@_verb
async def api_subscription_default(req: web.Request) -> web.Response:
    """Everything of this provider without a pick of its own runs on this subscription from the next turn."""
    provider, account = _target(req)
    if provider == "claude":
        _ok(accounts.set_active(account))
    elif provider == "codex":
        _ok(codex_accounts.set_active(account))
        codex_engine.reset_cache()
    return await _overview(req.app["ctx"])


@_verb
async def api_subscription_off(req: web.Request) -> web.Response:
    """`{off: bool}` (Claude) → out of every menu, never a fallback, its picks ignored; or back on."""
    provider, account = _target(req)
    off = (await _body(req)).get("off")
    if provider != "claude" or not isinstance(off, bool):
        raise Refused("expected {off: true|false} for a Claude subscription")
    # Nothing is evicted: the account is part of the live-client fingerprint, so each chat moves with its
    # next turn, and a turn or a background shell already running finishes where it started.
    _ok(accounts.set_off(account, off))
    return await _overview(req.app["ctx"])


async def _log_out(ctx: dict, provider: str, account: str) -> None:
    await device_login.cancel_for(provider, account)
    if provider == "claude":
        await account_login.log_out(account)
    elif provider == "codex":
        await device_login.codex_logout(account)
    else:
        await device_login.grok_logout()
        # Unlike Claude and Codex, Grok has no signed-out slot. The next login starts with a fresh name.
        logic.grok_label_path(ctx).unlink(missing_ok=True)
    await after_change(ctx, provider, account)


@_verb
async def api_subscription_logout(req: web.Request) -> web.Response:
    """Delete this login from the server. The slot stays and can be signed in again."""
    provider, account = _target(req)
    await _log_out(req.app["ctx"], provider, account)
    return await _overview(req.app["ctx"])


async def _drop_pins(ctx: dict, account: str, field: str = "account") -> None:
    """A removed subscription is nobody's pick any more. Left in the records, the picks of a removed `main`
    would move to whatever subscription is added in its place."""
    import webapp
    async with webapp._chats_lock():
        chats = webapp._load_chats(ctx)
        picked = [c for entry in chats.values() for c in entry.get("chats", []) if c.get(field) == account]
        for chat in picked:
            before = dict(chat)
            del chat[field]
            if field == "codex_account":
                webapp._mark_provider_switch(before, chat)
            chat["runtime_revision"] = chat.get("runtime_revision", 0) + 1
        if picked:
            webapp._save_chats(ctx, chats)
    if field != "account":
        return
    projects = [t for t in ctx["topics"].values() if t.get("account") == account]
    for topic in projects:
        topic["account"] = None
    if projects:
        ctx["save_topics"]()


@_verb
async def api_subscription_remove(req: web.Request) -> web.Response:
    """Sign out and take the subscription off the list. Chats and conversations stay."""
    provider, account = _target(req)
    ctx = req.app["ctx"]
    if provider != "grok" and account == (accounts if provider == "claude" else codex_accounts).load_state()["active"]:
        raise Refused("this is the default subscription — make another one the default first")
    await _log_out(ctx, provider, account)
    if provider == "codex":
        _ok(codex_accounts.forget(account))
        await _drop_pins(ctx, account, "codex_account")
    elif provider == "claude":
        _ok(accounts.unregister(account))
        await _drop_pins(ctx, account)
    return await _overview(ctx)


@_verb
async def api_subscription_login(req: web.Request) -> web.Response:
    """`{mode?: "code"|"link"}` (Codex, Grok) → `{login_id, url, user_code, state, …}`; poll it below."""
    provider, account = _target(req)
    sess = await device_login.start(provider, account, str((await _body(req)).get("mode") or "code"))
    return web.json_response(sess.public())


def _session(req: web.Request) -> device_login.Session:
    sess = device_login.get(req.match_info["login_id"])
    if sess is None:
        raise Refused("this sign-in is no longer active — start again")
    return sess


@_verb
async def api_subscription_login_state(req: web.Request) -> web.Response:
    """Where a sign-in stands: `state` = waiting | done | failed | cancelled."""
    return web.json_response(_session(req).public())


@_verb
async def api_subscription_login_link(req: web.Request) -> web.Response:
    """`{url}` → the address the browser ended on, for a Codex sign-in started with `mode: "link"`."""
    sess = _session(req)
    await device_login.finish_link(sess.id, str((await _body(req)).get("url") or ""))
    return web.json_response(sess.public())


@_verb
async def api_subscription_login_cancel(req: web.Request) -> web.Response:
    """Stop waiting. The login that was there before stays."""
    await device_login.cancel(req.match_info["login_id"])
    return web.json_response({"ok": True})


def add_routes(app: web.Application) -> None:
    app.router.add_get("/api/subscriptions", api_subscriptions)
    app.router.add_get("/api/subscriptions/login/{login_id}", api_subscription_login_state)
    app.router.add_post("/api/subscriptions/login/{login_id}/link", api_subscription_login_link)
    app.router.add_post("/api/subscriptions/login/{login_id}/cancel", api_subscription_login_cancel)
    app.router.add_post("/api/subscriptions/{provider}", api_subscription_add)
    app.router.add_post("/api/subscriptions/{provider}/{account}/rename", api_subscription_rename)
    app.router.add_post("/api/subscriptions/{provider}/{account}/default", api_subscription_default)
    app.router.add_post("/api/subscriptions/{provider}/{account}/off", api_subscription_off)
    app.router.add_post("/api/subscriptions/{provider}/{account}/logout", api_subscription_logout)
    app.router.add_post("/api/subscriptions/{provider}/{account}/remove", api_subscription_remove)
    app.router.add_post("/api/subscriptions/{provider}/{account}/login", api_subscription_login)
