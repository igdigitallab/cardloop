"""Per-transcript stats for the Claude session list, cached across requests.

The session list shows, for each of a project's newest transcripts, a message count and the last
assistant turn (context size, time, cache-hit %). Both need a pass over the whole file, and
transcripts run to hundreds of MB: a cold cockpit load, where every open project tab asks for its
list at once, used to parse gigabytes of JSONL and hold every other request for minutes.

A transcript is append-only JSONL, so this module remembers how far it has read each file and,
once the file has grown, parses only the new complete lines. A file that shrank, was replaced, or
changed without growing is scanned again from the start.

The state also keeps what the context meter needs (spec-102): each native compaction with the
real size of the first request after it, and the lifetime of the last prompt-cache write.

Blocking IO: call from an executor, never on the event loop.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

# path -> {"ino", "size", "mtime_ns", "offset", "state", "result"}. Entries are replaced, never
# mutated, so a reader on another thread always sees a consistent one.
_CACHE: dict[str, dict] = {}
_CACHE_MAX = 5000

_loads = json.loads


def _empty_state() -> dict:
    # ⚠️ Copied shallowly and shared between threads: the list, its dicts and "summaries" are
    # replaced, never changed in place.
    return {"count": 0, "context_tokens": 0, "ts_ms": None, "pct": None,
            "compactions": [], "summaries": {}, "compacted": False, "ttl": None}


def _empty_result() -> dict:
    return {"message_count": 0, "context_tokens": 0, "last_turn_at_ms": None, "last_cache_hit_pct": None,
            "compactions": [], "compacted_since_reply": False, "cache_ttl_sec": None}


def _num(v) -> int:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def cache_ttl_sec(usage) -> "int | None":
    """How long the prompt cache written by one request lives: 3600 or 300 s, None when the usage
    object shows no cache write (the last known value then still holds)."""
    written = usage.get("cache_creation") if isinstance(usage, dict) else None
    if not isinstance(written, dict):
        return None
    if _num(written.get("ephemeral_1h_input_tokens")) > 0:
        return 3600
    if _num(written.get("ephemeral_5m_input_tokens")) > 0:
        return 300
    return None


def _ts_ms(raw) -> "int | None":
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.rstrip("Z"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _apply(state: dict, raw: bytes) -> None:
    """Fold one transcript line into `state` (in place)."""
    line = raw.strip()
    if b'"compact_boundary"' in line:
        _apply_compact(state, line)
        return
    if not line or (b'"message"' not in line and b'"assistant"' not in line):
        return
    try:
        o = _loads(line.decode("utf-8", "replace"))
    except ValueError:
        return
    if not isinstance(o, dict):
        return
    msg = o.get("message")
    if isinstance(msg, dict) and msg.get("role") in ("user", "assistant"):
        state["count"] += 1
    if o.get("isCompactSummary"):
        _apply_summary(state, o)
    if o.get("type") != "assistant":
        return
    u = msg.get("usage") if isinstance(msg, dict) else None
    if not isinstance(u, dict):
        u = {}
    fresh = _num(u.get("input_tokens"))
    read = _num(u.get("cache_read_input_tokens"))
    prompt = fresh + read + _num(u.get("cache_creation_input_tokens"))
    if prompt:
        state["context_tokens"] = prompt
        state["compacted"] = False
        last = state["compactions"][-1] if state["compactions"] else None
        if last is not None and last["post_real"] is None:
            state["compactions"] = [*state["compactions"][:-1], {**last, "post_real": prompt}]
        state["ttl"] = cache_ttl_sec(u) or state["ttl"]
    state["ts_ms"] = _ts_ms(o.get("timestamp"))
    # Hit ratio counts the read side only; cache_creation is the write side.
    state["pct"] = round(read / (read + fresh) * 100) if read + fresh > 0 else None


def _int_or_none(v) -> "int | None":
    return v if type(v) is int and v >= 0 else None


def _str_or_none(v) -> "str | None":
    return v if isinstance(v, str) and v else None


def _apply_compact(state: dict, line: bytes) -> None:
    """A native compaction's boundary line: from here the session goes on from the summary, so its
    context is the size the CLI reported after compacting. A `/compact` turn writes no assistant
    line at all, and without this the size stayed at the last pre-compaction turn — the meter and
    the warning banners came back a second after every compaction (the post-turn history read)."""
    try:
        o = _loads(line.decode("utf-8", "replace"))
    except ValueError:
        return
    if not isinstance(o, dict) or o.get("subtype") != "compact_boundary" or o.get("isSidechain"):
        return
    meta = o.get("compactMetadata")
    meta = meta if isinstance(meta, dict) else {}
    post = _int_or_none(meta.get("postTokens"))
    if post is not None:
        state["context_tokens"] = post
    state["compacted"] = True
    uuid = _str_or_none(o.get("uuid"))
    segment = meta.get("preservedSegment")
    anchor = _str_or_none(segment.get("anchorUuid")) if isinstance(segment, dict) else None
    state["compactions"] = [*state["compactions"], {
        "uuid": uuid,
        # without a preserved segment the summary is linked by its parentUuid (either order)
        "anchor": anchor or state["summaries"].get(uuid),
        "trigger": _str_or_none(meta.get("trigger")),
        "pre": _int_or_none(meta.get("preTokens")),
        "post_cli": post,
        "post_real": None,
        "ms": _int_or_none(meta.get("durationMs")),
        "ts": _str_or_none(o.get("timestamp")),
    }]


def _apply_summary(state: dict, o: dict) -> None:
    """A compaction's summary line, which may come before or after its boundary."""
    uuid, parent = _str_or_none(o.get("uuid")), _str_or_none(o.get("parentUuid"))
    if not uuid or not parent:
        return
    for i, c in enumerate(state["compactions"]):
        if c["uuid"] == parent:
            if c["anchor"] is None:
                state["compactions"] = [*state["compactions"][:i], {**c, "anchor": uuid},
                                        *state["compactions"][i + 1:]]
            return
    state["summaries"] = {**state["summaries"], parent: uuid}


