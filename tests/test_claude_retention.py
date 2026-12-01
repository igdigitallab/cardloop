"""claude_retention + the cockpit sweep: what an old session unit is, what must never be deleted."""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import claude_retention as cr  # noqa: E402
import features.session_retention as sr  # noqa: E402

NOW = time.time()
OLD = NOW - 30 * 86400
SID_OLD = "11111111-1111-4111-8111-111111111111"
SID_NEW = "22222222-2222-4222-8222-222222222222"
SID_MIXED = "33333333-3333-4333-8333-333333333333"
SID_LIVE = "44444444-4444-4444-8444-444444444444"


def _write(path: Path, text: str = "x", mtime: float = NOW) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.utime(path, (mtime, mtime))
    return path


def _age_dir(path: Path, mtime: float) -> None:
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            os.utime(os.path.join(root, name), (mtime, mtime))
    os.utime(path, (mtime, mtime))


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    home = tmp_path / "home"
    main = home / ".claude"
    proj = main / "projects" / "-home-op-app"
    _write(proj / f"{SID_OLD}.jsonl", mtime=OLD)
    _write(proj / SID_OLD / "subagents" / "agent-a1.jsonl", mtime=OLD)
    _age_dir(proj / SID_OLD, OLD)
    _write(proj / f"{SID_NEW}.jsonl")
    # transcript old, but a sub-agent wrote yesterday: the unit is fresh
    _write(proj / f"{SID_MIXED}.jsonl", mtime=OLD)
    _write(proj / SID_MIXED / "subagents" / "agent-b.jsonl", mtime=NOW - 86400)
    _write(proj / f"{SID_LIVE}.jsonl", mtime=OLD)
    _write(proj / "memory" / "MEMORY.md", mtime=OLD)
    _write(proj / "notes.txt", mtime=OLD)  # unknown non-session file
    _write(main / "projects" / ".git" / "HEAD", mtime=OLD)
    gone = main / "projects" / "-home-op-gone"
    _write(gone / f"{SID_OLD}.jsonl", mtime=OLD)
    junk = main / "projects" / "-tmp-pytest-of-op-pytest-7-test-x0-proj"
    _write(junk / "sess-abc.jsonl")  # fresh, but junk by name
    _write(main / "file-history" / SID_OLD / "abc@v1", mtime=OLD)
    _age_dir(main / "file-history" / SID_OLD, OLD)
    _write(main / "file-history" / SID_NEW / "abc@v1")
    _write(main / "session-env" / SID_LIVE / "hook.sh", mtime=OLD)
    _age_dir(main / "session-env" / SID_LIVE, OLD)
    # a second account shares projects through a symlink, owns its file-history
    work = home / ".claude-accounts" / "work"
    work.mkdir(parents=True)
    (work / "projects").symlink_to(main / "projects")
    _write(work / "file-history" / SID_MIXED / "f@v2", mtime=OLD)
    _age_dir(work / "file-history" / SID_MIXED, OLD)
    return home


def _planned(home, live=frozenset()):
    return cr.plan(home, 7, NOW, set(live))


def test_plan_takes_only_old_units_and_junk(world):
    paths = {p.relative_to(world) for _k, p in _planned(world, {SID_LIVE})}
    proj = Path(".claude/projects/-home-op-app")
    assert paths == {
        proj / f"{SID_OLD}.jsonl",
        proj / SID_OLD,
        Path(".claude/projects/-home-op-gone") / f"{SID_OLD}.jsonl",
        Path(".claude/projects/-tmp-pytest-of-op-pytest-7-test-x0-proj"),
        Path(".claude/file-history") / SID_OLD,
        Path(".claude-accounts/work/file-history") / SID_MIXED,
    }


def test_live_session_is_kept_even_when_old(world):
    paths = {p for _k, p in _planned(world, {SID_LIVE})}
    assert not any(SID_LIVE in str(p) for p in paths)
    without_guard = {p for _k, p in _planned(world)}
    assert any(SID_LIVE in str(p) for p in without_guard)  # the guard is what saved it


