"""features/session_retention — the cockpit's daily sweep of old Claude Code session data.

Entry point: register(app, ctx), called once from webapp startup via a deferred import.
On only when TRANSCRIPT_RETENTION_DAYS >= 1; unset or 0 registers nothing.

Why: transcripts inline every screenshot as base64, so with a long `cleanupPeriodDays`
`~/.claude/projects` grows by gigabytes a month (17.7 GB on the reference host). The sweep
itself is `claude_retention.run` — the same code `tools/claude-retention` runs by hand —
so what it may and may not delete is defined (and tested) in one place.

What the operator loses: transcripts of sessions idle longer than the window. The next
message in such a chat starts a fresh session (engine checks the transcript before resume);
`data/usage.db` and `data/search.db` keep what they had already read.

IRON RULE (spec-068): core (webapp/engine/board) MUST NOT import this package at module
top level. This package may import core.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

ENV = "TRANSCRIPT_RETENTION_DAYS"
STATE_FILE = "session_retention.json"
FIRST_DELAY_SEC = 600     # let the service settle; a restart loop must not sweep on every start
INTERVAL_SEC = 86400


def configured_days(env=None) -> "float | None":
    """The retention window in days, or None when the sweep is off (unset, 0, invalid, < 1)."""
    raw = ((env if env is not None else os.environ).get(ENV) or "").strip()
    if not raw:
        return None
    try:
        days = float(raw)
    except ValueError:
        print(f"[retention] {ENV}={raw!r} is not a number — sweep off")
        return None
    if days <= 0:
        return None
    if days < 1:
        print(f"[retention] {ENV}={raw} is below 1 day — sweep off")
        return None
    return days


def _write_state(data_dir: Path, record: dict) -> None:
    path = Path(data_dir) / STATE_FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def read_state(data_dir: Path) -> "dict | None":
    try:
        return json.loads((Path(data_dir) / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


async def sweep_once(ctx: dict, days: float, run=None) -> dict:
    """One sweep off the event loop; the result lands in data/session_retention.json. Never raises."""
    if run is None:
        import claude_retention
        run = claude_retention.run
    started = time.time()
    try:
        summary = await asyncio.get_running_loop().run_in_executor(None, run, days, True)
        record = {"at": int(started), "days": days, "entries": summary["entries"],
                  "bytes": summary["bytes"], "by_kind": summary["by_kind"],
                  "took_s": round(time.time() - started, 1)}
        print(f"[retention] deleted {summary['entries']} entries, "
              f"{summary['bytes'] / 2**30:.2f} GB older than {days:g} days")
    except Exception as exc:  # noqa: BLE001 - a failed sweep is reported, never fatal
        record = {"at": int(started), "days": days, "error": f"{type(exc).__name__}: {exc}"}
        print(f"[retention] sweep failed: {record['error']}")
    try:
        _write_state(ctx["DATA"], record)
    except OSError as exc:
        print(f"[retention] could not write {STATE_FILE}: {exc}")
    return record


async def _retention_loop(ctx: dict, days: float) -> None:
    await asyncio.sleep(FIRST_DELAY_SEC)
    while True:
        await sweep_once(ctx, days)
        await asyncio.sleep(INTERVAL_SEC)


def register(app, ctx: dict) -> None:  # type: ignore[type-arg]
    days = configured_days()
    if days is None:
        return
    from webapp import _spawn_bg, _STARTUP_BG_TASKS

    _STARTUP_BG_TASKS.append(_spawn_bg(_retention_loop(ctx, days)))
    print(f"[webapp] session retention on: keep {days:g} days of Claude Code session data, swept daily")