def _result(state: dict, mtime: float) -> dict:
    ts_ms = state["ts_ms"]
    if ts_ms is None and state["pct"] is not None:
        ts_ms = int(mtime * 1000)  # an assistant turn without a parseable timestamp
    return {"message_count": state["count"], "context_tokens": state["context_tokens"],
            "last_turn_at_ms": ts_ms, "last_cache_hit_pct": state["pct"],
            "compactions": state["compactions"], "compacted_since_reply": state["compacted"],
            "cache_ttl_sec": state["ttl"]}


def _copy(result: dict) -> dict:
    """The caller's own copy: the cached lists are never handed out."""
    return {**result, "compactions": [dict(c) for c in result["compactions"]]}


def stats(path: "str | Path") -> dict:
    """{message_count, context_tokens, last_turn_at_ms, last_cache_hit_pct, compactions,
    compacted_since_reply, cache_ttl_sec} of one transcript.

    message_count     — lines whose `message.role` is user or assistant.
    context_tokens    — prompt tokens of the last assistant turn that reported usage
                        (input + cache_read + cache_creation); 0 if none.
    last_turn_at_ms   — the last assistant line's `timestamp`, or the file mtime when that
                        turn has usage but no parseable timestamp; None without an assistant turn.
    last_cache_hit_pct — round(cache_read / (cache_read + input) * 100) of the last assistant
                        line; None when it has no usage.
    compactions       — one dict per native compaction, oldest first: uuid (the boundary line's),
                        anchor (the summary line's uuid), trigger, pre, post_cli (the CLI's
                        `postTokens`), post_real (prompt tokens of the first request after it),
                        ms, ts (the boundary's ISO timestamp). Unknown values are None.
    compacted_since_reply — no request was made since the last compaction, so context_tokens is
                        the CLI's `postTokens`, which leaves out instructions, tools and memory.
    cache_ttl_sec     — 3600 or 300 from the last request that wrote the prompt cache, else None.
    Never raises; a missing or unreadable file is empty stats.
    """
    key = str(path)
    try:
        st = os.stat(key)
    except OSError:
        return _empty_result()
    ent = _CACHE.get(key)
    if ent is not None and ent["ino"] == st.st_ino and ent["size"] == st.st_size \
            and ent["mtime_ns"] == st.st_mtime_ns:
        return _copy(ent["result"])
    try:
        with open(key, "rb") as f:
            state, offset = _empty_state(), 0
            if ent is not None and ent["ino"] == st.st_ino and st.st_size > ent["size"] \
                    and 0 < ent["offset"] <= st.st_size:
                # Grown in place: resume after the last complete line, provided the byte before it
                # is still the newline it was (a cheap check that the file was not replaced).
                f.seek(ent["offset"] - 1)
                if f.read(1) == b"\n":
                    state, offset = dict(ent["state"]), ent["offset"]
            f.seek(offset)
            tail = b""
            for raw in f:
                if raw.endswith(b"\n"):
                    _apply(state, raw)
                    offset += len(raw)
                else:
                    tail = raw  # a line still being written: counted now, re-read next time
    except OSError:
        return _empty_result()
    final = state
    if tail:
        final = dict(state)
        _apply(final, tail)
    result = _result(final, st.st_mtime)
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[key] = {"ino": st.st_ino, "size": st.st_size, "mtime_ns": st.st_mtime_ns,
                   "offset": offset, "state": state, "result": result}
    return _copy(result)
