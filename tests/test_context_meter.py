"""spec-102 §4: the one context policy and the store of measured sizes (context_meter.py)."""
from __future__ import annotations

import ast
import json
import sys
import threading
import time
from pathlib import Path

import pytest

import context_meter as cm

ROOT = Path(__file__).parent.parent
FIELDS = {"context_tokens", "context_window", "context_compact_at", "context_early_at", "context_warn_at",
          "context_warn_red", "context_warn_basis", "context_fixed", "context_approx"}
SID = "11111111-aaaa-4aaa-8aaa-111111111111"


@pytest.fixture(autouse=True)
def _no_operator_thresholds(monkeypatch):
    for name in ("CONTEXT_WARN_AT", "CONTEXT_WARN_YELLOW", "CONTEXT_WARN_RED", "CONTEXT_ROTATE_AT"):
        monkeypatch.delenv(name, raising=False)


def thresholds(r: dict) -> tuple:
    return (r["context_window"], r["context_compact_at"], r["context_warn_at"], r["context_warn_red"],
            r["context_early_at"], r["context_warn_basis"])


# ───────────────────────────── the table of §4.1 ────────────────────────────────────────────────
@pytest.mark.parametrize("provider,local,window,compact,warn,red,early,basis", [
    ("claude", False, 1_000_000, 967_000, 500_000, 700_000, 750_000, "cost"),
    ("claude", False, 400_000, 367_000, 293_600, 348_650, 311_950, "capacity"),
    ("codex", False, 258_400, 244_800, 195_840, 232_560, 206_720, "capacity"),
    ("grok", False, 256_000, 204_800, 163_840, 194_560, 174_080, "capacity"),
    ("claude", True, 131_072, 98_072, 78_458, 93_169, 83_361, "capacity"),
], ids=["claude-1M", "claude-400K", "codex", "grok", "local-131K"])
def test_the_policy_table(provider, local, window, compact, warn, red, early, basis):
    r = cm.reading(provider, 1000, window, local=local)
    assert thresholds(r) == (window, compact, warn, red, early, basis)
    assert set(r) == FIELDS and r["context_tokens"] == 1000 and r["context_approx"] is False
    assert all(type(r[k]) is int for k in FIELDS - {"context_warn_basis", "context_fixed", "context_approx"})


def test_constants_are_the_contract():
    assert (cm.WARN_FRACTION, cm.RED_FRACTION, cm.EARLY_FRACTION) == (0.80, 0.95, 0.85)
    assert (cm.CLAUDE_COMPACT_BUFFER, cm.CODEX_EARLY_PERCENT) == (33_000, 80)


@pytest.mark.parametrize("provider,window,expected", [
    ("claude", 1_000_000, 967_000), ("claude", 100_000, 67_000), ("claude", 99_999, None),
    ("codex", 258_400, 244_800), ("codex", 100, 95), ("grok", 256_000, 204_800), ("grok", 99, 79),
    ("other", 256_000, None), ("codex", None, None), ("codex", 0, None), ("grok", -5, None),
    ("claude", True, None), ("claude", 400_000.0, None), ("claude", "400000", None),
])
def test_compact_at(provider, window, expected):
    got = cm.compact_at(provider, window)
    assert got == expected and type(got) is type(expected)


# ───────────────────────────── garbage and unknowns ─────────────────────────────────────────────
@pytest.mark.parametrize("bad", [None, True, False, -1, 1.5, 250_000.0, "250000", [], {}])
def test_garbage_is_null_not_a_number(bad):
    r = cm.reading("codex", bad, bad, compact=bad, fixed=bad, approx=True)
    assert set(r) == FIELDS
    assert [k for k, v in r.items() if v is not None] == ["context_approx"]
    assert r["context_approx"] is False           # nothing measured, so nothing is an estimate
    c = cm.reading("claude", bad, 400_000, compact=bad, fixed=bad)
    assert c["context_tokens"] is None and c["context_fixed"] is None
    assert c["context_compact_at"] == 367_000     # a garbage engine point falls back to the computed one


