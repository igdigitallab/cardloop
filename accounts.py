"""Multiple Claude subscriptions, one cockpit.

The Claude CLI resolves its credentials from ``$CLAUDE_CONFIG_DIR/.credentials.json``
(default: ``~/.claude``). That env var is the ONLY reliable switch: a
``CLAUDE_CODE_OAUTH_TOKEN`` in the environment is silently ignored whenever a
credentials file exists next to it, so "just pass another token" would keep billing
the first account with no visible sign. Verified against the bundled CLI on 2026-08-20.

An extra account therefore gets its own config dir under ``~/.claude-accounts/<id>/``
holding only its own ``.credentials.json``; everything that must stay shared
(``projects/`` transcripts, ``skills/``, ``hooks/``, ``settings.json``, …) is symlinked
back to ``~/.claude``. That keeps session resume, chat history and the usage scanner
working across a switch — the transcript of a run on account #2 still lands in the one
shared ``~/.claude/projects/<slug>/``.

Safety rules baked in here:
  * ``main`` is virtual and always present. Selecting it injects NO env at all, so the
    default install behaves byte-for-byte as it did before this module existed.
  * A registered account whose config dir or credentials went missing degrades to
    ``main`` instead of taking every run down.
  * ``set_active`` refuses an account that does not validate, so a typo cannot silently
    redirect the whole cockpit.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

import fsutil

_HERE = Path(__file__).resolve().parent

# The always-present, never-registered account: whatever ~/.claude holds today.
MAIN_ID = "main"

# Directories/files an extra config dir must share with ~/.claude for history, skills,
# hooks and settings to behave identically on every account. `projects` is the load-bearing
# one: engine._transcript_exists() looks under ~/.claude/projects, so a non-shared projects
# dir would make session resume self-heal on wrong evidence.
SHARED_LINKS = (
    "projects", "sessions", "skills", "skills-lazy", "agents", "commands",
    "hooks", "plugins", "ide", "settings.json", "settings.local.json", "CLAUDE.md",
)

# Only `projects` is fatal enough to warn about loudly — the rest degrade gracefully.
CRITICAL_LINKS = ("projects",)

OFF_REASON = "turned off"

# How long before a login ends the menu, `doctor` and the push start saying so.
LOGIN_WARN_SEC = 3 * 86400


def accounts_root() -> Path:
    """Root for extra config dirs. Override with CLAUDE_ACCOUNTS_DIR (tests, odd setups)."""
    return Path(os.environ.get("CLAUDE_ACCOUNTS_DIR") or (Path.home() / ".claude-accounts"))


def main_config_dir() -> Path:
    """The config dir account `main` uses — CLAUDE_CONFIG_DIR if the operator set one, else ~/.claude.

    A chat on an extra account carries that account's dir in the same variable, and its shell hands it to
    `doctor` and `claude-acct`. That dir is the extra account, never `main`."""
    own = Path.home() / ".claude"
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if not env:
        return own
    extra = {Path(rec["config_dir"]).resolve() for rec in load_state()["accounts"].values()}
    return own if Path(env).resolve() in extra else Path(env)


def _state_path() -> Path:
    """data/accounts.json — same DATA resolution as modules.py."""
    data_env = os.environ.get("_CARDLOOP_DATA_DIR")
    if data_env:
        return Path(data_env) / "accounts.json"
    return _HERE / "data" / "accounts.json"


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def load_state() -> dict[str, Any]:
    """Read data/accounts.json. Missing/corrupt → the default single-account state.

    `off` (present only when non-empty) lists subscriptions the operator turned off. The default one is
    never among them, whatever the file says: there must always be one to run on."""
    p = _state_path()
    if not p.exists():
        return {"active": MAIN_ID, "accounts": {}}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {"active": MAIN_ID, "accounts": {}}
        accs = raw.get("accounts")
        if not isinstance(accs, dict):
            accs = {}
        clean: dict[str, dict] = {}
        for aid, rec in accs.items():
            if isinstance(aid, str) and aid != MAIN_ID and isinstance(rec, dict) and rec.get("config_dir"):
                clean[aid] = {
                    "label": str(rec.get("label") or aid),
                    "config_dir": str(rec["config_dir"]),
                }
        active = raw.get("active")
        if not isinstance(active, str) or (active != MAIN_ID and active not in clean):
            active = MAIN_ID
        state: dict[str, Any] = {"active": active, "accounts": clean}
        raw_off = raw.get("off")
        off = [a for a in ([MAIN_ID, *clean] if isinstance(raw_off, list) else []) if a in raw_off and a != active]
        if off:
            state["off"] = off
        gone = [a for a in raw["removed"] if isinstance(a, str) and a not in clean] \
            if isinstance(raw.get("removed"), list) else []
        if gone:
            state["removed"] = gone          # ids whose pins no longer count (live_pin)
        if isinstance(raw.get("main_label"), str) and raw["main_label"].strip():
            state["main_label"] = raw["main_label"].strip()
        return state
    except Exception:
        return {"active": MAIN_ID, "accounts": {}}


def _save_state(state: dict[str, Any]) -> None:
    """Atomically persist data/accounts.json (tmp + replace)."""
    p = _state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


# ---------------------------------------------------------------------------
# Lookup
# ---------------------------------------------------------------------------

def config_dir(account_id: str) -> "str | None":
    """Config dir for an account. None for `main` — meaning "inject no env override"."""
    if not account_id or account_id == MAIN_ID:
        return None
    rec = load_state()["accounts"].get(account_id)
    return rec["config_dir"] if rec else None


def creds_path(account_id: str) -> str:
    """Path to that account's .credentials.json (main honours CLAUDE_CREDENTIALS_PATH)."""
    if not account_id or account_id == MAIN_ID:
        override = os.environ.get("CLAUDE_CREDENTIALS_PATH", "")
        if override:
            return os.path.expanduser(override)
        return str(main_config_dir() / ".credentials.json")
    cdir = config_dir(account_id)
    return str(Path(cdir) / ".credentials.json") if cdir else ""


