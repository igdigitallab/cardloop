"""
e2e_fake_engine.py — deterministic scripted stand-in for engine.run_engine.

Used ONLY when E2E_FAKE_ENGINE=1 (see bot.py:_build_ctx). Wired into ctx["run_engine"]
after the real ctx is built, so it is a drop-in replacement everywhere the cockpit
reads ctx["run_engine"] (chat, cards, deferred runs) — no SDK, no network, no tokens.

Purpose (spec-072): let the E2E Playwright suite (tests/e2e/) drive a REAL cockpit
process end to end without depending on the Claude Agent SDK or a subscription.

Script selection is a marker substring in the prompt (checked in order below):
  "e2e:error" -> a single error event, no result (tests error rendering)
  "e2e:tool"  -> one Bash-shaped tool event + text + result (tests tool-row rendering)
  "e2e:notes" -> tool, a progress note, tool, the reply (tests that a note the model writes
                 between tool calls renders muted, in its place, live and after a reload)
  "e2e:toolonly" -> one Bash-shaped tool event + result and NO text (a turn the bus has to open
                 and close on its own: tests the run_start bookkeeping when the bus lags)
  "e2e:slow"  -> two text_delta events separated by a long silent gap (tests
                 mid-run reload / re-attach; the gap is what the heartbeat pump in
                 webapp.py's chat stream is designed to survive)
  "e2e:paths" -> a reply naming files in prose and in `code` (tests clickable paths in chat)
  "e2e:mermaid" -> a reply with two ```mermaid blocks, one with a $$math$$ label (tests that
                 mermaid + katex + dompurify render in the shipped bundle)
  "e2e:filedrop" -> drops a PNG and a PDF into COPS_MEDIA_DIR the way tools/cockpit-file does and
                 replies with their `attached file:` lines AND a trailing ```options picker (tests
                 that both become cards next to the picker, not dead text)
  "e2e:hold"  -> one delta, then the turn stays alive (running) for a long stretch
                 (tests composer/run-indicator state while a turn is genuinely in
                 flight — e.g. that Stop stays reachable)
  "e2e:text"  -> three text_delta chunks + a final text + result (tests plain
                 streaming: no duplicate/chopped bubbles)
  "e2e:limit" -> what a turn at a spent usage limit ends with: the CLI's sentence and a 429 result
                 that names the reset (tests the question "continue when it resets?")
  "e2e:bigctx" -> one reply at a 612K context (a session ready to compact)
  "e2e:compactfail" -> a compaction that fails: `compact_start`, a pause, `compact_failed`; the old
                 size stays (typed as `/compact e2e:compactfail` it is the manual one)
  "/compact"  -> what the real engine emits for a native /compact: `compact_start`, a pause, a
                 `compact` event (612K -> 72K; the CLI's own `postTokens` is 14K), a silent
                 stretch, then the CLI's transcript lines (boundary, summary, local-command
                 stdout) and a result that reports the size after it. Stop ends it in a
                 cancelled `compact_failed`
  "e2e:autocompact" -> tool, `compact_start`, a long pause, `compact`, then the answer
  anything else -> one short text + result (default ack, e.g. queued busy-path sends)

Context meter (spec-102): every script emits `context` events and puts the same reading on its
`result`; a new session is 42K and each further turn adds 3K. The transcript lines carry matching
usage, so a reload shows the same numbers. A compaction also does what the real engine does with
it: tells ctx["note_compaction"] and stores the new size.

Event schema mirrors engine.py's real contract exactly (see its "ENGINE" docstring):
  {"type": "text_delta", "text": str}
  {"type": "text",       "text": str}
  {"type": "tool",       "name": str, "input": dict}
  {"type": "context",    **ContextReading}
  {"type": "compact_start" | "compact" | "compact_failed", ...}
  {"type": "result",     "session_id": str|None, "cost_usd": float|None, **ContextReading, ...}
  {"type": "error",      "exc": BaseException}

Transcript bookkeeping: after each turn this ALSO appends a minimal, real-shaped SDK
transcript line pair to the same place the real SDK CLI writes conversation history
(~/.claude/projects/<slug>/<sid>.jsonl — see webapp.py:_sdk_sessions_dir). Without
this, GET /api/projects/{id}/session-history (webapp.py:api_project_session_history)
reads that file directly and returns `messages: []` for a fake session_id, and any
post-turn hydrate (queue drain, poll, reload after the turn ends) reconciles the
visible chat down to nothing — the live SSE buffer is only consulted while the turn
is still "running". This is pure local file I/O (no SDK call, no network, no tokens),
and it only ever touches a fake $HOME set up by the e2e harness (tests/e2e/conftest.py
overrides HOME for the whole subprocess) — never the operator's real ~/.claude/projects/.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import struct
import time
import uuid
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncGenerator

import context_meter
import ollama_backend

# Gap (seconds) between the two text_delta events in the "e2e:slow" scenario.
# Kept short by default so the local/CI suite stays fast; override via env if a
# test needs a longer silent stretch (e.g. to exercise CHAT_SSE_PING_SEC pings).
_SLOW_GAP_SEC = float(os.environ.get("E2E_SLOW_GAP_SEC", "3.0"))

# How long the "e2e:hold" scenario keeps the turn RUNNING after its first delta.
# Long enough for a Playwright test to reload mid-run, re-adopt the turn from /live
# and then poke at the composer while the server is unambiguously still busy.
_HOLD_SEC = float(os.environ.get("E2E_HOLD_SEC", "25.0"))

# Per-chunk delay for the "typing" feel in "e2e:text"/"e2e:tool". Also gives the
# busy-path scenario (two sends back-to-back) a real window where the session is
# genuinely still running when the second send arrives.
_DELTA_GAP_SEC = float(os.environ.get("E2E_DELTA_GAP_SEC", "0.3"))

# How long a scripted compaction runs: long enough for a test to see "compacting".
_COMPACT_SEC = float(os.environ.get("E2E_COMPACT_SEC", "2.0"))

# The context of the scripted sessions (spec-102): session id -> size of its last request.
_SIZE: "dict[str, int]" = {}
_JUST_COMPACTED: "set[str]" = set()     # the next request holds exactly the compacted size
_FIRST_TOKENS, _TURN_TOKENS = 42_000, 3_000
_BIG_TOKENS = 612_000
_COMPACTED_TOKENS = 72_000      # what the next request holds after a compaction
_CLI_POST_TOKENS = 14_000       # the CLI's own `postTokens`: the summary without the fixed part
_FIXED_TOKENS = _COMPACTED_TOKENS - _CLI_POST_TOKENS
_WINDOW, _LOCAL_WINDOW = 1_000_000, 131_072


def _usage(size: int) -> dict:
    """The usage of one request of `size` prompt tokens, as the CLI writes it."""
    return {"input_tokens": 12, "cache_creation_input_tokens": 988,
            "cache_read_input_tokens": size - 1_000, "output_tokens": 5,
            "cache_creation": {"ephemeral_1h_input_tokens": 988, "ephemeral_5m_input_tokens": 0}}


def _reading(size: int, model: "str | None", backend: str) -> dict:
    window = (ollama_backend.context_window(model) or _LOCAL_WINDOW) if backend else _WINDOW
    return context_meter.reading("claude", size, window, local=bool(backend), fixed=_FIXED_TOKENS)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class _Interrupt:
    """What Stop calls on the running client."""

    def __init__(self) -> None:
        self.stopped = asyncio.Event()

    async def interrupt(self) -> None:
        self.stopped.set()


async def _pause_stoppable(ctx: "dict | None", session_key: str, seconds: float) -> bool:
    """Wait `seconds`, as a running client a Stop can reach. True when stopped."""
    client, running = _Interrupt(), (ctx or {}).get("running")
    held = running is not None and running.get(session_key) is not None
    if held:
        running[session_key] = client
    try:
        await asyncio.wait_for(client.stopped.wait(), seconds)
        return True
    except asyncio.TimeoutError:
        return False
    finally:
        if held and running.get(session_key) is client:
            running[session_key] = True


def _compacted(ctx: "dict | None", session_key: str, sid: str, model: "str | None", backend: str,
               trigger: str, pre: int) -> "tuple[dict, str, str]":
    """Finish a scripted compaction as the real engine does. -> (the `compact` event, the uuid of
    the boundary line, the time of the boundary)."""
    at = _now_iso()              # the boundary's time, before the size is stored
    boundary, summary = str(uuid.uuid4()), str(uuid.uuid4())
    _SIZE[sid] = _COMPACTED_TOKENS
    _JUST_COMPACTED.add(sid)
    event = {"type": "compact", "trigger": trigger, "pre_tokens": pre,
             "post_tokens": _COMPACTED_TOKENS, "post_approx": False,
             "duration_ms": int(_COMPACT_SEC * 1000), "item_id": summary}
    note = (ctx or {}).get("note_compaction")
    if note is not None:
        note(session_key, "claude", dict(event))
    reading = _reading(_COMPACTED_TOKENS, model, backend)
    context_meter.remember(
        (ctx or {}).get("DATA"), "claude", sid, tokens=_COMPACTED_TOKENS,
        window=reading["context_window"], compact=reading["context_compact_at"],
        fixed=_FIXED_TOKENS, model=model, local=bool(backend), after_compact=_COMPACTED_TOKENS)
    return event, boundary, at


def _compact_lines(event: dict, boundary: str, at: str) -> "list[dict]":
    """The CLI's transcript lines of one compaction."""
    return [
        {"type": "system", "subtype": "compact_boundary", "uuid": boundary, "timestamp": at,
         "compactMetadata": {"trigger": "manual" if event["trigger"] != "auto" else "auto",
                             "preTokens": event["pre_tokens"], "postTokens": _CLI_POST_TOKENS,
                             "durationMs": event["duration_ms"],
                             "preservedSegment": {"anchorUuid": event["item_id"]}}},
        {"type": "user", "uuid": event["item_id"], "parentUuid": boundary, "isCompactSummary": True,
         "timestamp": at,
         "message": {"content": "This session is being continued from a previous conversation."
                                "\n\nE2E_COMPACT_SUMMARY: the big context work."}},
    ]


