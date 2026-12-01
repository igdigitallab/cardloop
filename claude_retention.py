"""claude_retention — delete Claude Code session data older than N days.

Claude Code keeps every session transcript until `cleanupPeriodDays`, and a long value
(set so cockpit history survives) lets `~/.claude/projects` grow by gigabytes a month:
transcripts inline every screenshot as base64. This tool applies a shorter retention
to session data only, across `~/.claude` and every `~/.claude-accounts/<id>`.

What it removes, when the newest file of the unit is older than the cutoff:
  - projects/<slug>/<session-uuid>.jsonl together with projects/<slug>/<session-uuid>/
    (sub-agent transcripts, tool results, workflows) — one unit, one age
  - file-history/<entry>, session-env/<entry>, shell-snapshots/<entry>, debug/<entry>,
    todos/<entry> in every config dir
  - projects/-tmp-pytest-of-* (fake transcripts leaked by old test runs), whole dir

What it never touches: anything in projects/<slug>/ that is not a session-uuid entry
(memory/, the projects/.git memory history, unknown files), a session whose id appears
on the command line of a running process, and project dirs that are not left empty.

Two entry points: `tools/claude-retention` (dry run unless --apply) and the cockpit's
daily loop `features/session_retention` (on when TRANSCRIPT_RETENTION_DAYS >= 1). The cockpit copes with a missing
transcript (the next message starts a fresh session), the usage DB and the search
index keep their own copies of what they already read.
"""
import argparse
import os
import re
import shutil
import sys
import time
from pathlib import Path

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
UUID_ANY = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
JUNK_PROJECT_PREFIXES = ("-tmp-pytest-of-",)
PER_CONFIG_DIRS = ("file-history", "session-env", "shell-snapshots", "debug", "todos")


def config_dirs(home: Path) -> list:
    """~/.claude, every ~/.claude-accounts/<id>, and $CLAUDE_CONFIG_DIR — real dirs only."""
    out = [home / ".claude"]
    accts = Path(os.environ.get("CLAUDE_ACCOUNTS_DIR") or (home / ".claude-accounts"))
    if accts.is_dir():
        out += sorted(p for p in accts.iterdir() if p.is_dir() and not p.is_symlink())
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        out.append(Path(env))
    seen, uniq = set(), []
    for p in out:
        if p.is_dir():
            real = p.resolve()
            if real not in seen:
                seen.add(real)
                uniq.append(p)
    return uniq


def newest_mtime(path: Path) -> float:
    """Newest mtime of a file, or of a dir and everything under it (symlinks not followed)."""
    try:
        newest = path.lstat().st_mtime
    except OSError:
        return time.time()  # vanished or unreadable: treat as fresh, never delete blind
    if path.is_dir() and not path.is_symlink():
        for root, dirs, files in os.walk(path):
            for name in dirs + files:
                try:
                    newest = max(newest, os.lstat(os.path.join(root, name)).st_mtime)
                except OSError:
                    pass
    return newest


def size_of(path: Path) -> int:
    try:
        if path.is_symlink() or not path.is_dir():
            return path.lstat().st_size
    except OSError:
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def live_session_ids(proc: Path = Path("/proc")) -> set:
    """Session ids named on the command line of any running process (resume/session-id)."""
    ids = set()
    try:
        entries = list(proc.iterdir())
    except OSError:
        return ids
    for p in entries:
        if not p.name.isdigit():
            continue
        try:
            raw = (p / "cmdline").read_bytes()
        except OSError:
            continue
        ids.update(UUID_ANY.findall(raw.decode("utf-8", "replace")))
    return ids


def plan(home: Path, days: float, now: float, live: set) -> list:
    """Return [(kind, path)] to delete. Pure apart from reading the filesystem."""
    cutoff = now - days * 86400
    items = []
    seen_projects = set()
    for cfg in config_dirs(home):
        projects = cfg / "projects"
        if projects.is_dir():
            real = projects.resolve()
            if real not in seen_projects:
                seen_projects.add(real)
                items += _plan_projects(real, cutoff, live)
        for sub in PER_CONFIG_DIRS:
            d = cfg / sub
            if not d.is_dir() or d.is_symlink():
                continue
            for entry in d.iterdir():
                sid = UUID_ANY.search(entry.name)
                if sid and sid.group(0) in live:
                    continue
                if newest_mtime(entry) < cutoff:
                    items.append((sub, entry))
    return items


def _plan_projects(projects: Path, cutoff: float, live: set) -> list:
    items = []
    for proj in sorted(projects.iterdir()):
        if proj.name.startswith(".") or not proj.is_dir() or proj.is_symlink():
            continue
        if proj.name.startswith(JUNK_PROJECT_PREFIXES):
            items.append(("junk-project", proj))
            continue
        units = {}
        for entry in proj.iterdir():
            name = entry.name[:-6] if entry.name.endswith(".jsonl") else entry.name
            if UUID_RE.match(name) and not entry.is_symlink():
                units.setdefault(name, []).append(entry)
        for sid, paths in units.items():
            if sid in live:
                continue
            if max(newest_mtime(p) for p in paths) < cutoff:
                items += [("session", p) for p in paths]
    return items


def apply(items: list) -> None:
    parents = set()
    for _kind, path in items:
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        except FileNotFoundError:
            pass
        parents.add(path.parent)
    for parent in parents:  # a project dir with nothing left (no memory/) goes too
        if parent.parent.name == "projects":
            try:
                parent.rmdir()
            except OSError:
                pass


def summarize(items: list) -> dict:
    by_kind = {}
    for kind, path in items:
        n, b = by_kind.get(kind, (0, 0))
        by_kind[kind] = (n + 1, b + size_of(path))
    return {"entries": len(items), "bytes": sum(b for _n, b in by_kind.values()),
            "by_kind": {k: {"entries": n, "bytes": b} for k, (n, b) in by_kind.items()}}


def run(days: float, do_apply: bool = True, home: "Path | None" = None) -> dict:
    """Plan, size and (optionally) apply one sweep. Blocking IO — call from an executor."""
    if days < 1:
        raise ValueError("days must be at least 1")
    items = plan(home or Path.home(), days, time.time(), live_session_ids())
    summary = summarize(items)
    if do_apply:
        apply(items)
    summary.update({"days": days, "applied": do_apply, "paths": [str(p) for _k, p in items]})
    return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--days", type=float, default=7, help="keep session data newer than this (default 7)")
    ap.add_argument("--apply", action="store_true", help="delete (default: dry run)")
    ap.add_argument("-v", "--verbose", action="store_true", help="list every path")
    args = ap.parse_args(argv)
    if args.days < 1:
        ap.error("--days must be at least 1")

    summary = run(args.days, do_apply=args.apply)
    if args.verbose:
        for path in summary["paths"]:
            print(path)
    verb = "deleted" if args.apply else "would delete"
    for kind, row in sorted(summary["by_kind"].items(), key=lambda kv: -kv[1]["bytes"]):
        print(f"{verb} {kind}: {row['entries']} entries, {row['bytes'] / 2**20:.0f} MB")
    print(f"{verb} total: {summary['bytes'] / 2**30:.2f} GB (older than {args.days:g} days)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