def test_apply_keeps_memory_git_and_unknown_files(world):
    cr.apply(_planned(world, {SID_LIVE}))
    projects = world / ".claude" / "projects"
    app = projects / "-home-op-app"
    assert (app / "memory" / "MEMORY.md").exists()
    assert (app / "notes.txt").exists()
    assert (projects / ".git" / "HEAD").exists()
    assert (app / f"{SID_NEW}.jsonl").exists()
    assert (app / f"{SID_MIXED}.jsonl").exists()
    assert not (app / f"{SID_OLD}.jsonl").exists() and not (app / SID_OLD).exists()
    assert not (projects / "-home-op-gone").exists()  # emptied project dir removed
    assert not (projects / "-tmp-pytest-of-op-pytest-7-test-x0-proj").exists()
    assert (world / ".claude" / "file-history" / SID_NEW).exists()
    assert (world / ".claude-accounts" / "work" / "projects").is_symlink()


def test_accounts_dir_override_is_honoured(world, tmp_path, monkeypatch):
    elsewhere = tmp_path / "accts"
    _write(elsewhere / "w2" / "file-history" / SID_OLD / "x@v1", mtime=OLD)
    _age_dir(elsewhere / "w2" / "file-history" / SID_OLD, OLD)
    monkeypatch.setenv("CLAUDE_ACCOUNTS_DIR", str(elsewhere))
    paths = {p for _k, p in _planned(world, {SID_LIVE})}
    assert elsewhere / "w2" / "file-history" / SID_OLD in paths


def test_dry_run_deletes_nothing(world, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(world))
    monkeypatch.setattr(cr, "live_session_ids", lambda: set())
    before = sorted(p for p in world.rglob("*"))
    assert cr.main(["--days", "7"]) == 0
    assert sorted(p for p in world.rglob("*")) == before
    assert "would delete total" in capsys.readouterr().out


def test_days_below_one_refused():
    with pytest.raises(SystemExit):
        cr.main(["--days", "0"])


def test_live_session_ids_reads_cmdlines(tmp_path):
    (tmp_path / "123").mkdir()
    (tmp_path / "123" / "cmdline").write_bytes(f"claude\0--resume\0{SID_LIVE}\0".encode())
    (tmp_path / "self").mkdir()
    assert cr.live_session_ids(tmp_path) == {SID_LIVE}


def test_cli_wrapper_runs_the_module(world, monkeypatch):
    import subprocess
    env = dict(os.environ, HOME=str(world))
    env.pop("CLAUDE_CONFIG_DIR", None)
    env.pop("CLAUDE_ACCOUNTS_DIR", None)
    tool = Path(__file__).resolve().parent.parent / "tools" / "claude-retention"
    out = subprocess.run([sys.executable, str(tool), "--days", "7"], env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert "would delete session" in out.stdout
    assert (world / ".claude" / "projects" / "-home-op-app" / f"{SID_OLD}.jsonl").exists()


# ── the cockpit loop (features/session_retention) ──

@pytest.mark.parametrize("raw,expected", [
    (None, None), ("", None), ("0", None), ("0.5", None), ("abc", None), ("-3", None),
    ("7", 7.0), ("14.5", 14.5),
])
def test_configured_days(raw, expected):
    env = {} if raw is None else {sr.ENV: raw}
    assert sr.configured_days(env) == expected


def test_register_is_a_noop_when_off(monkeypatch):
    monkeypatch.delenv(sr.ENV, raising=False)
    sr.register(None, {})  # must not import webapp or start anything


def test_sweep_once_applies_and_records(world, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(world))
    monkeypatch.setattr(cr, "live_session_ids", lambda: {SID_LIVE})
    data = tmp_path / "data"
    data.mkdir()
    rec = asyncio.run(sr.sweep_once({"DATA": data}, 7))
    assert rec["entries"] == 6 and rec["bytes"] > 0 and "error" not in rec
    assert sr.read_state(data)["entries"] == 6
    assert "paths" not in sr.read_state(data)  # thousands of paths never land in the state file
    app = world / ".claude" / "projects" / "-home-op-app"
    assert not (app / f"{SID_OLD}.jsonl").exists()
    assert (app / "memory" / "MEMORY.md").exists() and (app / f"{SID_LIVE}.jsonl").exists()


def test_sweep_once_records_a_failure_and_does_not_raise(tmp_path):
    def boom(days, do_apply):
        raise PermissionError("denied")
    data = tmp_path / "data"
    data.mkdir()
    rec = asyncio.run(sr.sweep_once({"DATA": data}, 7, run=boom))
    assert rec["error"] == "PermissionError: denied"
    assert json.loads((data / sr.STATE_FILE).read_text())["error"] == "PermissionError: denied"
