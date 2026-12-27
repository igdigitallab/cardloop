"""How full a chat's context is, and where its colours and compaction points lie (spec-102).

Every engine and `webapp.py` answer that question here, so one chat looks the same on every engine:

- the policy: `cost_caps`, `compact_at`, `reading` (the flat `ContextReading` fields that go out in
  `context` events, `result` frames and history responses), `early_due`;
- the `/compact` command: `is_compact_command`, `compact_focus`;
- the store of the last measured size per session, for what an engine's own files cannot answer:
  `remember`, `recall`, `model_limits`, `limits_for`, `drop` (`<data>/context_readings.json`).

It is a LEAF: standard library only, nothing of ours is imported, so any module may import it without
a cycle. The environment is read at CALL time: bot.py imports modules before it parses `.env`.

The store holds numbers and ids, never text, and keeps raw facts only. The policy is applied when a
reading is built, so a chat moved between cloud and local gets the right thresholds. A corrupt file
is an empty store, and no store function raises: a meter must never fail a turn.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

# Fractions of the way to automatic compaction. The arithmetic below is done in whole percents, so
# no float rounding can move a threshold by one token.
WARN_FRACTION, RED_FRACTION, EARLY_FRACTION = 0.80, 0.95, 0.85
CLAUDE_COMPACT_BUFFER = 33_000
CODEX_EARLY_PERCENT = 80            # of the reported window: the unit of Codex's own setting

_WARN_PCT, _RED_PCT, _EARLY_PCT = (round(f * 100) for f in (WARN_FRACTION, RED_FRACTION, EARLY_FRACTION))
_NO_POINT_PCT = 95                  # the base when no compaction point is known: this much of the window
_CLAUDE_MIN_WINDOW = 100_000        # the CLI raises any smaller window to this, so below it we know nothing
_GROK_COMPACT_PCT = 80
_EARLY_GROWTH_PCT = 25              # early compaction waits until this much of `compact_at` was added


# ───────────────────────────── values ──────────────────────────────────────────────────────────
def _count(value: object) -> "int | None":
    """A token count: a non-negative int. bool is not an int here."""
    return value if type(value) is int and value >= 0 else None


def _size(value: object) -> "int | None":
    """A window or a threshold: a positive int."""
    return value if type(value) is int and value > 0 else None


def _ceil_pct(base: int, pct: int) -> int:
    return (base * pct + 99) // 100


# ───────────────────────────── policy ──────────────────────────────────────────────────────────
def _env_tokens(default: int, *names: str) -> int:
    """The first of `names` that is set to a positive integer, else `default`."""
    for name in names:
        try:
            value = int(os.environ.get(name) or "")
        except ValueError:
            continue
        if value > 0:
            return value
    return default


def cost_caps() -> "tuple[int, int, int]":
    """The operator's cost limits for a cloud Claude chat: (yellow, red, early compaction)."""
    return (_env_tokens(500_000, "CONTEXT_WARN_AT", "CONTEXT_WARN_YELLOW"),
            _env_tokens(700_000, "CONTEXT_WARN_RED"),
            _env_tokens(750_000, "CONTEXT_ROTATE_AT"))


def compact_at(provider: str, window: "int | None") -> "int | None":
    """Where the engine compacts by itself, computed from its window. None = unknown."""
    w = _size(window)
    if w is None:
        return None
    if provider == "codex":
        # Codex reports 95 % of the model's window and compacts at 90 % of it: reported * 18/19
        return (w * 36 + 19) // 38
    if provider == "grok":
        return w * _GROK_COMPACT_PCT // 100
    if provider == "claude" and w >= _CLAUDE_MIN_WINDOW:
        return w - CLAUDE_COMPACT_BUFFER
    return None


