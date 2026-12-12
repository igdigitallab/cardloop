"""
board.py — shared kanban board primitives for Cardloop-Bot.

Extracted from webapp.py (spec-034 L0) so that both webapp.py and bot.py
share one source of truth for reading and writing TASKS.md / DONE.md.

All names are re-exported from webapp.py for backward compatibility.
"""

# spec-034: https://github.com/igdigitallab/cardloop/specs/spec-034-board-centric-os.md

import asyncio
import re
import secrets
from pathlib import Path
from typing import NamedTuple

import providers

# ─────────────────────────── board columns ───────────────────────────
#
# Spec=Kanban=2 files. TASKS.md (sections = columns) — the only file sessions read.
# DONE.md (archive) — append-only, agents do NOT read it (context hygiene).
# Source of truth = markdown in the project repo; no DB for the plan.

BOARD_COLUMNS = [
    ("backlog",     "Backlog",     " "),
    ("in_progress", "In Progress", "~"),
    ("review",      "Review",      "?"),
    ("failed",      "Failed",      "!"),
]
_LABEL_TO_COL = {lbl.lower(): key for key, lbl, _ in BOARD_COLUMNS}

# One lock per cwd — serialises all cockpit writes to the board (GET canonicalise + mutations).
# The agent writes the file directly and does not participate in the lock, so the lock only
# protects the cockpit<->cockpit race.
_board_locks: dict[str, asyncio.Lock] = {}


def _get_board_lock(cwd: str) -> asyncio.Lock:
    if cwd not in _board_locks:
        _board_locks[cwd] = asyncio.Lock()
    return _board_locks[cwd]


# spec-096 P2b: the three patterns below are written so that no two adjacent parts can match the
# same character (CodeQL py/polynomial-redos). The old `\s*(.*)$` / `\s+(?!\[)(.+)$` /
# `\s*<!--...` forms went quadratic on long whitespace runs; tests/test_board_regex_redos.py
# keeps the old patterns and proves the new ones parse exactly the same things.
_CARD_RE = re.compile(r"^\s*[-*]\s*\[(.)\]\s*(\S.*|)$")
# Lines like "- text" without a checkbox — agents often write this way.
# Inside a column section we treat these as Backlog cards (default status).
# "- [x" with ONE space is not a card but "-  [x" (two or more) is, exactly as before: the
# lookbehind asks for two whitespace chars (the last one not a newline, which `.` never matched)
# when the text starts with "[".
_PLAIN_CARD_RE = re.compile(r"^\s*[-*]\s+(?:(?!\[)|(?<=\s[^\S\n]))(\S.*)$")
# Marker format: <!--ops:ID--> or <!--ops:ID key=val key2=val2-->
# The extra key=val pairs carry optional per-card metadata (e.g. model=haiku).
# `_MARKER_RE` is the REFERENCE pattern: no leading `\s*`, no `\s*` before `-->` (group 2's
# `[^>]*` already takes trailing blanks). Nothing at run time executes it on card text — a bare
# finditer/search retries `[^>]*` from every `<!--` start (100 KB of `<!--ops:a <!--ops:a ...` =
# 10 s) and CodeQL cannot see a guard around it. `_iter_markers` below does the same job in linear
# time; tests/test_board_regex_redos.py proves the two agree on every string it can generate.
_MARKER_RE = re.compile(r"<!--\s*ops:([\w-]+)(\s[^>]*)?-->")
# The only regex `_iter_markers` runs: the head of a marker, with one `\s*` behind a literal.
_MARKER_HEAD_RE = re.compile(r"<!--\s*ops:([\w-]+)")
# Description lines: '  > text' (2 spaces + '>') immediately following a card
_DESC_LINE_RE = re.compile(r"^  > (.*)$")

# Claude aliases plus safe provider-native model ids. API validation remains in
# webapp.py; this layer only guarantees lossless markdown round-tripping.
_ALLOWED_CARD_MODELS: frozenset[str] = frozenset({"opus", "sonnet", "haiku", "fable"})
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._-]{2,100}$")


# spec-052 Phase 5: a card may carry an optional spec: link (epic) — e.g. spec=049.
# Validated to a safe slug (digits / lowercase / dash) so it round-trips in the
# ops marker and can be globbed to a spec-<id>-*.md file without traversal.
_SPEC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")

# Review timestamp (unix seconds) — stamped when a card enters the Review column so
# the board janitor can tell a card parked for weeks from one that landed a minute ago.
# The board itself carries no history, so the marker is the only place to keep it.
_RT_RE = re.compile(r"^\d{9,12}$")


