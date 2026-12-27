"""
Codex subscription limits behind the usage badge.

The badge showed "—" for Codex from the day the row was added (2026-08) until 2026-12-27: the
adapter waited for the pushed `account/rateLimits/updated`, and the SDK never hands that to a
turn's own stream (no turn id -> its global queue). The app-server does answer a direct question
(`account/rateLimits/read`), so the cockpit asks. These tests pin the asking, the persistence and
the shaping.
"""
import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import codex_engine as _codex


def _snapshot(**over):
    snap = {
        "planType": "team",
        "limitName": "gpt-5.6",
        "primary": {"usedPercent": 42, "resetsAt": int(time.time()) + 7200,
                    "windowDurationMins": 300},
        "secondary": {"usedPercent": 71, "resetsAt": int(time.time()) + 400000,
                      "windowDurationMins": 10080},
        "credits": {"hasCredits": True, "unlimited": False, "balance": "12.00"},
    }
    snap.update(over)
    return snap


def test_snapshot_round_trips_to_ui_rows(tmp_path):
    _codex._save_rate_limits(tmp_path, _snapshot())
    ui = _codex.rate_limits_for_ui(tmp_path)
    assert ui["plan_type"] == "team"
    assert ui["ts"] > 0
    assert ui["limits"]["primary"]["utilization"] == 0.42
    assert ui["limits"]["primary"]["label"] == "5-hour window"
    assert ui["limits"]["primary"]["status"] == "allowed"
    assert ui["limits"]["secondary"]["utilization"] == 0.71
    assert ui["limits"]["secondary"]["label"] == "Week"
    # Credits are present, so no scary empty-wallet row.
    assert "credits" not in ui["limits"]


def test_empty_credits_surface_as_a_row(tmp_path):
    """The failure actually hit in production: auth fine, plan fine, wallet empty."""
    _codex._save_rate_limits(tmp_path, _snapshot(
        credits={"hasCredits": False, "unlimited": False, "balance": "0.00"}))
    ui = _codex.rate_limits_for_ui(tmp_path)
    assert ui["limits"]["credits"]["status"] == "rejected"
    assert "empty" in ui["limits"]["credits"]["label"].lower()


def test_unlimited_credits_do_not_add_a_row(tmp_path):
    _codex._save_rate_limits(tmp_path, _snapshot(
        credits={"hasCredits": False, "unlimited": True, "balance": None}))
    assert "credits" not in _codex.rate_limits_for_ui(tmp_path)["limits"]


def test_rate_limit_reached_marks_windows_rejected(tmp_path):
    _codex._save_rate_limits(tmp_path, _snapshot(rateLimitReachedType="primary"))
    ui = _codex.rate_limits_for_ui(tmp_path)
    assert ui["limits"]["primary"]["status"] == "rejected"
    assert ui["limits"]["secondary"]["status"] == "rejected"


def test_relative_resets_at_is_converted_to_absolute(tmp_path):
    """A small resetsAt cannot be a unix timestamp; treating it as one renders 1970."""
    _codex._save_rate_limits(tmp_path, _snapshot(
        primary={"usedPercent": 10, "resetsAt": 600, "windowDurationMins": 300}))
    row = _codex.rate_limits_for_ui(tmp_path)["limits"]["primary"]
    assert row["resets_at"] > time.time() + 500


def test_window_labels_cover_odd_durations(tmp_path):
    _codex._save_rate_limits(tmp_path, _snapshot(
        primary={"usedPercent": 5, "resetsAt": None, "windowDurationMins": 90},
        secondary={"usedPercent": 5, "resetsAt": None, "windowDurationMins": 20160}))
    limits = _codex.rate_limits_for_ui(tmp_path)["limits"]
    assert limits["primary"]["label"] == "90-minute window"
    assert limits["secondary"]["label"] == "2 weeks"
    assert limits["primary"]["resets_at"] is None


def test_missing_or_unreadable_file_is_none(tmp_path):
    assert _codex.rate_limits_for_ui(tmp_path) is None
    (tmp_path / "codex_rate_limits.json").write_text("{not json")
    assert _codex.rate_limits_for_ui(tmp_path) is None
    assert _codex.rate_limits_for_ui(None) is None


def test_snapshot_without_usable_windows_is_none(tmp_path):
    _codex._save_rate_limits(tmp_path, {"planType": "team"})
    assert _codex.rate_limits_for_ui(tmp_path) is None


def test_save_is_atomic_and_leaves_no_temp(tmp_path):
    _codex._save_rate_limits(tmp_path, _snapshot())
    _codex._save_rate_limits(tmp_path, _snapshot(primary={"usedPercent": 99, "resetsAt": None,
                                                          "windowDurationMins": 300}))
    assert not list(tmp_path.glob("*.tmp"))
    stored = json.loads((tmp_path / "codex_rate_limits.json").read_text())
    assert stored["snapshot"]["primary"]["usedPercent"] == 99


def test_save_tolerates_a_bad_dir_and_empty_snapshot(tmp_path):
    _codex._save_rate_limits(None, _snapshot())          # must not raise
    _codex._save_rate_limits(tmp_path, {})               # nothing to store
    assert not (tmp_path / "codex_rate_limits.json").exists()


