"""One row shape for three kinds of login. Reads only; the verbs are in routes.py."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import account_login
import accounts
import codex_accounts
import codex_engine
import grok_engine

NO_PINS = {"chats": 0, "projects": 0}


def subscription_pins(ctx: dict, field: str) -> "dict[str, dict[str, int]]":
    """{account id: {"chats": n, "projects": n}} — who picked a subscription explicitly. Raw records: the
    pins of a subscription that is off count too, they are what turning it on brings back."""
    import webapp
    pins: "dict[str, dict[str, int]]" = {}

    def add(account: Any, kind: str) -> None:
        if account:
            pins.setdefault(str(account), dict(NO_PINS))[kind] += 1

    chats = webapp._load_chats(ctx)
    for project in webapp._collect_projects(ctx):  # chats.json also keeps the chats of deleted projects
        if field == "account":
            add((ctx["topics"].get(project["session_key"]) or {}).get("account"), "projects")
        for chat in (chats.get(project["id"]) or {}).get("chats", []):
            add(chat.get(field), "chats")
    return pins


def _row(**given: Any) -> "dict[str, Any]":
    return {"label": "", "is_main": False, "default": False, "off": False, "signed_in": False, "email": "", "plan": "",
            "login_ends": None, "login_ends_soon": False, "problem": "", "twin": "", "pins": None, "limits": None,
            "stand_in": "", "standing_in": False,
            **given}


async def _claude(ctx: dict) -> "dict[str, Any]":
    import webapp
    pins = subscription_pins(ctx, "account")
    probe = ctx.get("account_auth_status")
    rows = []
    # accounts.active_id(): while an extra default cannot run, `main` runs its chats — unless it is off.
    fallback = "" if accounts.is_off(accounts.MAIN_ID) else accounts.inspect(accounts.MAIN_ID)["label"]
    for a in accounts.list_accounts(include_off=True):
        aid = a["id"]
        if accounts.is_removed(aid):
            continue
        signed_in = accounts.has_login(aid) if a["off"] or probe is None or not a["ok"] else \
            not account_login.needs_login(await probe(aid))     # a keychain login has no file to read
        ends = accounts.login_deadline(aid)
        cached = webapp._usage_cache if webapp._usage_cache.get("account") == aid else \
            {"data": (webapp._usage_cache_others.get(aid) or {}).get("limits")}
        rows.append(_row(
            id=aid, label=a["label"], is_main=a["is_main"], default=a["active"], off=a["off"],
            signed_in=signed_in, email=a["email"] if signed_in else "", plan=a["plan"] if signed_in else "",
            login_ends=datetime.fromtimestamp(ends, timezone.utc).isoformat() if ends and signed_in else None,
            login_ends_soon=signed_in and not a["off"] and accounts.login_ends_soon(aid),
            problem="" if a["ok"] or a["off"] or not signed_in else a["reason"],
            twin=a.get("same_login_as") or "", pins=pins.get(aid, dict(NO_PINS)),
            limits=None if a["off"] or not signed_in else cached["data"],
            stand_in=fallback if a["active"] and not a["is_main"] else "",
            standing_in=a["is_main"] and not a["active"] and accounts.active_id() == aid))
    return {"id": "claude", "enabled": True, "reason": "", "can_add": True, "rows": rows}


def _codex(ctx: dict) -> "dict[str, Any]":
    if not codex_engine.codex_enabled():
        return {"id": "codex", "enabled": False, "reason": "CODEX_ENABLED is not true in .env", "can_add": False, "rows": []}
    pins = subscription_pins(ctx, "codex_account")
    seen: "dict[str, str]" = {}
    rows = []
    for a in codex_accounts.list_accounts():
        limits = codex_engine.rate_limits_for_ui(ctx.get("DATA"), a["id"]) if a["signed_in"] else None
        twin = seen.setdefault(a["uid"], a["id"]) if a["uid"] else ""
        rows.append(_row(
            id=a["id"], label=a["label"], is_main=a["is_main"], default=a["active"], signed_in=a["signed_in"],
            email=a["email"], plan=(limits or {}).get("plan_type") or a["plan"],
            twin="" if twin == a["id"] else twin, pins=pins.get(a["id"], dict(NO_PINS)),
            limits=(limits or {}).get("limits")))
    return {"id": "codex", "enabled": True, "reason": "", "can_add": True, "rows": rows}


def grok_label_path(ctx: dict) -> Path:
    # The single Grok slot has no accounts registry. Keep its name separate from the CLI login and pin.
    return grok_engine.data_dir(ctx) / "grok_label.txt"


def grok_label(ctx: dict) -> str:
    try:
        return grok_label_path(ctx).read_text(encoding="utf-8").strip() or "Grok"
    except (OSError, UnicodeError):
        return "Grok"


def _grok(ctx: dict) -> "dict[str, Any]":
    if not grok_engine.grok_enabled():
        return {"id": "grok", "enabled": False, "reason": "GROK_ENABLED is not true in .env", "can_add": False, "rows": []}
    facts = grok_engine.read_auth_facts(grok_engine.grok_home(ctx))
    if not facts["oidc"]:
        return {"id": "grok", "enabled": True, "reason": "", "can_add": True, "rows": []}
    pin = grok_engine.read_account_pin(ctx)
    problem = grok_engine._auth_problem(facts) or (
        "this login was not made in the cockpit — log in again" if grok_engine.signed_out(ctx) else "") or (
        "the login names another account than the one this cockpit was signed in with — log in again"
        if pin and (facts["email"] or "").lower() != pin else "")
    # One Grok login per cockpit: its home also holds the sandbox profile and the conversations.
    return {"id": "grok", "enabled": True, "reason": "", "can_add": False, "rows": [_row(
        id="main", label=grok_label(ctx), is_main=True, default=True, signed_in=True, email=facts["email"] or "", problem=problem or "")]}


async def overview(ctx: dict) -> "list[dict[str, Any]]":
    return [await _claude(ctx), _codex(ctx), _grok(ctx)]