def is_off(account_id: str, state: "dict | None" = None) -> bool:
    """Did the operator turn this subscription off? Its files and login stay on disk."""
    return account_id in (state or load_state()).get("off", ())


def live_pin(account_id: "str | None") -> "str | None":
    """A chat's or project's pin as it counts now: a pin on a subscription that is off, or was removed, is
    no pin.

    The record itself is left alone, so turning the subscription back on restores every pin."""
    if not account_id:
        return None
    state = load_state()
    return None if is_off(str(account_id), state) or account_id in state.get("removed", ()) else account_id


def active_id() -> str:
    """The account every new run should use. Degrades to `main` if the selection broke — unless `main` is
    off: then the broken account stays, and the run fails naming the subscription that needs a login."""
    state = load_state()
    aid = state["active"]
    if aid == MAIN_ID:
        return MAIN_ID
    ok, reason = _validate(aid, state)
    if not ok:
        if is_off(MAIN_ID, state):
            return aid
        print(f"[accounts] active account {aid!r} unusable ({reason}) — falling back to {MAIN_ID}")
        return MAIN_ID
    return aid


def resolve(project_account: "str | None" = None) -> str:
    """Which account a run should use: project override → global active → main.

    A project may be pinned to one subscription while the rest of the cockpit uses another.
    An override naming an account that is gone or not logged in does NOT fail the run — it
    falls through to the global choice, and `inspect()` still shows the operator why.
    """
    project_account = live_pin(project_account)
    if project_account:
        ok, reason = _validate(project_account)
        if ok:
            return project_account
        print(f"[accounts] project override {project_account!r} unusable ({reason}) — "
              f"falling back to the global account")
    return active_id()


def env_overrides(account_id: "str | None" = None) -> dict[str, str]:
    """Env additions that bind a run to an account.

    `main` (or anything unusable) → {} — no CLAUDE_CONFIG_DIR is set and the CLI behaves
    exactly as it does on a single-account install.
    """
    aid = account_id if account_id is not None else active_id()
    if aid == MAIN_ID:
        return {}
    state = load_state()
    ok, reason = _validate(aid, state)
    if not ok:
        if is_off(MAIN_ID, state) and aid in state["accounts"]:
            print(f"[accounts] {aid!r} unusable ({reason}) and {MAIN_ID} is off — nothing to fall back to")
            return {"CLAUDE_CONFIG_DIR": state["accounts"][aid]["config_dir"]}
        print(f"[accounts] {aid!r} unusable ({reason}) — running on {MAIN_ID}")
        return {}
    cdir = Path(state["accounts"][aid]["config_dir"])
    sync_shared_config(cdir)
    return {"CLAUDE_CONFIG_DIR": str(cdir)}