def test_zero_tokens_is_a_value_and_estimates_are_marked():
    assert cm.reading("grok", 0, 256_000)["context_tokens"] == 0
    assert cm.reading("grok", 10, 256_000, approx=True)["context_approx"] is True


@pytest.mark.parametrize("provider,local", [("codex", False), ("grok", False), ("claude", True), ("other", False)])
def test_unknown_window_gives_nulls(provider, local):
    r = cm.reading(provider, 500, None, compact=200_000, local=local)
    assert r["context_tokens"] == 500
    assert thresholds(r) == (None, None, None, None, None, None)


def test_unknown_window_cloud_claude_keeps_the_cost_caps():
    r = cm.reading("claude", 500, None)
    assert thresholds(r) == (None, None, 500_000, 700_000, 750_000, "cost")


def test_claude_window_too_small_for_a_computed_point_uses_95_percent():
    r = cm.reading("claude", 1, 80_000)
    assert thresholds(r) == (80_000, None, 60_800, 72_200, 64_600, "capacity")


def test_the_engines_own_compaction_point_wins():
    r = cm.reading("claude", 1, 400_000, compact=300_000)
    assert thresholds(r) == (400_000, 300_000, 240_000, 285_000, 255_000, "capacity")
    g = cm.reading("grok", 1, 256_000, compact=230_000)
    assert (g["context_compact_at"], g["context_warn_at"]) == (230_000, 184_000)
    # Codex's early point is a share of the window (the unit of its own setting), not of the point
    c = cm.reading("codex", 1, 258_400, compact=200_000)
    assert (c["context_compact_at"], c["context_warn_at"], c["context_early_at"]) == (200_000, 160_000, 206_720)


def test_the_engines_point_never_exceeds_the_window():
    r = cm.reading("codex", 1, 100_000, compact=900_000)
    assert r["context_compact_at"] == 100_000 and r["context_warn_at"] == 80_000


def test_fixed_part_only_on_the_claude_harness():
    assert cm.reading("claude", 1, 400_000, fixed=58_000)["context_fixed"] == 58_000
    assert cm.reading("claude", 1, 131_072, fixed=0, local=True)["context_fixed"] == 0
    assert cm.reading("codex", 1, 258_400, fixed=58_000)["context_fixed"] is None
    assert cm.reading("grok", 1, 256_000, fixed=58_000)["context_fixed"] is None


# ───────────────────────────── the scale starts at the fixed part ───────────────────────────────
@pytest.mark.parametrize("window,local,fixed,warn,red,early", [
    (100_000, True, 58_000, 65_200, 66_550, 65_650),
    (400_000, False, 58_000, 305_200, 351_550, 320_650),
    (131_072, True, 10_000, 80_458, 93_669, 84_861),          # uneven spans: up, up, down
    (400_000, False, 0, 293_600, 348_650, 311_950),
    (100_000, True, 67_000, 53_600, 63_650, 56_950),          # fixed not below the point: from zero
    (100_000, True, 90_000, 53_600, 63_650, 56_950),
], ids=["small", "400K", "uneven", "zero", "at-the-point", "over-the-point"])
def test_the_scale_starts_at_the_fixed_part(window, local, fixed, warn, red, early):
    r = cm.reading("claude", 1, window, fixed=fixed, local=local)
    assert (r["context_warn_at"], r["context_warn_red"], r["context_early_at"]) == (warn, red, early)
    assert r["context_fixed"] == fixed and r["context_warn_basis"] == "capacity"


def test_cost_caps_still_win_over_a_scale_moved_by_the_fixed_part():
    r = cm.reading("claude", 1, 1_000_000, fixed=58_000)
    assert (r["context_warn_at"], r["context_warn_red"], r["context_early_at"], r["context_warn_basis"]) == (
        500_000, 700_000, 750_000, "cost")


def test_a_fixed_part_does_not_move_another_engines_scale():
    r = cm.reading("grok", 1, 256_000, fixed=58_000)
    assert (r["context_warn_at"], r["context_fixed"]) == (163_840, None)