def _parse_marker_meta(meta_str: str | None) -> dict:
    """Parse the optional key=val pairs from a marker's metadata string.
    Returns a dict of recognised fields ('provider', 'model', 'spec').
    Unknown or malformed keys are silently ignored."""
    result: dict = {}
    raw_model = ""
    if not meta_str:
        return result
    for part in meta_str.split():
        if "=" in part:
            k, _, v = part.partition("=")
            if k == "provider" and v in providers.names():
                result["provider"] = v
            elif k == "model" and _MODEL_ID_RE.fullmatch(v):
                raw_model = v
            elif k == "spec" and _SPEC_ID_RE.fullmatch(v):
                result["spec"] = v
            elif k == "rt" and _RT_RE.fullmatch(v):
                result["rt"] = int(v)
    if raw_model and (raw_model in _ALLOWED_CARD_MODELS or providers.is_adapter(result.get("provider"))):
        result["model"] = raw_model
    return result


class Marker(NamedTuple):
    """One `<!--ops:ID ...-->` marker: `meta` is the text after the id with its leading blank
    (`_MARKER_RE`'s group 2) or None; `start`/`end` span the marker only, not the blanks before it."""
    id: str
    meta: str | None
    start: int
    end: int


def _iter_markers(text: str):
    """Yield exactly what `_MARKER_RE.finditer(text)` matches, as `Marker`s, in linear time.

    A marker ends at the FIRST `>` after its start (nothing inside it can contain one), so that
    `>` must close a `-->`; when it does not, no start before it can match and the scan jumps past
    it. That leaves only the head `<!--\\s*ops:ID` to match with a regex. The tail is decided by
    hand: the id is the longest `[\\w-]+` run that lets the rest match, and since a blank can never
    sit inside the run, either a blank follows the whole run (the rest is META up to `-->`), or the
    run swallowed the `--` of `-->` and the id is what precedes it."""
    pos = 0
    gt = -1
    while True:
        i = text.find("<!--", pos)
        if i < 0:
            return
        if gt < i:                       # reuse the next `>` while it is still ahead of the start
            gt = text.find(">", i)
            if gt < 0:
                return
        if text[gt - 2:gt + 1] != "-->":
            pos = gt + 1
            continue
        head = _MARKER_HEAD_RE.match(text, i)
        if head:
            run_end = head.end()
            if run_end < gt:               # something other than `[\w-]` ends the run (the dashes
                if text[run_end].isspace():  # before `>` are in the class, so this is before them)
                    yield Marker(head.group(1), text[run_end:gt - 2], i, gt + 1)
                    pos = gt + 1
                    continue
            elif gt - 2 > head.start(1):   # the run reached `>`: it ate "--", the id keeps the rest
                yield Marker(text[head.start(1):gt - 2], None, i, gt + 1)
                pos = gt + 1
                continue
        pos = i + 1


def _strip_markers(text: str) -> str:
    """Remove every ops marker together with the whitespace run directly before it.

    That run used to be the marker pattern's leading `\\s*`, which made an unanchored
    finditer/sub quadratic on a long run of blanks; the blanks are now trimmed in code."""
    out: list[str] = []
    pos = 0
    for m in _iter_markers(text):
        out.append(text[pos:m.start].rstrip())
        pos = m.end
    out.append(text[pos:])
    return "".join(out)


def _extract_id_and_text(rest: str) -> tuple[str, str]:
    """Extract ID and strip ALL ops markers from text. First marker = canonical ID."""
    matches = list(_iter_markers(rest))
    if not matches:
        return _new_card_id(), rest.strip()
    cid = matches[0].id
    clean = _strip_markers(rest).strip()
    return cid, clean


def _extract_id_text_and_meta(rest: str) -> tuple[str, str, dict]:
    """Like _extract_id_and_text but also returns parsed metadata dict."""
    matches = list(_iter_markers(rest))
    if not matches:
        return _new_card_id(), rest.strip(), {}
    m0 = matches[0]
    cid = m0.id
    meta = _parse_marker_meta(m0.meta)
    clean = _strip_markers(rest).strip()
    return cid, clean, meta


def _tasks_path(cwd: str) -> Path:
    return Path(cwd) / "TASKS.md"


def _done_path(cwd: str) -> Path:
    return Path(cwd) / "DONE.md"


def _new_card_id() -> str:
    return secrets.token_hex(3)


# Regular card = hex(+dash) OR alphanumeric slug like jan-9e2d; incident = 'err-<hash6>'.
# The err- prefix is explicitly allowed. No dots/slashes -> traversal impossible.
# Extended to [a-z0-9-] so user-defined IDs like "jan-9e2d" pass validation.
_CARD_ID_RE = re.compile(r"^(err-)?[a-z0-9-]{4,20}$")