# ---------------------------------------------------------------------------
# Shared config mirroring (MCP)
# ---------------------------------------------------------------------------
# `.claude.json` and `.credentials.json` CANNOT be symlinked like the rest of SHARED_LINKS:
# they carry the per-account identity (`oauthAccount`, `claudeAiOauth`) that the whole
# multi-account feature exists to keep apart. But two keys inside them are NOT identity —
# they are machine-wide tooling:
#   * `.claude.json` -> `mcpServers`   (which MCP servers exist)
#   * `.credentials.json` -> `mcpOAuth` (their per-server OAuth tokens)
# Without mirroring, a cockpit session on an extra account starts with ZERO MCP servers —
# no mail, no webmail, no ticktick, no canva — and the failure is silent: the tools simply
# are not in the prompt, which reads to the agent like "the mail service is broken".
# Verified 2026-08-30: `claude mcp list` под work выдавал "No MCP servers configured".


def _main_state_file() -> Path:
    """Where the CLI keeps `mcpServers` for account `main`.

    A default install puts it at ~/.claude.json (NOT inside ~/.claude); an operator who
    exported CLAUDE_CONFIG_DIR gets it inside that dir instead. Try the dir first.
    """
    inside = main_config_dir() / ".claude.json"
    return inside if inside.exists() else (Path.home() / ".claude.json")