# ───────────────────────────── early_due ────────────────────────────────────────────────────────
@pytest.mark.parametrize("tokens,after,fixed,due", [
    (90_000, None, None, True),
    (83_360, None, None, False),            # below the early point
    (90_000, None, 58_000, True),
    (90_000, None, 70_000, False),          # the fixed part fills most of the window
    (90_000, 70_000, 10_000, False),        # the last compaction counts, not the fixed part
    (90_000, 40_000, 80_000, True),
    (90_000, 65_482, None, True),           # exactly a quarter of the point added
    (90_000, 65_483, None, False),
])
def test_early_due(tokens, after, fixed, due):
    assert cm.early_due(tokens, early_at=83_361, compact_at=98_072, after_compact=after, fixed=fixed) is due


@pytest.mark.parametrize("bad", [None, True, -1, 1.5, "90000"])
def test_early_due_is_false_on_unknown_values(bad):
    assert cm.early_due(bad, early_at=83_361, compact_at=98_072) is False
    assert cm.early_due(90_000, early_at=bad, compact_at=98_072) is False
    assert cm.early_due(90_000, early_at=83_361, compact_at=bad) is False
    assert cm.early_due(90_000, early_at=83_361, compact_at=98_072, after_compact=bad, fixed=bad) is True


# ───────────────────────────── cost caps ────────────────────────────────────────────────────────
def test_cost_caps_defaults():
    assert cm.cost_caps() == (500_000, 700_000, 750_000)


def test_cost_caps_are_read_at_call_time_and_win_only_when_lower(monkeypatch):
    monkeypatch.setenv("CONTEXT_WARN_AT", "200000")
    monkeypatch.setenv("CONTEXT_WARN_RED", "250000")
    monkeypatch.setenv("CONTEXT_ROTATE_AT", "260000")
    assert cm.cost_caps() == (200_000, 250_000, 260_000)
    r = cm.reading("claude", 1, 400_000)
    assert thresholds(r) == (400_000, 367_000, 200_000, 250_000, 260_000, "cost")
    # nobody but a cloud Claude chat has cost limits
    assert cm.reading("codex", 1, 258_400)["context_warn_at"] == 195_840
    assert cm.reading("grok", 1, 256_000)["context_warn_at"] == 163_840


def test_old_alias_context_warn_yellow(monkeypatch):
    monkeypatch.setenv("CONTEXT_WARN_YELLOW", "123000")
    assert cm.cost_caps()[0] == 123_000
    monkeypatch.setenv("CONTEXT_WARN_AT", "124000")
    assert cm.cost_caps()[0] == 124_000          # the canonical name wins over the alias


@pytest.mark.parametrize("junk", ["", "lots", "-5", "0", "1.5"])
def test_unusable_cost_cap_values_are_ignored(monkeypatch, junk):
    for name in ("CONTEXT_WARN_AT", "CONTEXT_WARN_RED", "CONTEXT_ROTATE_AT"):
        monkeypatch.setenv(name, junk)
    monkeypatch.setenv("CONTEXT_WARN_YELLOW", "123000")
    assert cm.cost_caps() == (123_000, 700_000, 750_000)


def test_local_claude_has_no_cost_caps(monkeypatch):
    monkeypatch.setenv("CONTEXT_WARN_AT", "1000")
    monkeypatch.setenv("CONTEXT_WARN_RED", "2000")
    monkeypatch.setenv("CONTEXT_ROTATE_AT", "3000")
    r = cm.reading("claude", 1, 1_000_000, local=True)
    assert thresholds(r) == (1_000_000, 967_000, 773_600, 918_650, 821_950, "capacity")


def test_a_cap_equal_to_the_capacity_point_does_not_change_the_basis(monkeypatch):
    monkeypatch.setenv("CONTEXT_WARN_AT", "293600")
    assert cm.reading("claude", 1, 400_000)["context_warn_basis"] == "capacity"