def _valid_card_id(card_id: str) -> bool:
    """True if card_id matches the expected format (hex+dash, 4-20 chars)."""
    return bool(_CARD_ID_RE.fullmatch(card_id))


def _count_potential_cards(raw: str) -> int:
    """How many lines in raw COULD be cards (any format).
    Used as a guard: if after parse+serialize the card count dropped —
    the parser didn't recognise some format and a write would destroy data.
    Counts lines like '- ...' or '* ...' INSIDE a ## section (not preamble)."""
    count = 0
    in_section = False
    for line in raw.splitlines():
        h = line.strip()
        if h.startswith("##"):
            in_section = True
            continue
        if not in_section:
            continue
        s = h
        if s.startswith(("- ", "* ")) and len(s) > 2:
            count += 1
    return count


def _parse_tasks(text: str):
    """(preamble, cols) — preamble = everything before the first recognised '## <Column>'.
    Cards with checkbox '- [ ] text' — parsed into the matching column.
    Cards without checkbox '- text' — parsed as Backlog (agents sometimes write this way).
    Description lines '  > text' immediately after a card — collected into card['description'].
    Non-card lines inside sections are discarded on re-serialisation."""
    cols = {key: [] for key, _, _ in BOARD_COLUMNS}
    preamble_lines: list[str] = []
    cur = None
    seen_header = False
    last_card: dict | None = None  # last added card — description receiver
    for line in text.splitlines():
        h = line.strip()
        if h.startswith("##"):
            name = h.lstrip("#").strip().lower()
            cur = _LABEL_TO_COL.get(name)  # None for unknown sections
            last_card = None  # new section resets receiver
            if cur is not None:
                seen_header = True
            elif not seen_header:
                preamble_lines.append(line)
            continue
        # Description line — '  > text', immediately after a card
        if cur is not None and last_card is not None:
            dm = _DESC_LINE_RE.match(line)
            if dm:
                desc_line = dm.group(1)
                if last_card.get("description") is None:
                    last_card["description"] = desc_line
                else:
                    last_card["description"] += "\n" + desc_line
                continue
            # Any other line — end of description block
            last_card = None
        m = _CARD_RE.match(line)
        if m and cur is not None:
            cid, cardtext, meta = _extract_id_text_and_meta(m.group(2))
            if cardtext:
                card: dict = {"id": cid, "text": cardtext}
                if meta.get("model"):
                    card["model"] = meta["model"]
                if meta.get("provider"):
                    card["provider"] = meta["provider"]
                if meta.get("spec"):
                    card["spec"] = meta["spec"]
                if meta.get("rt"):
                    card["rt"] = meta["rt"]
                cols[cur].append(card)
                last_card = card
        elif cur is not None:
            # No checkbox match — try plain '- text' (agent style)
            pm = _PLAIN_CARD_RE.match(line)
            if pm:
                cid, cardtext, meta = _extract_id_text_and_meta(pm.group(1))
                if cardtext:
                    # Plain cards always go to the current column (agent chose the section)
                    card = {"id": cid, "text": cardtext}
                    if meta.get("model"):
                        card["model"] = meta["model"]
                    if meta.get("provider"):
                        card["provider"] = meta["provider"]
                    if meta.get("spec"):
                        card["spec"] = meta["spec"]
                    if meta.get("rt"):
                        card["rt"] = meta["rt"]
                    cols[cur].append(card)
                    last_card = card
        elif not seen_header:
            preamble_lines.append(line)
    return "\n".join(preamble_lines).rstrip(), cols