def _merge_key(dst_path: Path, src: dict, key: str, *, mirror: bool) -> bool:
    """Write src[key] into dst_path[key]. Returns True if the file was rewritten.

    mirror=True  — dst becomes an exact copy of src[key] (main is the source of truth).
    mirror=False — union, src wins on conflicts, dst-only entries survive (tokens).
    Atomic (tmp+rename), 0600, and never touches any other key in the file.
    """
    want = src.get(key)
    if not isinstance(want, dict) or not want:
        return False
    try:
        dst = json.loads(dst_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    have = dst.get(key) if isinstance(dst.get(key), dict) else {}
    merged = dict(want) if mirror else {**have, **want}
    if merged == have:
        return False
    dst[key] = merged
    try:
        fsutil.atomic_write(dst_path, json.dumps(dst, indent=2), 0o600)
    except Exception as exc:
        print(f"[accounts] could not sync {key} into {dst_path}: {exc!r}")
        return False
    return True


def sync_shared_config(cdir: Path) -> list[str]:
    """Mirror machine-wide MCP config from `main` into an extra account's config dir.

    Cheap and idempotent: reads two small JSON files and writes only on an actual diff,
    so it is safe to call on every turn. Returns the names of the keys it rewrote.
    """
    done: list[str] = []
    try:
        main_state = json.loads(_main_state_file().read_text(encoding="utf-8"))
    except Exception:
        main_state = {}
    try:
        main_creds = json.loads((main_config_dir() / ".credentials.json").read_text(encoding="utf-8"))
    except Exception:
        main_creds = {}
    # mcpServers: main is the source of truth — a server deleted there must not linger here.
    if _merge_key(cdir / ".claude.json", main_state, "mcpServers", mirror=True):
        done.append("mcpServers")
    # mcpOAuth: never delete — this account may have authenticated a server on its own.
    if _merge_key(cdir / ".credentials.json", main_creds, "mcpOAuth", mirror=False):
        done.append("mcpOAuth")
    if done:
        print(f"[accounts] synced {', '.join(done)} from main into {cdir}")
    return done


# ---------------------------------------------------------------------------
# Validation & inspection
# ---------------------------------------------------------------------------

def _validate(account_id: str, state: "dict | None" = None) -> "tuple[bool, str]":
    """(usable?, reason). Usable = registered, not turned off, dir present, credentials readable."""
    st = state or load_state()
    if is_off(account_id, st):
        return False, OFF_REASON
    if account_id == MAIN_ID:
        return True, ""
    rec = st["accounts"].get(account_id)
    if not rec:
        return False, "not registered"
    cdir = Path(rec["config_dir"])
    if not cdir.is_dir():
        return False, f"config dir missing ({cdir})"
    cfile = cdir / ".credentials.json"
    if not cfile.exists():
        return False, "not logged in yet (no .credentials.json)"
    try:
        oauth = json.loads(cfile.read_text(encoding="utf-8")).get("claudeAiOauth") or {}
    except Exception as exc:
        return False, f"credentials unreadable ({exc.__class__.__name__})"
    if not oauth.get("accessToken"):
        return False, "credentials have no accessToken"
    return True, ""


def validate(account_id: str) -> "tuple[bool, str]":
    """Public form of the usability check: (usable?, human-readable reason)."""
    return _validate(account_id)


def _links_ok(cdir: Path) -> "tuple[bool, list[str]]":
    """Do the critical shared paths resolve back into the main config dir?"""
    main = main_config_dir().resolve()
    broken: list[str] = []
    for name in CRITICAL_LINKS:
        target = cdir / name
        try:
            if not target.exists() or target.resolve() != (main / name).resolve():
                broken.append(name)
        except Exception:
            broken.append(name)
    return (not broken), broken


def inspect(account_id: str) -> dict[str, Any]:
    """Everything the UI/doctor needs about one account. Never raises, never logs a token."""
    state = load_state()
    is_main = account_id == MAIN_ID
    rec = None if is_main else state["accounts"].get(account_id)
    cdir = main_config_dir() if is_main else (Path(rec["config_dir"]) if rec else None)
    ok, reason = _validate(account_id, state)
    info: dict[str, Any] = {
        "id": account_id,
        "label": (state.get("main_label", "Main") if is_main else (rec["label"] if rec else account_id)),
        "config_dir": str(cdir) if cdir else "",
        "is_main": is_main,
        "active": state["active"] == account_id,
        "ok": ok,
        "reason": reason,
        "off": is_off(account_id, state),
        "email": "",
        "plan": "",
        "expires_at": None,
        "shared_ok": True,
        "shared_broken": [],
    }
    if cdir and not is_main:
        shared_ok, broken = _links_ok(cdir)
        info["shared_ok"], info["shared_broken"] = shared_ok, broken
    if not cdir or not (ok or info["off"]):
        return info
    try:
        oauth = json.loads((cdir / ".credentials.json").read_text(encoding="utf-8")).get("claudeAiOauth") or {}
        info["plan"] = str(oauth.get("subscriptionType") or "")
        exp = oauth.get("expiresAt")
        if isinstance(exp, (int, float)):
            info["expires_at"] = int(exp / 1000)
    except Exception:
        pass
    # The account's email lives in the CLI's own state file, not in the credentials. Its
    # location follows CLAUDE_CONFIG_DIR when one is set, but a default install keeps it at
    # ~/.claude.json (NOT inside ~/.claude) — try both rather than showing a blank main account.
    # Only `main` may fall back to ~/.claude.json — for an extra account that file belongs to a
    # DIFFERENT subscription, and showing its email here would label the account with the wrong
    # identity, which is exactly the mistake this whole feature exists to prevent.
    candidates = [cdir / ".claude.json"] + ([Path.home() / ".claude.json"] if is_main else [])
    for state_file in candidates:
        try:
            acc = json.loads(state_file.read_text(encoding="utf-8")).get("oauthAccount") or {}
            if acc.get("emailAddress"):
                info["email"] = str(acc["emailAddress"])
                break
        except Exception:
            continue
    return info


def login_deadline(account_id: str) -> "float | None":
    """Unix time this login stops working for good, or None when the CLI did not write it.

    The access token (`expiresAt`) lapses every few hours and the CLI renews it; the refresh token's
    deadline is about a month after the sign-in, does not move, and only a new sign-in resets it."""
    try:
        oauth = json.loads(Path(creds_path(account_id)).read_text(encoding="utf-8"))["claudeAiOauth"]
        return float(oauth["refreshTokenExpiresAt"]) / 1000 if oauth["accessToken"] else None
    except Exception:
        return None


def login_ends_soon(account_id: str) -> bool:
    deadline = login_deadline(account_id)
    return deadline is not None and deadline - time.time() <= LOGIN_WARN_SEC


def _identity(account_id: str) -> "tuple[str, str] | None":
    """Whose login a slot holds: (account uuid, organization uuid), or None when it is signed out, turned
    off or the files do not say.

    Both halves matter. One person's own plan and their seat in a Team share the account uuid and
    have separate limits; only the pair names a subscription."""
    cdir = config_dir(account_id)
    if (account_id != MAIN_ID and not cdir) or is_off(account_id):
        return None
    state_file = Path(cdir) / ".claude.json" if cdir else _main_state_file()
    try:
        login = json.loads(Path(creds_path(account_id)).read_text(encoding="utf-8"))["claudeAiOauth"]
        # A lapsed login leaves its name in the state file: a slot without a token spends nothing.
        if not login["accessToken"]:
            return None
        named = login if login.get("accountUuid") else \
            json.loads(state_file.read_text(encoding="utf-8"))["oauthAccount"]
        pair = (named["accountUuid"], named["organizationUuid"])
    except Exception:
        return None
    return pair if all(isinstance(x, str) and x for x in pair) else None


def twin_of(account_id: str) -> str:
    """Another slot signed in to the SAME subscription, or "".

    claude.ai approves whoever is signed in to the browser, so signing an extra slot in with the
    main account's session succeeds: two rows, two tokens, one limit."""
    who = _identity(account_id)
    if who is None:
        return ""
    ids = [MAIN_ID, *sorted(load_state()["accounts"])]
    return next((other for other in ids if other != account_id and _identity(other) == who), "")


def list_accounts(*, include_off: bool = False) -> list[dict[str, Any]]:
    """All selectable accounts, `main` first. `same_login_as` names the earlier row a slot shares its
    subscription with ("" when it has its own), so a repeated number never reads as a second plan.

    A subscription that is turned off is not selectable: only the manager, `doctor` and `claude-acct` ask
    for it."""
    rows = [inspect(aid) for aid in (MAIN_ID, *sorted(load_state()["accounts"]))]
    rows = [r for r in rows if include_off or not r["off"]]
    seen: dict[tuple[str, str], str] = {}
    for row in rows:
        who = _identity(row["id"])
        row["same_login_as"] = seen.setdefault(who, row["id"]) if who else ""
        if row["same_login_as"] == row["id"]:
            row["same_login_as"] = ""
    return rows


# ---------------------------------------------------------------------------
# Mutation
# ---------------------------------------------------------------------------

def set_active(account_id: str) -> "tuple[bool, str]":
    """Switch every subsequent run to this account. Refuses an account that won't work."""
    state = load_state()
    ok, reason = _validate(account_id, state)
    if not ok:
        return False, reason
    state["active"] = account_id
    _save_state(state)
    print(f"[accounts] active account → {account_id}")
    return True, ""


def rename(account_id: str, label: str) -> "tuple[bool, str]":
    """Change only the name. Pins and the login directory keep the original id."""
    state = load_state()
    if account_id == MAIN_ID and account_id not in state.get("removed", ()):
        state["main_label"] = label
    elif account_id in state["accounts"]:
        state["accounts"][account_id]["label"] = label
    else:
        return False, "not registered"
    _save_state(state)
    return True, ""


def set_off(account_id: str, off: bool) -> "tuple[bool, str]":
    """Turn a subscription off (or back on): out of every menu, never a fallback, its pins ignored.

    Nothing is deleted and no chat or project record is rewritten (see `live_pin`)."""
    state = load_state()
    if account_id != MAIN_ID and account_id not in state["accounts"]:
        return False, "not registered"
    if off and account_id == state["active"]:
        return False, "this is the default subscription — make another one the default first"
    others = [a for a in state.pop("off", []) if a != account_id]
    if not off:                    # "Turn on" from a window that has not heard of the removal yet
        state["removed"] = [a for a in state.get("removed", []) if a != account_id]
    if off or others:
        state["off"] = others + ([account_id] if off else [])
    _save_state(state)
    print(f"[accounts] {account_id} turned {'off' if off else 'on'}")
    return True, ""


def register(account_id: str, label: str, cdir: str) -> "tuple[bool, str]":
    """Add/update an extra account. The dir must exist; credentials may come later (login)."""
    if not account_id or account_id == MAIN_ID:
        return False, f"id must be non-empty and not {MAIN_ID!r}"
    if not all(c.isalnum() or c in "-_" for c in account_id):
        return False, "id may only contain letters, digits, '-' and '_'"
    p = Path(os.path.expanduser(cdir))
    if not p.is_dir():
        return False, f"config dir does not exist: {p}"
    state = load_state()
    state["accounts"][account_id] = {"label": label or account_id, "config_dir": str(p)}
    _save_state(state)
    return True, ""


def slug(label: str, fallback: str, taken: "set[str]") -> str:
    """An account id (a folder name) from what the operator typed, not in `taken`."""
    base = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:32].strip("-") or fallback
    aid, n = base, 2
    while aid in taken:
        aid, n = f"{base}-{n}", n + 1
    return aid