# ───────────────────────────── the command ──────────────────────────────────────────────────────
@pytest.mark.parametrize("text,is_cmd,focus", [
    ("/compact", True, ""), ("  /compact  ", True, ""), ("/compact keep the plan ", True, "keep the plan"),
    ("/compact\nkeep:\n- a\n- b", True, "keep:\n- a\n- b"), ("/compaction", False, ""),
    ("please /compact", False, ""), ("/Compact", False, ""), ("", False, ""), (None, False, ""), (7, False, ""),
])
def test_compact_command(text, is_cmd, focus):
    assert cm.is_compact_command(text) is is_cmd
    assert cm.compact_focus(text) == focus


# ───────────────────────────── the store ────────────────────────────────────────────────────────
def stored(data: Path) -> dict:
    return json.loads((data / "context_readings.json").read_text())


def test_remember_recall_drop_round_trip(tmp_path):
    before = time.time()
    cm.remember(tmp_path, "claude", SID, tokens=61_000, window=400_000, compact=367_000, fixed=58_000,
                approx=True, model="opus")
    got = cm.recall(tmp_path, "claude", SID)
    assert before <= got.pop("ts") <= time.time()
    assert got == {"tokens": 61_000, "window": 400_000, "compact": 367_000, "fixed": 58_000, "approx": True,
                   "model": "opus", "local": False, "after_compact": None}
    assert set(stored(tmp_path)["sessions"]) == {f"claude:{SID}"}
    assert set(stored(tmp_path)["models"]) == {"claude:opus"}
    assert cm.model_limits(tmp_path, "claude", "opus") == {"window": 400_000, "compact": 367_000, "fixed": 58_000}
    # providers do not share ids
    assert cm.recall(tmp_path, "grok", SID) is None and cm.model_limits(tmp_path, "grok", "opus") is None
    assert cm.drop(tmp_path, "grok", SID) == 0
    assert cm.drop(tmp_path, "claude", SID) == 1
    assert cm.recall(tmp_path, "claude", SID) is None
    assert cm.drop(tmp_path, "claude", SID) == 0
    assert cm.model_limits(tmp_path, "claude", "opus")["window"] == 400_000   # numbers of a model stay
    assert [p.name for p in tmp_path.iterdir()] == ["context_readings.json"]   # no temp file left


def test_a_known_window_is_kept_when_a_later_call_has_none(tmp_path):
    cm.remember(tmp_path, "claude", SID, tokens=10, window=400_000, compact=367_000, fixed=5, model="opus")
    cm.remember(tmp_path, "claude", SID, tokens=20, model="opus")
    got = cm.recall(tmp_path, "claude", SID)
    assert (got["tokens"], got["window"], got["compact"], got["fixed"]) == (20, 400_000, 367_000, 5)
    assert cm.model_limits(tmp_path, "claude", "opus")["window"] == 400_000
    cm.remember(tmp_path, "claude", SID, tokens=30)            # no model named: the session keeps it
    got = cm.recall(tmp_path, "claude", SID)
    assert (got["window"], got["model"]) == (400_000, "opus")


def test_a_new_session_takes_the_window_of_the_same_model_but_not_anothers_fixed_part(tmp_path):
    cm.remember(tmp_path, "claude", "s1", tokens=10, window=400_000, compact=367_000, fixed=5, model="opus")
    cm.remember(tmp_path, "claude", "s2", tokens=20, model="opus")
    got = cm.recall(tmp_path, "claude", "s2")
    assert (got["window"], got["compact"], got["fixed"]) == (400_000, 367_000, None)


def test_another_model_does_not_inherit_the_old_window(tmp_path):
    cm.remember(tmp_path, "claude", SID, tokens=10, window=400_000, compact=367_000, fixed=5, model="opus")
    cm.remember(tmp_path, "claude", SID, tokens=20, model="haiku")
    got = cm.recall(tmp_path, "claude", SID)
    assert (got["window"], got["compact"], got["fixed"], got["model"]) == (None, None, None, "haiku")
    assert cm.model_limits(tmp_path, "claude", "haiku") is None