def reading(provider: str, tokens: "int | None", window: "int | None", *, compact: "int | None" = None,
            local: bool = False, fixed: "int | None" = None, approx: bool = False) -> dict:
    """The `ContextReading` of one chat, identical in shape for every engine.

    `compact` is the engine's own compaction point; it wins over the computed one and never exceeds
    the window. `fixed` is what compaction cannot remove: when known, the colours and the early
    point measure the way from it to the compaction point, not from zero. `local` marks a
    Claude-harness chat on a local model: no cost limits for it."""
    tokens, window = _count(tokens), _size(window)
    # only the Claude harness (cloud or local) can tell which part compaction cannot remove
    fixed = _count(fixed) if provider == "claude" else None
    point = warn = red = early = basis = None
    if window is not None:
        own = _size(compact)
        point = min(own, window) if own is not None else compact_at(provider, window)
        base = point if point is not None else round(window * _NO_POINT_PCT / 100)
        low = fixed if fixed is not None and fixed < base else 0
        warn = low + _ceil_pct(base - low, _WARN_PCT)
        red = low + _ceil_pct(base - low, _RED_PCT)
        early = (window * CODEX_EARLY_PERCENT // 100 if provider == "codex"
                 else low + (base - low) * _EARLY_PCT // 100)
        basis = "capacity"
    if provider == "claude" and not local:
        cap_warn, cap_red, cap_early = cost_caps()
        if warn is None or cap_warn < warn:
            warn, basis = cap_warn, "cost"
        red = cap_red if red is None else min(red, cap_red)
        early = cap_early if early is None else min(early, cap_early)
    return {
        "context_tokens": tokens,
        "context_window": window,
        "context_compact_at": point,
        "context_early_at": early,
        "context_warn_at": warn,
        "context_warn_red": red,
        "context_warn_basis": basis,
        "context_fixed": fixed,
        "context_approx": bool(approx) and tokens is not None,
    }


def early_due(tokens: "int | None", *, early_at: "int | None", compact_at: "int | None",
              after_compact: "int | None" = None, fixed: "int | None" = None) -> bool:
    """Whether "Compact early" acts now: the chat is at `early_at` AND has grown by a quarter of
    `compact_at` since the last compaction (or, before the first one, over `fixed`). Without the
    second half a small window would compact again after every answer. Unknown values are False."""
    size, early, point = _count(tokens), _size(early_at), _size(compact_at)
    if size is None or early is None or point is None:
        return False
    since = _size(after_compact) or _size(fixed) or 0
    return size >= early and size - since >= point * _EARLY_GROWTH_PCT // 100


# ───────────────────────────── the /compact command ────────────────────────────────────────────
def is_compact_command(text: "str | None") -> bool:
    """True for a `/compact` prompt (with or without instructions after it)."""
    if not isinstance(text, str):
        return False
    words = text.split(maxsplit=1)
    return bool(words) and words[0] == "/compact"


def compact_focus(text: "str | None") -> str:
    """What follows `/compact`, stripped; "" when there is nothing or it is not that command."""
    if not is_compact_command(text):
        return ""
    words = text.split(maxsplit=1)
    return words[1].strip() if len(words) > 1 else ""


# ───────────────────────────── store ───────────────────────────────────────────────────────────
STORE_NAME = "context_readings.json"
MAX_SESSIONS = 800
_LOCK = threading.Lock()
# Ids only: session, thread and model ids have no spaces, so no sentence can get into the file.
_ID_RE = re.compile(r"[A-Za-z0-9._:/@+\[\]-]{1,200}")
_PROVIDER_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_LIMITS = ("window", "compact", "fixed")


def _ident(value: object) -> "str | None":
    return value if isinstance(value, str) and _ID_RE.fullmatch(value) else None


def _key(provider: object, ident: object) -> "str | None":
    if not isinstance(provider, str) or not _PROVIDER_RE.fullmatch(provider) or _ident(ident) is None:
        return None
    return f"{provider}:{ident}"


def _model_key(provider: object, model: object, local: bool) -> "str | None":
    """A local and a cloud model of one name have different windows. `#` is in no id, so the
    suffix cannot collide with a model name."""
    key = _key(provider, model)
    return f"{key}#local" if key and local else key


def _store_path(data_dir: "Path | str | None") -> "Path | None":
    # an empty value must not turn into "./context_readings.json"
    return Path(data_dir) / STORE_NAME if data_dir else None


def _clean_limits(raw: dict) -> dict:
    ts = raw.get("ts")
    return {"window": _size(raw.get("window")), "compact": _size(raw.get("compact")),
            "fixed": _count(raw.get("fixed")), "ts": ts if type(ts) in (int, float) else 0}


def _clean_session(raw: dict) -> "dict | None":
    tokens = _count(raw.get("tokens"))
    if tokens is None:
        return None
    return {"tokens": tokens, **_clean_limits(raw), "approx": raw.get("approx") is True,
            "model": _ident(raw.get("model")), "local": raw.get("local") is True,
            "after_compact": _size(raw.get("after_compact"))}


def _load(path: Path) -> dict:
    """The store, rebuilt field by field: whatever else a damaged or edited file holds is left out."""
    store: dict = {"sessions": {}, "models": {}}
    try:
        raw = json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        return store
    for section, clean in (("sessions", _clean_session), ("models", _clean_limits)):
        entries = raw.get(section) if isinstance(raw, dict) else None
        if not isinstance(entries, dict):
            continue
        for key, value in entries.items():
            name = key.removesuffix("#local") if section == "models" else key
            provider, _, ident = name.partition(":")
            if _key(provider, ident) is None or not isinstance(value, dict):
                continue
            entry = clean(value)
            if entry is not None:
                store[section][key] = entry
    return store


def _save(path: Path, store: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".context_readings-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(store, f, separators=(",", ":"))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _inherit(given: dict, *older: "dict | None") -> dict:
    """Fill the unknown limits of `given` from older records, first one first. A compaction point is
    only carried over to the window it was measured on."""
    out = dict(given)
    for old in older:
        if not old:
            continue
        if out["window"] is None:
            out["window"] = old.get("window")
        if out["compact"] is None and old.get("window") in (None, out["window"]):
            out["compact"] = old.get("compact")
        if out["fixed"] is None:
            out["fixed"] = old.get("fixed")
    return out


def remember(data_dir: "Path | str | None", provider: str, session_id: "str | None", *, tokens: "int | None",
             window: "int | None" = None, compact: "int | None" = None, fixed: "int | None" = None,
             approx: bool = False, model: "str | None" = None, local: bool = False,
             after_compact: "int | None" = None) -> None:
    """Keep the last measured size of a session and the limits seen for its model.

    A `tokens` that is not a positive int changes nothing: a stopped turn must not overwrite a good
    reading with 0. A limit this call does not know keeps the value last known for the same model
    and backend. `after_compact`, the size right after the last compaction, stays until a later call
    gives a new one."""
    try:
        path, count = _store_path(data_dir), _size(tokens)
        if path is None or count is None:
            return
        skey, model, local = _key(provider, session_id), _ident(model), local is True
        given = {"window": _size(window), "compact": _size(compact), "fixed": _count(fixed)}
        with _LOCK:
            store = _load(path)
            now = time.time()
            previous = store["sessions"].get(skey) if skey else None
            # limits count only for the same model and backend; a call that names no model keeps it
            same = previous if (previous and previous["local"] is local
                                and model in (None, previous["model"])) else None
            model = model or (same or {}).get("model")
            mkey = _model_key(provider, model, local)
            known = store["models"].get(mkey) if mkey else None
            changed = False
            if mkey and any(v is not None for v in given.values()):
                store["models"][mkey] = {**_inherit(given, known), "ts": now}
                changed = True
            if skey:
                # `fixed` depends on the project as well as the model, so a session takes only its own
                limits = _inherit(given, same, known and {**known, "fixed": None})
                sessions = store["sessions"]
                sessions[skey] = {
                    "tokens": count, **limits, "approx": approx is True, "model": model, "local": local,
                    "after_compact": _size(after_compact) or (previous or {}).get("after_compact"), "ts": now}
                excess = len(sessions) - MAX_SESSIONS
                if excess > 0:
                    oldest = sorted((k for k in sessions if k != skey), key=lambda k: sessions[k]["ts"])
                    for k in oldest[:excess]:
                        del sessions[k]
                changed = True
            if changed:
                _save(path, store)
    except Exception as exc:  # noqa: BLE001 - a meter must never fail a turn
        print(f"[context-meter] could not store a reading: {exc!r}")


def recall(data_dir: "Path | str | None", provider: str, session_id: "str | None") -> "dict | None":
    """The raw facts last stored for a session (`tokens`, `window`, `compact`, `fixed`, `approx`,
    `model`, `local`, `after_compact`, `ts`), or None.

    Its limits belong to the model and backend it names: ask `limits_for`, do not read them here."""
    try:
        path, key = _store_path(data_dir), _key(provider, session_id)
        if path is None or key is None:
            return None
        with _LOCK:
            return _load(path)["sessions"].get(key)
    except Exception as exc:  # noqa: BLE001
        print(f"[context-meter] could not read a reading: {exc!r}")
        return None


def model_limits(data_dir: "Path | str | None", provider: str, model: "str | None",
                 local: bool = False) -> "dict | None":
    """The last `window`, `compact` and `fixed` seen for a model on that backend, or None."""
    try:
        path, key = _store_path(data_dir), _model_key(provider, model, local is True)
        if path is None or key is None:
            return None
        with _LOCK:
            entry = _load(path)["models"].get(key)
        return {name: entry[name] for name in _LIMITS} if entry else None
    except Exception as exc:  # noqa: BLE001
        print(f"[context-meter] could not read model limits: {exc!r}")
        return None


def limits_for(data_dir: "Path | str | None", provider: str, session_id: "str | None",
               model: "str | None", local: bool = False) -> "dict | None":
    """The `window`, `compact` and `fixed` that hold for this session under this model and backend:
    the session's own where it was measured on them, else the model's, else None.

    The one way to take limits for a reading, so a chat that switched model or backend never gets
    the old ones."""
    record = recall(data_dir, provider, session_id)
    own = None
    if record and record["model"] == _ident(model) and record["local"] is (local is True):
        own = {name: record[name] for name in _LIMITS}
    of_model = model_limits(data_dir, provider, model, local)
    found = _inherit(own, of_model) if own else of_model
    return found if found and any(v is not None for v in found.values()) else None


def drop(data_dir: "Path | str | None", provider: str, session_id: "str | None") -> int:
    """Forget a session's reading (spec-098). Returns how many entries went; idempotent."""
    try:
        path, key = _store_path(data_dir), _key(provider, session_id)
        if path is None or key is None:
            return 0
        with _LOCK:
            store = _load(path)
            if store["sessions"].pop(key, None) is None:
                return 0
            _save(path, store)
            return 1
    except Exception as exc:  # noqa: BLE001
        print(f"[context-meter] could not drop a reading: {exc!r}")
        return 0