def has_login(account_id: str) -> bool:
    """Is there a token in this slot's credentials file? (Not: does the plan behind it still serve.)"""
    try:
        path = Path(creds_path(account_id))
        return bool(json.loads(path.read_text(encoding="utf-8"))["claudeAiOauth"]["accessToken"])
    except Exception:
        return False


def is_removed(account_id: str) -> bool:
    """`main` is the plain ~/.claude and has no record to delete: removed = off, plus this mark. The
    manager stops listing it, and the next subscription added takes its place.

    A mark, not "off and signed out": a keychain login (macOS) leaves no file to look at."""
    return account_id in load_state().get("removed", ())


def add(label: str) -> str:
    """A new, signed-out slot named by the operator; returns its id."""
    label = label.strip()[:40]
    if is_removed(MAIN_ID):
        state = load_state()
        state["removed"] = [a for a in state["removed"] if a != MAIN_ID]
        state["off"] = [a for a in state.get("off", []) if a != MAIN_ID]
        _save_state({**state, "main_label": label or "Main"})
        return MAIN_ID
    # A folder that still holds a login (removed in a terminal, files left) must not lend it to a new slot.
    lent = {p.parent.name for p in accounts_root().glob("*/.credentials.json")}
    aid = slug(label, "claude", {MAIN_ID, *load_state()["accounts"], *lent})
    cdir, _ = scaffold(aid)
    ok, reason = register(aid, label or aid, str(cdir))
    if not ok:
        raise ValueError(reason)
    return aid