def test_a_compaction_point_does_not_move_to_a_new_window(tmp_path):
    cm.remember(tmp_path, "claude", SID, tokens=10, window=400_000, compact=367_000, model="opus")
    cm.remember(tmp_path, "claude", SID, tokens=20, window=1_000_000, model="opus")
    assert cm.recall(tmp_path, "claude", SID)["compact"] is None
    assert cm.model_limits(tmp_path, "claude", "opus") == {"window": 1_000_000, "compact": None, "fixed": None}


@pytest.mark.parametrize("size", [None, 0, -1, True, 1.5, "10"])
def test_a_size_that_is_not_positive_changes_nothing(tmp_path, size):
    cm.remember(tmp_path / "new", "claude", SID, tokens=size, window=400_000, model="opus")
    assert not (tmp_path / "new").exists()
    cm.remember(tmp_path, "claude", SID, tokens=10, window=400_000, model="opus")
    before = (tmp_path / "context_readings.json").read_bytes()
    cm.remember(tmp_path, "claude", SID, tokens=size, window=1_000_000, compact=5, fixed=5, model="opus",
                after_compact=5)
    assert (tmp_path / "context_readings.json").read_bytes() == before


def test_after_compact_stays_until_a_later_call_gives_a_new_one(tmp_path):
    cm.remember(tmp_path, "claude", SID, tokens=24_000, after_compact=24_000, model="opus")
    cm.remember(tmp_path, "claude", SID, tokens=90_000, model="opus")
    assert cm.recall(tmp_path, "claude", SID)["after_compact"] == 24_000
    cm.remember(tmp_path, "claude", SID, tokens=95_000, model="haiku", local=True)   # same conversation
    assert cm.recall(tmp_path, "claude", SID)["after_compact"] == 24_000
    cm.remember(tmp_path, "claude", SID, tokens=31_000, after_compact=31_000)
    assert cm.recall(tmp_path, "claude", SID)["after_compact"] == 31_000


def test_local_and_cloud_models_of_one_name_are_kept_apart(tmp_path):
    cm.remember(tmp_path, "claude", "c", tokens=1, window=1_000_000, model="m")
    cm.remember(tmp_path, "claude", "l", tokens=1, window=131_072, model="m", local=True)
    assert cm.model_limits(tmp_path, "claude", "m")["window"] == 1_000_000
    assert cm.model_limits(tmp_path, "claude", "m", local=True)["window"] == 131_072
    cm.remember(tmp_path, "claude", "c2", tokens=1, model="m")          # survives a rewrite, both keys
    assert cm.model_limits(tmp_path, "claude", "m", local=True)["window"] == 131_072
    assert cm.recall(tmp_path, "claude", "c2")["window"] == 1_000_000


def test_a_backend_switch_does_not_keep_the_old_limits(tmp_path):
    cm.remember(tmp_path, "claude", SID, tokens=10, window=400_000, compact=367_000, fixed=5, model="m")
    cm.remember(tmp_path, "claude", SID, tokens=20, model="m", local=True)
    got = cm.recall(tmp_path, "claude", SID)
    assert (got["window"], got["compact"], got["fixed"], got["local"]) == (None, None, None, True)
    cm.remember(tmp_path, "claude", SID, tokens=30, window=400_000, fixed=5, model="m", local=True)
    cm.remember(tmp_path, "claude", SID, tokens=40)                       # back to cloud, model not named
    got = cm.recall(tmp_path, "claude", SID)
    assert (got["window"], got["fixed"], got["model"]) == (None, None, None)


