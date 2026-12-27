"""codex_accounts — several ChatGPT subscriptions behind the cockpit's Codex, one of them the default.

An account is a CODEX_HOME that holds its own ``auth.json``:

  * ``main`` is virtual: the server's own Codex home (``$CODEX_HOME``, else ``~/.codex``). The
    ``codex`` command and everything else on this machine use the same login. It adds no environment,
    so an install that never opens the subscriptions window runs exactly as before.
  * an extra account is ``~/.codex-accounts/<id>/`` (``$CODEX_ACCOUNTS_DIR``) with a private
    ``auth.json``. Conversations stay shared: ``CODEX_SQLITE_HOME`` keeps every database in the main
    home and ``SHARED_LINKS`` point back to it, so a chat opens whichever account is the default
    (measured on codex-cli 0.180.0: same thread list, thread/read works, no database in the new home).

⚠️ One login lives in exactly one file. ChatGPT rotates refresh tokens, so a copied ``auth.json`` signs
its twin out at the first refresh: sign in again instead of copying.

Chats can select an account. Other turns run on the default. ``data/codex_accounts.json`` holds
``{"active": id, "accounts": {id: {"label": str}}, "hidden": true?, "main_label": str?}``; no token is ever written there.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

import accounts as _claude
import fsutil

MAIN_ID = "main"

# What a conversation needs to be readable from every account, plus the operator's own setup.
SHARED_LINKS = ("sessions", "archived_sessions", "shell_snapshots", "thread-writer-locks", "generated_images",
                "skills", "plugins", "prompts", "rules", "AGENTS.md", "config.toml")
_SHARED_DIRS = ("sessions", "archived_sessions", "shell_snapshots", "thread-writer-locks", "generated_images")


def main_home() -> Path:
    """CODEX_HOME as the Codex CLI resolves it: the env var, else ``~/.codex``."""
    raw = os.environ.get("CODEX_HOME", "").strip()
    return Path(os.path.expanduser(raw)) if raw else Path.home() / ".codex"


def accounts_root() -> Path:
    return Path(os.path.expanduser(os.environ.get("CODEX_ACCOUNTS_DIR") or str(Path.home() / ".codex-accounts")))


def _state_path() -> Path:
    return _claude._state_path().with_name("codex_accounts.json")


def load_state() -> "dict[str, Any]":
    try:
        raw = json.loads(_state_path().read_text(encoding="utf-8"))
    except Exception:
        raw = None
    raw = raw if isinstance(raw, dict) else {}
    recs = raw.get("accounts") if isinstance(raw.get("accounts"), dict) else {}
    known = {a: {"label": str(r.get("label") or a)} for a, r in recs.items()
             if a != MAIN_ID and valid_id(a) and isinstance(r, dict)}
    active = raw["active"] if isinstance(raw.get("active"), str) and raw["active"] in known else MAIN_ID
    state: dict[str, Any] = {"active": active, "accounts": known, "hidden": raw.get("hidden") is True and active != MAIN_ID}
    if isinstance(raw.get("main_label"), str) and raw["main_label"].strip():
        state["main_label"] = raw["main_label"].strip()
    return state


def _save_state(state: "dict[str, Any]") -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fsutil.atomic_write(path, json.dumps(state, ensure_ascii=False, indent=2), 0o600)


def valid_id(account_id: Any) -> bool:
    return (isinstance(account_id, str) and 0 < len(account_id) <= 40
            and all(c.isascii() and (c.isalnum() or c in "-_") for c in account_id))


def known(account_id: str) -> bool:
    return account_id == MAIN_ID or account_id in load_state()["accounts"]


def can_run(account_id: str) -> bool:
    """A pinned account must still be registered and signed in when a queued turn starts."""
    return valid_id(account_id) and known(account_id) and identity(account_id)["signed_in"]


def active_id() -> str:
    return load_state()["active"]


def home(account_id: str) -> Path:
    if account_id == MAIN_ID:
        return main_home()
    if not valid_id(account_id):
        raise ValueError(f"bad account id {account_id!r}")
    return accounts_root() / account_id


def env(account_id: "str | None" = None) -> "dict[str, str]":
    """What a Codex process needs to run on this account (None = the default). ``main`` -> {}."""
    aid = account_id or active_id()
    if aid == MAIN_ID:
        return {}
    _link(aid)
    return {"CODEX_HOME": str(home(aid)), "CODEX_SQLITE_HOME": str(main_home())}


def _link(account_id: str) -> None:
    """Point the shared parts of an extra home at the main one. Never replaces anything that exists."""
    mine, main = home(account_id), main_home()
    mine.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in SHARED_LINKS:
        src, dst = main / name, mine / name
        if os.path.lexists(dst):
            continue
        if name in _SHARED_DIRS:
            src.mkdir(parents=True, exist_ok=True)     # or the first conversation would land here instead
        elif not src.exists():
            continue
        dst.symlink_to(src)


def identity(account_id: str) -> "dict[str, Any]":
    """{signed_in, email, plan, uid} from auth.json. The id token is read, not verified: it only labels
    a row, Codex itself decides whether the login works."""
    out: "dict[str, Any]" = {"signed_in": False, "email": "", "plan": "", "uid": ""}
    try:
        raw = json.loads((home(account_id) / "auth.json").read_text(encoding="utf-8"))
        tokens = raw["tokens"]
        out["signed_in"] = bool(tokens["refresh_token"])
        body = tokens["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        auth = claims.get("https://api.openai.com/auth") or {}
        # The account id names a workspace, and colleagues in one Team share it: a seat is the pair.
        who = [str(auth.get("chatgpt_account_id") or tokens.get("account_id") or ""), str(auth.get("chatgpt_user_id") or "")]
        out.update(email=str(claims.get("email") or ""), plan=str(auth.get("chatgpt_plan_type") or ""),
                   uid="/".join(who) if all(who) else "")
    except Exception:
        pass
    return out


def login_key(account_id: "str | None" = None) -> str:
    """Names the login an account holds right now, "" when the file does not say: a reading taken under one
    key says nothing about the login that replaced it."""
    return identity(account_id or active_id())["uid"]


def list_accounts() -> "list[dict[str, Any]]":
    """`main` first, unless it was removed (hidden) and nobody signed it in again since."""
    state = load_state()
    rows = []
    for aid in (MAIN_ID, *sorted(state["accounts"])):
        who = identity(aid)
        if aid == MAIN_ID and state["hidden"] and not who["signed_in"]:
            continue
        rows.append({"id": aid, "label": state.get("main_label", "Main") if aid == MAIN_ID else state["accounts"][aid]["label"],
                     "is_main": aid == MAIN_ID, "active": aid == state["active"], **who})
    return rows


def add(label: str) -> str:
    """A new, signed-out account; returns its id. A removed `main` is brought back first: it is the
    home everything else on the server uses."""
    state = load_state()
    if state["hidden"] and not identity(MAIN_ID)["signed_in"]:
        _save_state({**state, "hidden": False, "main_label": label.strip()[:40] or "Main"})
        return MAIN_ID
    lent = {p.parent.name for p in accounts_root().glob("*/auth.json")}     # a login nobody lists any more
    aid = _claude.slug(label, "codex", {MAIN_ID, *state["accounts"], *lent})
    state["accounts"][aid] = {"label": label.strip()[:40] or aid}
    _link(aid)
    _save_state(state)
    return aid


def rename(account_id: str, label: str) -> "tuple[bool, str]":
    """Keep the same CODEX_HOME, login and limit history under a new display name."""
    state = load_state()
    if account_id == MAIN_ID and (not state["hidden"] or identity(account_id)["signed_in"]):
        state["main_label"] = label
    elif account_id in state["accounts"]:
        state["accounts"][account_id]["label"] = label
    else:
        return False, "not registered"
    _save_state(state)
    return True, ""


def set_active(account_id: str) -> "tuple[bool, str]":
    if not known(account_id):
        return False, "not registered"
    if not identity(account_id)["signed_in"]:
        return False, "not signed in"
    _save_state({**load_state(), "active": account_id})
    print(f"[codex-accounts] default account → {account_id}")
    return True, ""


def forget(account_id: str) -> "tuple[bool, str]":
    """Drop a signed-out account from the list. Its folder stays: rollouts are recorded by a path that
    runs through it, so deleting it would hide the conversations started there."""
    state = load_state()
    if not known(account_id):
        return False, "not registered"
    if account_id == state["active"]:
        return False, "this is the default account — make another one the default first"
    if account_id == MAIN_ID:
        state["hidden"] = True
        state.pop("main_label", None)
    else:
        state["accounts"].pop(account_id)
    _save_state(state)
    return True, ""