def unregister(account_id: str) -> "tuple[bool, str]":
    """Forget an account (its config dir and credentials are left on disk, untouched). `main` has no
    record: it is marked removed and turned off (`is_removed`)."""
    state = load_state()
    if account_id == MAIN_ID:
        if state["active"] == MAIN_ID:
            return False, "this is the default subscription — make another one the default first"
        state["removed"] = [*(a for a in state.get("removed", []) if a != MAIN_ID), MAIN_ID]
        state["off"] = [*(a for a in state.get("off", []) if a != MAIN_ID), MAIN_ID]
        _save_state(state)
        return True, ""
    if account_id not in state["accounts"]:
        return False, "not registered"
    if state["active"] == account_id and is_off(MAIN_ID, state):
        return False, f"this is the default subscription and {MAIN_ID} is off — make another one the default first"
    state["accounts"].pop(account_id)
    state["removed"] = [*state.get("removed", []), account_id]
    if is_off(account_id, state):          # or a slot registered under this id later would start off
        state["off"].remove(account_id)
    if state["active"] == account_id:
        state["active"] = MAIN_ID
    _save_state(state)
    return True, ""


def scaffold(account_id: str) -> "tuple[Path, list[str]]":
    """Create ~/.claude-accounts/<id>/ with the shared paths symlinked to ~/.claude.

    Returns (dir, linked_names). Never touches ~/.claude itself, and never overwrites an
    existing entry inside the new dir — re-running is safe.
    """
    cdir = accounts_root() / account_id
    cdir.mkdir(parents=True, exist_ok=True)
    os.chmod(cdir, 0o700)
    main = main_config_dir()
    linked: list[str] = []
    for name in SHARED_LINKS:
        src, dst = main / name, cdir / name
        if not src.exists() or dst.exists() or dst.is_symlink():
            continue
        try:
            dst.symlink_to(src)
            linked.append(name)
        except Exception as exc:
            print(f"[accounts] could not link {name}: {exc!r}")
    # A brand-new profile has no MCP at all until this runs (see sync_shared_config).
    sync_shared_config(cdir)
    return cdir, linked


def summary_for_prompt() -> str:
    """One short line for logs/diagnostics — never includes tokens."""
    aid = active_id()
    if aid == MAIN_ID:
        return "account=main"
    info = inspect(aid)
    return f"account={aid}" + (f" ({info['email']})" if info["email"] else "")


def touched_at() -> float:
    """mtime of accounts.json — lets callers cheaply notice an external switch."""
    try:
        return _state_path().stat().st_mtime
    except Exception:
        return 0.0


__all__ = [
    "MAIN_ID", "SHARED_LINKS", "accounts_root", "main_config_dir", "load_state",
    "sync_shared_config",
    "config_dir", "creds_path", "active_id", "env_overrides", "inspect", "list_accounts", "twin_of",
    "add", "rename", "slug", "has_login", "is_removed", "set_active", "set_off", "is_off", "live_pin", "login_deadline", "login_ends_soon",
    "register", "unregister", "scaffold", "summary_for_prompt", "touched_at",
    "resolve", "validate",
]