def test_limits_for_a_session_under_a_model_and_backend(tmp_path):
    cm.remember(tmp_path, "claude", SID, tokens=1, window=400_000, compact=367_000, fixed=5, model="opus")
    cm.remember(tmp_path, "claude", "other", tokens=1, window=200_000, compact=167_000, fixed=9, model="haiku")
    cm.remember(tmp_path, "claude", "third", tokens=1, window=1_000_000, compact=967_000, fixed=7, model="opus")
    own = {"window": 400_000, "compact": 367_000, "fixed": 5}
    assert cm.limits_for(tmp_path, "claude", SID, "opus") == own          # not the model's newer ones
    assert cm.limits_for(tmp_path, "claude", SID, "haiku") == {"window": 200_000, "compact": 167_000, "fixed": 9}
    assert cm.limits_for(tmp_path, "claude", SID, "opus", local=True) is None
    assert cm.limits_for(tmp_path, "claude", SID, "unseen") is None
    assert cm.limits_for(tmp_path, "claude", "no-such", "opus") == cm.model_limits(tmp_path, "claude", "opus")
    assert cm.limits_for(tmp_path, "claude", None, None) is None
    assert cm.limits_for(None, "claude", SID, "opus") is None


def test_limits_for_fills_what_the_session_never_measured(tmp_path):
    cm.remember(tmp_path, "claude", SID, tokens=1, model="opus")                  # nothing known yet
    assert cm.limits_for(tmp_path, "claude", SID, "opus") is None
    cm.remember(tmp_path, "claude", "other", tokens=1, window=400_000, compact=367_000, fixed=9, model="opus")
    assert cm.limits_for(tmp_path, "claude", SID, "opus") == {"window": 400_000, "compact": 367_000, "fixed": 9}


def test_the_store_keeps_raw_facts_the_policy_is_applied_when_read(tmp_path):
    cm.remember(tmp_path, "claude", SID, tokens=10, window=131_072, model="qwen3:30b", local=True)
    got = cm.recall(tmp_path, "claude", SID)
    assert got["local"] is True and got["compact"] is None
    assert cm.reading("claude", got["tokens"], got["window"], local=got["local"])["context_warn_at"] == 78_458


@pytest.mark.parametrize("content", [b"{not json", b"", b"\xff\xfe", b"[1,2]", b'"text"', b"[" * 100_000,
                                     b'{"sessions": [], "models": 5}', b'{"sessions": {"claude:x": "y"}}'],
                         ids=["broken", "empty", "binary", "list", "string", "deeply-nested", "wrong-types",
                              "wrong-entry"])
def test_a_corrupt_store_is_an_empty_store(tmp_path, content):
    (tmp_path / "context_readings.json").write_bytes(content)
    assert cm.recall(tmp_path, "claude", "x") is None
    assert cm.model_limits(tmp_path, "claude", "opus") is None
    assert cm.drop(tmp_path, "claude", "x") == 0
    cm.remember(tmp_path, "claude", "x", tokens=1)
    assert cm.recall(tmp_path, "claude", "x")["tokens"] == 1


def test_a_missing_data_dir(tmp_path, monkeypatch):
    data = tmp_path / "not" / "there"
    assert cm.recall(data, "claude", SID) is None
    assert cm.model_limits(data, "claude", "opus") is None
    assert cm.drop(data, "claude", SID) == 0
    assert not data.exists()                       # reading and dropping create nothing
    cm.remember(data, "claude", SID, tokens=3)
    assert cm.recall(data, "claude", SID)["tokens"] == 3
    # no data dir at all must not write into the current directory
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    for nothing in (None, ""):
        cm.remember(nothing, "claude", SID, tokens=3, window=5, model="opus")
        assert cm.recall(nothing, "claude", SID) is None
        assert cm.model_limits(nothing, "claude", "opus") is None
        assert cm.drop(nothing, "claude", SID) == 0
    assert list(cwd.iterdir()) == []


