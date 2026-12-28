"""The judging logic of tools/live_smoke.py's compaction step (spec-102 A4), without any model call."""
import importlib.util
import json
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "live_smoke", Path(__file__).resolve().parents[1] / "tools" / "live_smoke.py")
smoke = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(smoke)

START = {"type": "compact_start", "trigger": "manual", "pre_tokens": 45_000, "started_at": 1.0}
DONE = {"type": "compact", "trigger": "manual", "pre_tokens": 45_000, "post_tokens": 30_000,
        "post_approx": False, "duration_ms": 9000, "item_id": "s1"}
RESULT = {"type": "result", "context_tokens": 30_000}
ROW = {"role": "compact", "uuid": "s1", "trigger": "manual", "pre_tokens": 45_000, "post_tokens": 30_000,
       "duration_ms": 9000}


def _failed_names(checks):
    return [name for name, ok, _ in checks if ok is not True]


def test_a_good_compaction_passes_every_check():
    assert _failed_names(smoke.compact_stream_checks([START, DONE, RESULT])) == []
    assert _failed_names(smoke.compact_row_checks(DONE, ROW)) == []


@pytest.mark.parametrize("events", [
    [DONE, RESULT],                                                   # no start
    [DONE, START, RESULT],                                            # start after the end
    [START, RESULT],                                                  # never finished
    [START, {"type": "compact_failed", "error": "x"}, RESULT],
    [START, {**DONE, "post_approx": True}, RESULT],                   # the CLI was not asked
    [START, {**DONE, "post_tokens": None}, {**RESULT, "context_tokens": None}],
    [START, {**DONE, "post_tokens": 50_000}, {**RESULT, "context_tokens": 50_000}],    # did not shrink
    [START, DONE, {**RESULT, "context_tokens": 45_000}],              # the meter kept the old size
    [START, DONE],                                                    # no result
])
def test_a_broken_stream_is_reported(events):
    assert _failed_names(smoke.compact_stream_checks(events))


@pytest.mark.parametrize("change", [
    {"post_tokens": 14_000}, {"pre_tokens": None}, {"duration_ms": 1}, {"trigger": "auto"}, {"uuid": "other"},
])
def test_a_reloaded_divider_with_other_numbers_is_reported(change):
    assert _failed_names(smoke.compact_row_checks(DONE, {**ROW, **change}))


def test_no_reloaded_divider_is_reported():
    assert _failed_names(smoke.compact_row_checks(DONE, None))


@pytest.mark.parametrize("post,following,ok", [
    (30_000, 30_000, True), (30_000, 34_500, True), (30_000, 25_500, True),
    (30_000, 34_501, False), (30_000, 25_499, False), (15_000, 64_000, False),
    (30_000, None, False), (None, 30_000, False), (30_000, 0, False),
])
def test_the_next_request_must_be_within_15_percent(post, following, ok):
    assert smoke.within_15_percent(post, following) is ok


@pytest.mark.parametrize("post,following,ok", [(15_058, 12_776, True), (15_058, 10_000, False),
                                               (60_000, 52_000, True), (60_000, 50_000, False)])
def test_a_small_thread_gets_an_allowance_in_tokens(post, following, ok):
    assert smoke.within_15_percent(post, following, or_tokens=4_000) is ok


def test_the_next_request_is_the_first_main_thread_usage_after_the_last_boundary(tmp_path):
    def answer(size, **more):
        return {"type": "assistant", "message": {"model": "m", "usage": {
            "input_tokens": 10, "cache_creation_input_tokens": 90, "cache_read_input_tokens": size - 100}}, **more}
    boundary = {"type": "system", "subtype": "compact_boundary", "compactMetadata": {}}
    path = tmp_path / "s.jsonl"
    lines = [answer(90_000), boundary, answer(20_000), boundary, answer(5_000, isSidechain=True),
             {"type": "assistant", "message": {"model": "<synthetic>", "usage": {"input_tokens": 0}}},
             answer(31_000), answer(33_000)]
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\nnot json\n")
    assert smoke.next_request_after_boundary(path) == 31_000
    path.write_text(json.dumps(answer(90_000)) + "\n" + json.dumps(boundary) + "\n")
    assert smoke.next_request_after_boundary(path) is None
    assert smoke.next_request_after_boundary(tmp_path / "absent.jsonl") is None


def test_codex_is_switched_on_in_the_private_cockpit_only_when_asked(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", "/tmp/some-codex-home")
    assert "CODEX_ENABLED" not in smoke._child_env(1, "p", tmp_path)
    env = smoke._child_env(1, "p", tmp_path, codex=True)
    assert env["CODEX_ENABLED"] == "true" and env["CODEX_HOME"] == "/tmp/some-codex-home"