def _serialize_tasks(preamble: str, cols: dict, project_name: str) -> str:
    if not preamble.strip():
        preamble = f"# Tasks — {project_name}"
    out = [preamble, ""]
    for key, label, status in BOARD_COLUMNS:
        out.append(f"## {label}")
        for card in cols[key]:
            # Append optional metadata to the ops marker when set (model, spec link).
            card_model = card.get("model") or ""
            card_provider = card.get("provider") or ""
            marker_meta = f" provider={card_provider}" if card_provider in providers.names() else ""
            if card_model and _MODEL_ID_RE.fullmatch(card_model):
                marker_meta += f" model={card_model}"
            card_spec = card.get("spec") or ""
            if card_spec and _SPEC_ID_RE.fullmatch(card_spec):
                marker_meta += f" spec={card_spec}"
            card_rt = str(card.get("rt") or "")
            if card_rt and _RT_RE.fullmatch(card_rt):
                marker_meta += f" rt={card_rt}"
            out.append(f"- [{status}] {card['text']} <!--ops:{card['id']}{marker_meta}-->")
            desc = card.get("description")
            if desc:
                for desc_line in desc.splitlines():
                    out.append(f"  > {desc_line}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def _load_board(cwd: str):
    tp = _tasks_path(cwd)
    raw = tp.read_text(encoding="utf-8") if tp.exists() else ""
    preamble, cols = _parse_tasks(raw)
    return raw, preamble, cols


def _save_board(cwd: str, name: str, preamble: str, cols: dict) -> None:
    _tasks_path(cwd).write_text(_serialize_tasks(preamble, cols, name), encoding="utf-8")


def _done_archive_line(card: dict, stamp: str | None = None) -> str:
    """One DONE.md archive line for a card. ALWAYS keeps the ops:id marker — and
    the spec= attribute when present — so the spec mirror (spec-052 P5/6) can
    still detect a done card's epic even if the card was never mirrored while
    open. Shared by every archive site to avoid format drift.
    Optional trailing ' · <stamp>' (e.g. a date)."""
    meta = ""
    card_spec = card.get("spec") or ""
    if card_spec and _SPEC_ID_RE.fullmatch(card_spec):
        meta += f" spec={card_spec}"
    suffix = f" · {stamp}" if stamp else ""
    return f"- [x] {card['text']} <!--ops:{card['id']}{meta}-->{suffix}\n"


def _pop_card(cols: dict, card_id: str):
    for k in cols:
        for i, c in enumerate(cols[k]):
            if c["id"] == card_id:
                return cols[k].pop(i)
    return None


def _board_payload(cwd: str) -> dict:
    tp, dp = _tasks_path(cwd), _done_path(cwd)
    _, _, cols = _load_board(cwd)
    columns = [{"key": k, "label": l, "cards": cols[k]} for k, l, _ in BOARD_COLUMNS]
    done_count = 0
    if dp.exists():
        done_count = sum(1 for ln in dp.read_text(encoding="utf-8", errors="replace").splitlines()
                         if _CARD_RE.match(ln))
    return {"columns": columns, "done_count": done_count, "exists": tp.exists()}


# ─────────────────────────── board_summary ───────────────────────────

# Open columns (not failed, not done — those are handled separately)
_OPEN_COLUMNS = {"backlog", "in_progress", "review"}

# Caps for board_summary to stay token-cheap
_SUMMARY_MAX_CARDS = 40
_SUMMARY_MAX_CHARS = 4000

# Column display names for board_summary output
_COLUMN_LABEL = {key: label for key, label, _ in BOARD_COLUMNS}


def open_cards(cwd: str) -> "list[tuple[str, dict]] | None":
    """Every open card (backlog / in progress / review) as (column label, card), in board
    order and without the caps board_summary applies. None when the project has no TASKS.md.

    Each card carries `stable_id`: whether its id is written in TASKS.md (an `ops:<id>` marker).
    A card typed by hand has no marker, and the parser gives it a new random id on every read —
    such an id identifies nothing across two reads."""
    if not _tasks_path(cwd).exists():
        return None
    raw, _, cols = _load_board(cwd)
    return [(_COLUMN_LABEL[col_key], {**card, "stable_id": f"ops:{card['id']}" in raw})
            for col_key in ("backlog", "in_progress", "review")
            for card in cols.get(col_key, [])]


def board_summary(cwd: str) -> str:
    """Return a compact, token-cheap rendering of open cards (backlog/in_progress/review).

    Each line: '- [<id>] <text>', grouped by column header.
    Capped at ~40 cards / ~4000 chars. Returns '' if TASKS.md does not exist.
    Returns 'Board is empty.' when TASKS.md exists but has no open cards.
    """
    tp = _tasks_path(cwd)
    if not tp.exists():
        return ""

    _, _, cols = _load_board(cwd)

    lines: list[str] = []
    card_count = 0
    char_count = 0
    truncated = False

    for col_key in ("backlog", "in_progress", "review"):
        cards = cols.get(col_key, [])
        if not cards:
            continue
        header = f"### {_COLUMN_LABEL[col_key]}"
        lines.append(header)
        char_count += len(header) + 1
        for card in cards:
            if card_count >= _SUMMARY_MAX_CARDS or char_count >= _SUMMARY_MAX_CHARS:
                truncated = True
                break
            line = f"- [{card['id']}] {card['text']}"
            lines.append(line)
            char_count += len(line) + 1
            card_count += 1
        if truncated:
            break

    if not lines:
        return "Board is empty."

    if truncated:
        lines.append(f"… (truncated at {_SUMMARY_MAX_CARDS} cards)")

    return "\n".join(lines)