def _write_lines(cwd: str, sid: str, lines: "list[dict]") -> None:
    """Append transcript lines. Best-effort: a failure must never break the event stream."""
    try:
        path = _transcript_path(cwd, sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write("".join(json.dumps(x) + "\n" for x in lines))
    except Exception:
        pass


def _stable_session_id(session_key: str, resume_session_id: str | None) -> str:
    """Mirrors the real engine's resume semantics: reuse resume_session_id when the
    caller passed one (the cockpit does, once a prior turn has set ctx["sessions"]),
    otherwise mint a fresh id. This is what keeps the sid "stable per session_key"
    across turns of the same chat — the cockpit re-passes the saved session_id."""
    if resume_session_id:
        return resume_session_id
    return f"e2e-{uuid.uuid4()}"


def _transcript_path(cwd: str, sid: str) -> Path:
    """Same slugging rule as webapp.py:_sdk_sessions_dir — duplicated locally (one
    regex line) rather than imported, to keep this module import-independent from
    webapp.py."""
    slug = re.sub(r"[^a-zA-Z0-9]", "-", cwd)
    return Path.home() / ".claude" / "projects" / slug / f"{sid}.jsonl"


def _append_transcript(cwd: str, sid: str, prompt: str, reply_text: str,
                        tool_calls: "list[dict] | None" = None) -> None:
    """Appends a minimal user+assistant line pair in the real SDK transcript shape
    (see webapp.py:_session_history for the exact fields it parses). Best-effort —
    a failure here must never break the fake engine's actual event stream."""
    now_iso = _now_iso()
    content: list[dict] = []
    for t in (tool_calls or []):
        content.append({"type": "tool_use", "name": t["name"], "input": t.get("input", {})})
    content.append({"type": "text", "text": reply_text})
    _write_lines(cwd, sid, [
        {"type": "user", "message": {"content": prompt}, "timestamp": now_iso},
        {"type": "assistant", "timestamp": now_iso,
         "message": {"content": content, "usage": _usage(_SIZE.get(sid, _FIRST_TOKENS))}},
    ])


def _append_transcript_blocks(cwd: str, sid: str, prompt: str, blocks: "list[dict]",
                              model: str = "claude-opus-5-5") -> None:
    """Like _append_transcript, but one assistant line per content block and with the model
    named — the way the CLI writes a turn. A thinking block with text is a progress note only
    in that shape (webapp._history_line_msg). Best-effort, same as above."""
    now_iso = _now_iso()
    usage = _usage(_SIZE.get(sid, _FIRST_TOKENS))
    _write_lines(cwd, sid, [{"type": "user", "message": {"content": prompt}, "timestamp": now_iso}] + [
        {"type": "assistant", "timestamp": now_iso,
         "message": {"model": model, "content": [blk], "usage": usage}}
        for blk in blocks])


def _one_pixel_png() -> bytes:
    """A valid 1x1 RGBA PNG, built rather than pasted so its CRCs are right."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(b"\x00\x00\x80\xff\xff")) + chunk(b"IEND", b""))


async def run_engine(
    project_name: str = "",
    cwd: str = "",
    prompt: str = "",
    session_key: str = "",
    model: str | None = None,
    system_prompt: dict | None = None,
    env: dict | None = None,
    resume_session_id: str | None = None,
    agents: "dict | None" = None,
    skip_conductor_prompt: bool = False,
    *,
    ctx: "dict | None" = None,
    **kwargs: Any,
) -> AsyncGenerator[dict, None]:
    """Scripted fake for engine.run_engine — same call signature/kwargs, zero SDK/network calls.
    See module docstring for the script table. Adds the context meter to whatever the script says:
    a `context` event before its first output and before its result, and the reading on the result."""
    sid = _stable_session_id(session_key, resume_session_id)
    backend = kwargs.get("backend") or ""
    model = ((ctx or {}).get("MODELS") or {}).get(model, model)
    previous = _SIZE.get(sid)
    # a turn adds 3K, except the first one after a compaction: history reads the size after a
    # compaction off that request, and it must be the number the live event showed
    command = context_meter.is_compact_command(prompt)      # makes no request of its own
    grows = 0 if command or sid in _JUST_COMPACTED else _TURN_TOKENS
    _SIZE[sid] = previous + grows if previous else _FIRST_TOKENS
    if not command:
        _JUST_COMPACTED.discard(sid)
    said = False
    async for event in _script(
            project_name, cwd, prompt, session_key, model, system_prompt, env, sid, agents,
            skip_conductor_prompt, ctx=ctx, **kwargs):
        kind = event["type"]
        if kind == "result":
            reading = _reading(_SIZE[sid], model, backend)
            yield {"type": "context", **reading}
            # a turn that only compacted made no request of its own, and says so with zeros
            read = event.get("cache_read_tokens", _SIZE[sid] - 1_000)
            fresh = event.get("fresh_tokens", 1_000)
            event = {**event, **reading, "cache_read_tokens": read, "fresh_tokens": fresh,
                     "prompt_tokens": _SIZE[sid], "cache_hit_pct": round(read / _SIZE[sid] * 100),
                     "cache_ttl_sec": 3600, "model_requested": model}
        elif kind == "context":
            said = True
        elif not said and kind != "error" and not kind.startswith("compact"):
            said = True
            yield {"type": "context", **_reading(_SIZE[sid], model, backend)}
        yield event


async def _script(
    project_name: str = "",
    cwd: str = "",
    prompt: str = "",
    session_key: str = "",
    model: str | None = None,
    system_prompt: dict | None = None,
    env: dict | None = None,
    resume_session_id: str | None = None,
    agents: "dict | None" = None,
    skip_conductor_prompt: bool = False,
    *,
    ctx: "dict | None" = None,
    ephemeral: bool = False,
    output_format: "dict | None" = None,
    effort: "str | None" = None,
    ultracode: bool = False,
    plan_mode: bool = False,
    chat_id: "str | None" = None,
    entrypoint: str = "chat",
    disallowed_tools_extra: "list | None" = None,
    **_ignored: Any,
) -> AsyncGenerator[dict, None]:
    """The scripts. `resume_session_id` is the session id of this turn, minted by the caller."""
    sid = _stable_session_id(session_key, resume_session_id)
    prompt = prompt or ""
    backend = _ignored.get("backend") or ""

    if "e2e:error" in prompt:
        yield {"type": "error", "exc": RuntimeError("e2e scripted failure")}
        return

    if "e2e:notes" in prompt:
        # What a turn on a current model looks like: the sentence between two tool calls comes
        # as a `text` event flagged `note`, the reply as plain text.
        first = {"name": "Bash", "input": {"command": "echo first", "description": "e2e notes 1"}}
        second = {"name": "Bash", "input": {"command": "echo second", "description": "e2e notes 2"}}
        note = "NOTE_between the two commands."
        text = "e2e notes scenario done."
        yield {"type": "tool", **first}
        await asyncio.sleep(_DELTA_GAP_SEC)
        yield {"type": "text", "text": note, "note": True}
        await asyncio.sleep(_DELTA_GAP_SEC)
        yield {"type": "tool", **second}
        # Long silent stretch before the reply: the test looks at the note while the turn is still
        # running and no transcript exists — otherwise the post-turn hydrate would repaint the
        # feed from the transcript and hide a note the live path had dropped or mis-styled.
        await asyncio.sleep(_SLOW_GAP_SEC)
        yield {"type": "text_delta", "text": text}
        yield {"type": "text", "text": text}
        _append_transcript_blocks(cwd, sid, prompt, [
            {"type": "tool_use", "name": first["name"], "input": first["input"]},
            {"type": "thinking", "thinking": note},
            {"type": "tool_use", "name": second["name"], "input": second["input"]},
            {"type": "text", "text": text},
        ])
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
        return

    if "e2e:bigctx" in prompt:
        text = "e2e big context reply."
        _SIZE[sid] = _BIG_TOKENS
        yield {"type": "text", "text": text}
        _append_transcript(cwd, sid, prompt, text)
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
        return

    if "e2e:autocompact" in prompt:
        tool_call = {"name": "Bash", "input": {"command": "echo big", "description": "e2e autocompact"}}
        text = "e2e autocompact scenario done."
        before = _SIZE[sid]      # the request that asked for the tool; its output is what fills the window
        yield {"type": "tool", **tool_call}
        await asyncio.sleep(_DELTA_GAP_SEC)
        yield {"type": "compact_start", "trigger": "auto", "pre_tokens": _BIG_TOKENS,
               "started_at": time.time()}
        await asyncio.sleep(_COMPACT_SEC + _SLOW_GAP_SEC)
        done, boundary, at = _compacted(ctx, session_key, sid, model, backend, "auto", _BIG_TOKENS)
        _JUST_COMPACTED.discard(sid)      # this turn's own answer is that first request
        yield done
        yield {"type": "context", **_reading(_SIZE[sid], model, backend)}
        yield {"type": "text_delta", "text": text}
        yield {"type": "text", "text": text}
        _write_lines(cwd, sid, [
            {"type": "user", "message": {"content": prompt}, "timestamp": at},
            {"type": "assistant", "timestamp": at,
             "message": {"content": [{"type": "tool_use", **tool_call}], "usage": _usage(before)}},
            *_compact_lines(done, boundary, at),
            {"type": "assistant", "timestamp": _now_iso(),
             "message": {"content": [{"type": "text", "text": text}], "usage": _usage(_SIZE[sid])}},
        ])
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
        return

    if "e2e:compactfail" in prompt:
        manual = context_meter.is_compact_command(prompt)
        yield {"type": "compact_start", "trigger": "manual" if manual else "auto",
               "pre_tokens": _SIZE[sid], "started_at": time.time()}
        stopped = await _pause_stoppable(ctx, session_key, _COMPACT_SEC)
        yield {"type": "compact_failed", "trigger": "manual" if manual else "auto",
               "error": "e2e scripted compaction failure", "cancelled": stopped}
        if not manual:
            text = "e2e answer after a failed compaction."
            yield {"type": "text", "text": text}
            _append_transcript(cwd, sid, prompt, text)
            yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
            return
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0,
               "cache_read_tokens": 0, "fresh_tokens": 0}
        return

    if context_meter.is_compact_command(prompt):
        yield {"type": "compact_start", "trigger": "manual", "pre_tokens": _BIG_TOKENS,
               "started_at": time.time()}
        if await _pause_stoppable(ctx, session_key, _COMPACT_SEC):
            yield {"type": "compact_failed", "trigger": "manual", "error": None, "cancelled": True}
            yield {"type": "result", "session_id": sid, "cost_usd": 0.0,
                   "cache_read_tokens": 0, "fresh_tokens": 0}
            return
        done, boundary, at = _compacted(ctx, session_key, sid, model, backend, "manual", _BIG_TOKENS)
        yield done
        yield {"type": "context", **_reading(_SIZE[sid], model, backend)}
        # The divider has to come from the stream: the transcript is written only after this.
        await asyncio.sleep(_SLOW_GAP_SEC)
        _write_lines(cwd, sid, [
            *_compact_lines(done, boundary, at),
            {"type": "user", "timestamp": at,
             "message": {"content": "<local-command-stdout>Compacted </local-command-stdout>"}},
        ])
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0,
               "cache_read_tokens": 0, "fresh_tokens": 0}
        return

    if "e2e:limit" in prompt:
        text = "You've hit your 5-hour limit"
        yield {"type": "text", "text": text}
        _append_transcript(cwd, sid, prompt, text)
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0, "is_error": True, "api_error_status": 429,
               "limit_account": "main", "limit_type": "five_hour", "limit_resets_at": int(time.time()) + 3600}
        return

    if "e2e:toolonly" in prompt:
        tool_call = {"name": "Bash", "input": {"command": "echo toolonly", "description": "e2e tool-only turn"}}
        yield {"type": "tool", **tool_call}
        _append_transcript(cwd, sid, prompt, "", tool_calls=[tool_call])
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
        return

    if "e2e:tool" in prompt:
        tool_call = {"name": "Bash", "input": {"command": "echo e2e", "description": "e2e scripted tool call"}}
        yield {"type": "tool", **tool_call}
        await asyncio.sleep(_DELTA_GAP_SEC)
        text = f"e2e tool scenario done for {session_key}"
        yield {"type": "text_delta", "text": text}
        yield {"type": "text", "text": text}
        _append_transcript(cwd, sid, prompt, text, tool_calls=[tool_call])
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
        return

    if "e2e:multiblock" in prompt:
        # Regression for the "streamed sentence appears then vanishes; Ctrl+R restores it" bug:
        # three text blocks SEPARATED BY TOOL CALLS. api_project_chat runs each {type:"tool"}
        # through _format_tool, which adds a tool-type `kind` ("bash") to the bus event. If the
        # client's bus dispatch is gated on `!evt.kind`, the tool is silently dropped live, so it
        # never splits the streaming bubble — the next block's deltas pile into the SAME bubble and
        # its {type:"text"} finalize REPLACES it, deleting the earlier block. A deliberately LONG
        # gap before `result` keeps the turn "running" so the assertion observes the LIVE canvas
        # (no post-turn hydrate correcting it from the transcript).
        blocks = ["BLOCK_ONE_alpha done.", "BLOCK_TWO_beta done.", "BLOCK_THREE_gamma done."]
        tool_calls = []
        for i, blk in enumerate(blocks):
            yield {"type": "text_delta", "text": blk[: len(blk) // 2]}
            await asyncio.sleep(_DELTA_GAP_SEC)
            yield {"type": "text_delta", "text": blk[len(blk) // 2:]}
            yield {"type": "text", "text": blk}
            if i < len(blocks) - 1:
                tc = {"name": "Bash", "input": {"command": f"echo block{i}", "description": f"e2e split {i}"}}
                tool_calls.append(tc)
                yield {"type": "tool", **tc}
                await asyncio.sleep(_DELTA_GAP_SEC)
        # Long silent tail: the turn stays running while the test asserts all three blocks survive.
        await asyncio.sleep(_SLOW_GAP_SEC)
        _append_transcript(cwd, sid, prompt, "\n".join(blocks), tool_calls=tool_calls)
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
        return

    if "e2e:mermaid" in prompt:
        # A flowchart whose label carries KaTeX math, and a sequence diagram: the two paths through
        # the bundled mermaid (+ its katex and dompurify). The Mermaid e2e asserts both become SVG.
        text = (
            "Diagrams:\n\n"
            "```mermaid\n"
            "flowchart LR\n"
            "  A[\"Start\"] --> B[\"Pythagoras: $$x^2 + y^2 = z^2$$\"]\n"
            "  B --> C[\"Done\"]\n"
            "```\n\n"
            "```mermaid\n"
            "sequenceDiagram\n"
            "  Operator->>Cockpit: send\n"
            "  Cockpit-->>Operator: render\n"
            "```\n"
        )
        yield {"type": "text_delta", "text": text}
        yield {"type": "text", "text": text}
        _append_transcript(cwd, sid, prompt, text)
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
        return

    if "e2e:filedrop" in prompt:
        # The shape of a real agent reply that handed over two documents: file lines in the
        # middle, a picker at the end (135 of 260 such replies did that, 2026-10-13).
        media = Path((env or {})["COPS_MEDIA_DIR"])
        pid = (env or {})["COPS_PROJECT_ID"]
        (media / "1791912799_License.png").write_bytes(_one_pixel_png())
        (media / "1791912799_Statement.pdf").write_bytes(b"%PDF-1.4\n%e2e\n")
        text = (
            "Upload these two:\n\n"
            f"attached file: /api/projects/{pid}/media/1791912799_License.png\n"
            f"attached file: /api/projects/{pid}/media/1791912799_Statement.pdf\n\n"
            "Then pick one:\n\n"
            "```options\nFix the domain myself\nDo it through the browser\n```"
        )
        yield {"type": "text_delta", "text": text}
        yield {"type": "text", "text": text}
        _append_transcript(cwd, sid, prompt, text)
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
        return

    if "e2e:paths" in prompt:
        # Paths in an agent message, three ways: absolute in prose, relative in `code`, and prose that
        # must NOT become a link. The Files-tab e2e clicks them.
        text = (f"Wrote {cwd}/README.md just now. Also `docs/guide.md` and `not a path` "
                f"and and/or 1/2 stay plain. Broken [ref](#cardloop-file=%E0%A4) stays text.")
        yield {"type": "text_delta", "text": text}
        yield {"type": "text", "text": text}
        _append_transcript(cwd, sid, prompt, text)
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
        return

    if "e2e:hold" in prompt:
        head = "holding the turn open... "
        yield {"type": "text_delta", "text": head}
        stopped = await _pause_stoppable(ctx, session_key, _HOLD_SEC)
        tail = "hold stopped." if stopped else "hold released."
        yield {"type": "text_delta", "text": tail}
        full = head + tail
        yield {"type": "text", "text": full}
        _append_transcript(cwd, sid, prompt, full)
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
        return

    if "e2e:slow" in prompt:
        head = "starting slow scenario... "
        tail = "done after the long silence."
        yield {"type": "text_delta", "text": head}
        await asyncio.sleep(_SLOW_GAP_SEC)
        yield {"type": "text_delta", "text": tail}
        full = head + tail
        yield {"type": "text", "text": full}
        _append_transcript(cwd, sid, prompt, full)
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
        return

    if "e2e:text" in prompt:
        parts = ["Hello, ", "this is ", "a scripted e2e reply."]
        for part in parts:
            yield {"type": "text_delta", "text": part}
            await asyncio.sleep(_DELTA_GAP_SEC)
        full = "".join(parts)
        yield {"type": "text", "text": full}
        _append_transcript(cwd, sid, prompt, full)
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
        return

    if "e2e:plan" in prompt:
        # spec-080: full plan-approval flow with zero SDK — parks a REAL pending plan in the
        # webapp store (via ctx, the same functions the real engine's gate uses), so the
        # Playwright spec exercises the actual card render, decide POST, bus sync and
        # chat resumption end to end.
        create = (ctx or {}).get("create_pending_plan")
        if create is None:
            yield {"type": "error", "exc": RuntimeError("e2e:plan needs ctx.create_pending_plan")}
            return
        yield {"type": "text_delta", "text": "Planning (scripted)... "}
        plan_id, fut = create(ctx, session_key, chat_id,
                              "## Fake plan\n1. Do X\n2. Do Y")
        decision = await fut
        if (decision or {}).get("decision") == "approve":
            full = "Approved — executing fake plan. PLAN_EXEC_DONE."
        else:
            fb = (decision or {}).get("feedback") or ""
            full = f"Plan rejected: {fb}. Revising (fake). PLAN_REJECTED_ACK."
        yield {"type": "text", "text": full}
        _append_transcript(cwd, sid, prompt, full)
        yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
        return

    # Default: short ack for any unscripted prompt (e.g. the second message of the
    # busy-path scenario, which just needs to render after the first one drains).
    text = f"e2e fake ack: {prompt[:80]}"
    yield {"type": "text_delta", "text": text}
    yield {"type": "text", "text": text}
    _append_transcript(cwd, sid, prompt, text)
    yield {"type": "result", "session_id": sid, "cost_usd": 0.0}