def test_the_store_never_raises(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    cm.remember(blocker / "data", "claude", SID, tokens=1)         # the data dir cannot exist
    assert cm.recall(blocker / "data", "claude", SID) is None
    assert cm.drop(blocker / "data", "claude", SID) == 0
    assert cm.recall(object(), "claude", SID) is None


def test_a_failed_write_leaves_the_old_store_and_no_temp_file(tmp_path, monkeypatch):
    cm.remember(tmp_path, "claude", SID, tokens=1)

    def boom(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(cm.os, "replace", boom)
    cm.remember(tmp_path, "claude", SID, tokens=2)
    assert cm.drop(tmp_path, "claude", SID) == 0                   # not dropped, and it says so
    assert cm.recall(tmp_path, "claude", SID)["tokens"] == 1
    assert [p.name for p in tmp_path.iterdir()] == ["context_readings.json"]


def test_at_most_800_sessions_the_oldest_goes(tmp_path):
    assert cm.MAX_SESSIONS == 800
    sessions = {f"claude:s{i}": {"tokens": 1, "ts": 1000 + i} for i in range(800)}
    # the oldest by ts is neither first nor last in the file
    sessions["claude:s400"]["ts"] = 1
    (tmp_path / "context_readings.json").write_text(json.dumps({"sessions": sessions, "models": {}}))
    cm.remember(tmp_path, "claude", "new", tokens=2)
    kept = stored(tmp_path)["sessions"]
    assert len(kept) == 800 and "claude:new" in kept and "claude:s400" not in kept and "claude:s0" in kept
    cm.remember(tmp_path, "claude", "new", tokens=3)               # an update evicts nobody
    assert len(stored(tmp_path)["sessions"]) == 800 and "claude:s0" in stored(tmp_path)["sessions"]


def test_two_threads_writing_at_once_lose_nothing(tmp_path, monkeypatch):
    real_load = cm._load

    def slow_load(path):
        store = real_load(path)
        time.sleep(0.002)                                          # widen the read-modify-write window
        return store
    monkeypatch.setattr(cm, "_load", slow_load)
    start = threading.Barrier(2)

    def write(name):
        start.wait()
        for i in range(25):
            cm.remember(tmp_path, "claude", f"{name}-{i}", tokens=i + 1)

    threads = [threading.Thread(target=write, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(stored(tmp_path)["sessions"]) == 50


def test_nothing_textual_gets_into_the_store(tmp_path):
    text = "please remember my secret plan"
    cm.remember(tmp_path, "claude", text, tokens=1, window=5, model="opus")        # text as a session id
    cm.remember(tmp_path, text, SID, tokens=1, window=5, model="opus")             # as a provider
    assert cm.recall(tmp_path, "claude", text) is None
    cm.remember(tmp_path, "claude", SID, tokens=text, window=text, compact=text, fixed=text,
                approx=text, model=text, local=text)
    cm.remember(tmp_path, "claude", SID, tokens=7, window=text, compact=text, fixed=text,
                approx=text, model=text, local=text, after_compact=text)
    cm.remember(tmp_path, "claude", "x" * 201, tokens=1)
    raw = (tmp_path / "context_readings.json").read_text()
    assert "secret" not in raw and "x" * 201 not in raw
    got = cm.recall(tmp_path, "claude", SID)
    assert got.pop("ts") > 0
    assert got == {"tokens": 7, "window": None, "compact": None, "fixed": None, "approx": False,
                   "model": None, "local": False, "after_compact": None}


def test_text_already_in_the_file_does_not_survive_a_rewrite(tmp_path):
    text = "please remember my secret plan"
    (tmp_path / "context_readings.json").write_text(json.dumps({
        "note": text,
        "sessions": {f"claude:{SID}": {"tokens": 1, "window": text, "model": text, "summary": text, "ts": text},
                     text: {"tokens": 1}, "claude:two": {"tokens": text}},
        "models": {"claude:opus": {"window": 5, "summary": text}, f"claude:{text}": {"window": 5}}}))
    got = cm.recall(tmp_path, "claude", SID)
    assert got["window"] is None and got["model"] is None and got["ts"] == 0 and "summary" not in got
    assert cm.recall(tmp_path, "claude", "two") is None
    cm.remember(tmp_path, "claude", "other", tokens=1)
    assert "secret" not in (tmp_path / "context_readings.json").read_text()


def test_it_is_a_leaf():
    tree = ast.parse((ROOT / "context_meter.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            imported.add(node.module.split(".")[0])
    assert imported <= set(sys.stdlib_module_names)