def test_only_the_spent_window_is_rejected(tmp_path):
    """The weekly limit is gone, the 5-hour one is not: marking both would put "3%, resets in 2h"
    on the pill of a subscription that is cut off for days."""
    _codex._save_rate_limits(tmp_path, _snapshot(
        rateLimitReachedType="rate_limit_reached",
        primary={"usedPercent": 3, "resetsAt": None, "windowDurationMins": 300},
        secondary={"usedPercent": 100, "resetsAt": None, "windowDurationMins": 10080}))
    limits = _codex.rate_limits_for_ui(tmp_path)["limits"]
    assert limits["primary"]["status"] == "allowed"
    assert limits["secondary"]["status"] == "rejected"


# ── asking: account/rateLimits/read ─────────────────────────────────────────────────────────

# The live answer of 2026-12-27 (codex-cli 0.180.0), ids and empty keys dropped.
_ANSWER = {
    "ordinaryUsageAllowed": True,
    "rateLimits": {
        "limitId": "codex", "limitName": None, "planType": "team", "rateLimitReachedType": None,
        "primary": {"usedPercent": 0, "windowDurationMins": 300, "resetsAt": 4_102_444_800},
        "secondary": {"usedPercent": 16, "windowDurationMins": 10080, "resetsAt": 4_102_900_000},
        "credits": {"hasCredits": False, "unlimited": False, "balance": None},
    },
}


class _FakeCodex:
    """The part of AsyncCodex the read uses. Like the real one it does NOT close itself when entering
    is cancelled: the SDK cleans up on `except Exception`, and a cancellation is not one."""

    def __init__(self, answer):
        self.answer, self.calls, self.closed = answer, [], False
        self._client = self

    async def __aenter__(self):
        return self

    async def close(self):
        self.closed = True

    async def request(self, method, params, *, response_model):
        self.calls.append(method)
        if isinstance(self.answer, Exception):
            raise self.answer
        return response_model.model_validate(self.answer)


@pytest.fixture
def fake_codex(monkeypatch):
    def install(answer):
        fake = _FakeCodex(answer)
        monkeypatch.setattr(_codex, "_sdk", lambda: (lambda: fake, None, None))
        return fake
    return install


async def test_a_refresh_asks_codex_and_stores_the_answer(tmp_path, fake_codex):
    fake = fake_codex(_ANSWER)
    await _codex.refresh_rate_limits(tmp_path)
    assert fake.calls == ["account/rateLimits/read"] and fake.closed
    ui = _codex.rate_limits_for_ui(tmp_path)
    assert ui["plan_type"] == "team" and time.time() - ui["ts"] < 5
    assert ui["limits"]["primary"]["utilization"] == 0
    assert ui["limits"]["secondary"]["utilization"] == 0.16


async def test_an_empty_wallet_is_not_an_alarm_while_the_plan_still_serves(tmp_path, fake_codex):
    """`credits` is the optional top-up: empty on a healthy Team seat. Codex says itself whether
    ordinary usage is allowed, and a red row next to 16 % would be a false alarm."""
    fake_codex(_ANSWER)
    await _codex.refresh_rate_limits(tmp_path)
    assert "credits" not in _codex.rate_limits_for_ui(tmp_path)["limits"]

    _codex._limits_state["checked"] = 0.0
    fake_codex({**_ANSWER, "ordinaryUsageAllowed": False})
    await _codex.refresh_rate_limits(tmp_path)
    assert _codex.rate_limits_for_ui(tmp_path)["limits"]["credits"]["status"] == "rejected"


async def test_a_fresh_reading_is_not_asked_for_again(tmp_path, fake_codex):
    fake = fake_codex(_ANSWER)
    await _codex.refresh_rate_limits(tmp_path)
    assert _codex.refresh_rate_limits(tmp_path) is None
    assert len(fake.calls) == 1


async def test_two_polls_share_one_read(tmp_path, fake_codex):
    fake = fake_codex(_ANSWER)
    a, b = _codex.refresh_rate_limits(tmp_path), _codex.refresh_rate_limits(tmp_path)
    assert a is b
    await a
    assert len(fake.calls) == 1


async def test_a_failed_read_keeps_the_last_numbers_and_waits_before_retrying(tmp_path, fake_codex):
    """A signed-out Codex must not start a process on every 30 s poll."""
    _codex._save_rate_limits(tmp_path, _snapshot())
    fake = fake_codex(RuntimeError("not signed in"))
    await _codex.refresh_rate_limits(tmp_path)          # must not raise
    assert _codex.rate_limits_for_ui(tmp_path)["limits"]["primary"]["utilization"] == 0.42
    assert _codex.refresh_rate_limits(tmp_path) is None
    assert len(fake.calls) == 1


@pytest.mark.parametrize("where", ["__aenter__", "request"])
async def test_a_codex_that_hangs_is_given_up_and_closed(tmp_path, fake_codex, monkeypatch, where):
    """An unclosed app-server is a leaked process and a blocked worker thread on every retry."""
    fake = fake_codex(_ANSWER)

    async def hang(*_a, **_k):
        await asyncio.sleep(60)
    monkeypatch.setattr(_FakeCodex, where, hang)
    monkeypatch.setattr(_codex, "_LIMITS_TIMEOUT_SEC", 0.05)
    await asyncio.wait_for(_codex.refresh_rate_limits(tmp_path), 5)
    assert fake.closed and _codex.rate_limits_for_ui(tmp_path) is None


async def test_an_answer_without_limits_keeps_the_last_numbers(tmp_path, fake_codex):
    _codex._save_rate_limits(tmp_path, _snapshot())
    fake_codex({"ordinaryUsageAllowed": True, "rateLimits": {}})
    await _codex.refresh_rate_limits(tmp_path)
    assert _codex.rate_limits_for_ui(tmp_path)["limits"]["primary"]["utilization"] == 0.42
