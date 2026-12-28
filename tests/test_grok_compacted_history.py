"""spec-102 §5.3.5: the feed of a compacted Grok session, rebuilt from ``updates.jsonl``.

A compaction rewrites ``chat_history.jsonl``; ``updates.jsonl`` keeps everything. The shapes below are
the ones a real grok 1.0.116 session holds; every text is made up. ``updates.jsonl`` is written by the
model's own shell, so the hostile cases matter as much as the good ones.
"""
from __future__ import annotations

import json
import os

import pytest

import grok_history as gh
import grok_sends
from tests.test_grok_history import CWD, SID, a, call, put_session, q

T = 1795000000000
INJECTED = "What did </user_query> and <user_query>tags</user_query> do?"   # a prompt naming the wrapper
PROMPTS = ["first task", "  second task, with spaces  ", INJECTED, "fourth — ünïcode\n\nand a second paragraph",
           "fifth task"]


@pytest.fixture(autouse=True)
def _data(tmp_path, monkeypatch):
    monkeypatch.setenv("_CARDLOOP_DATA_DIR", str(tmp_path / "data"))


@pytest.fixture
def home(tmp_path):
    return tmp_path / "grok-home"


class Log:
    """Builds ``updates.jsonl`` the way the CLI appends it (compact JSON, one notification a line)."""

    def __init__(self, sid=SID):
        self.sid, self.rows, self.n, self.turn = sid, [], 0, 0

    def add(self, kind, body=None, *, xai=False, meta=None, sid=None):
        self.n += 1
        self.rows.append({
            "timestamp": (T + self.n * 1000) // 1000, "timestamp_us": (T + self.n * 1000) * 1000,
            "method": "_x.ai/session/update" if xai else "session/update",
            "params": {"sessionId": sid or self.sid, "update": {"sessionUpdate": kind, **(body or {})},
                       "_meta": {"eventId": f"{self.sid}-{self.n % 7}", "agentTimestampMs": T + self.n * 1000,
                                 **(meta or {})}}})
        return self

    def user(self, text, **own):
        self.turn += 1
        return self.add("user_message_chunk", {"content": {"type": "text", "text": text},
                                               "_meta": {"promptIndex": self.turn, **own}})

    def says(self, *chunks, stream=1, sid=None):
        for chunk in chunks:
            self.add("agent_message_chunk", {"content": {"type": "text", "text": chunk}},
                     meta={"streamStartMs": stream, "promptId": f"p{self.turn}"}, sid=sid)
        return self

    def tool(self, call_id, name, raw, stream=1, **extra):
        return self.add("tool_call", {"toolCallId": call_id, "title": name, "rawInput": raw,
                                      "_meta": {"x.ai/tool": {"name": name}}, **extra},
                        meta={"streamStartMs": stream, "promptId": f"p{self.turn}"})

    def output(self, call_id, text, status="completed", **extra):
        return self.add("tool_call_update", {"toolCallId": call_id, "status": status,
                                             "content": [{"type": "content", "content": {"type": "text",
                                                                                         "text": text}}], **extra})

    def started(self, tokens=205989):
        return self.add("auto_compact_started", {"tokens_used": tokens, "context_window": 256000}, xai=True)

    def completed(self, before, after, **body):
        return self.add("auto_compact_completed", {"tokens_before": before, "tokens_after": after,
                                                   "summary_preview": None, **body}, xai=True)

    def done(self, elapsed=2000):
        return self.add("turn_completed", {"stop_reason": "end_turn", "elapsed_ms": elapsed}, xai=True)

    def bytes(self) -> bytes:
        return b"".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"
                        for r in self.rows)


def twice_compacted() -> Log:
    """Five operator messages, one automatic and one manual compaction, plus harness noise."""
    log = Log()
    log.user(PROMPTS[0]).add("agent_thought_chunk", {"content": {"type": "text", "text": "hmm"}})
    log.says("Look", "ing.").tool("c1", "read_file", {"target_file": "a.py"})
    log.output("c1", "file body").tool("c2", "grep", {"pattern": "x"}).output("c2", "match")
    log.says("Done one.", stream=2).done()
    log.user(PROMPTS[1])
    log.tool("s1", "spawn_subagent", {"description": "child"}, stream=3)
    log.says("CHILD TEXT", stream=9, sid="01a00000-0000-7000-8000-00000000c41d")
    log.started().add("compaction_checkpoint", {"checkpoint_id": "k1"}, xai=True)
    log.completed(205989, 16152, elapsed_ms=96433).says("Carried on.", stream=4).done()
    log.user("<monitor-event task_id=\"t\">tick</monitor-event>", hideFromScrollback=True)
    log.says("Noted.", stream=5).done()
    log.user(PROMPTS[2]).says("Three.", stream=6).done()
    log.completed(25122, 7532).user("/compact", hostTurn=True).done(elapsed=5615)
    log.user(PROMPTS[3]).says("Four.", stream=7).done()
    log.user(PROMPTS[4])
    log.add("tool_call", {"toolCallId": "ws1", "title": "Web search:", "rawInput": {"variant": "WebSearch"},
                          "_meta": {"backend": True}}, meta={"streamStartMs": 8, "promptId": f"p{log.turn}"})
    log.says("Five.", stream=8)
    log.add("tool_call_update", {"toolCallId": "ws1", "status": "completed",
                                 "rawOutput": {"action": {"query": "rebuilt feed"}}}).done()
    return log


def compacted_chat() -> list:
    """What the rewrite leaves: a summary (not the operator's words) and the newest turn."""
    return [{"type": "system", "content": "x"},
            {"type": "user", "synthetic_reason": "compaction_meta",
             "content": [{"type": "text", "text": "This session is being continued."}]},
            q(PROMPTS[4]), a("Five.")]


def put_compacted(home, log=None, *, chat=None, checkpoints=True, count=2, signals=True, **kw):
    log = log or twice_compacted()
    sdir = put_session(home, CWD, SID, compacted_chat() if chat is None else chat,
                       signals={"compactionCount": count, "contextWindowTokens": 256000} if signals else None,
                       **kw)
    (sdir / "updates.jsonl").write_bytes(log.bytes())
    if checkpoints:
        (sdir / "compaction_checkpoints").mkdir(exist_ok=True)
        (sdir / "compaction_checkpoints" / "k1.json").write_text("{}")
    return sdir


def read(home, **kw):
    return gh.history_feed(SID, CWD, grok_home=home, **kw)


def shape(rows):
    return [(r["role"], r["text"], [t["name"] for t in r["tools"]]) for r in rows]


# ------------------------------------------------------------------------------------------
# A7
# ------------------------------------------------------------------------------------------

def test_every_operator_message_is_there_verified_in_order_with_two_dividers(home, tmp_path):
    put_compacted(home)
    for prompt in PROMPTS:
        assert grok_sends.record(tmp_path / "data", SID, prompt)
    rows, feed_id = read(home)
    assert feed_id == gh.FEED_UPDATES == "grok:updates"
    tagged = grok_sends.tag_rows(rows, grok_sends.sent_fingerprints(tmp_path / "data", SID))
    users = [r for r in tagged if r["role"] == "user"]
    # byte for byte what chat_history.jsonl yields for the same prompt, so the ledger says the same
    today = grok_sends.tag_rows([{"role": "user", "text": gh.user_query_text(q(p))} for p in PROMPTS],
                                grok_sends.sent_fingerprints(tmp_path / "data", SID))
    assert [(r["text"], r["verified"]) for r in users] == [(r["text"], r["verified"]) for r in today]
    # (a prompt that itself names the wrapper tags is cut by both readers alike)
    assert [r["verified"] for r in users] == [True, True, PROMPTS[2] == users[2]["text"], True, True]
    assert [(r["role"], r["text"]) for r in rows] == [
        ("user", "first task"), ("assistant", "Looking."), ("assistant", "Done one."),
        ("user", "second task, with spaces"), ("compact", ""), ("assistant", "Carried on."),
        ("assistant", "Noted."), ("user", users[2]["text"]), ("assistant", "Three."), ("compact", ""),
        ("user", PROMPTS[3]), ("assistant", "Four."), ("user", "fifth task"), ("assistant", "Five.")]
    assert [t["name"] for t in rows[1]["tools"]] == ["Read", "Grep"]     # one row per model response
    assert rows[-1]["tools"][0]["name"] == "WebSearch"
    assert "rebuilt feed" in rows[-1]["tools"][0]["summary"]
    assert not any("CHILD" in r["text"] or "monitor-event" in r["text"] or r["text"] == "/compact" for r in rows)


def test_compact_rows_and_row_identity(home):
    put_compacted(home)
    rows, _ = read(home)
    auto, manual = [r for r in rows if r["role"] == "compact"]
    assert {k: v for k, v in auto.items() if k not in ("uuid", "ts")} == {
        "role": "compact", "text": "", "tools": [], "trigger": "auto", "pre_tokens": 205989,
        "post_tokens": 16152, "post_approx": True, "duration_ms": 96433}
    # a manual one reports no duration: its turn's does
    assert (manual["trigger"], manual["pre_tokens"], manual["post_tokens"], manual["duration_ms"]) == (
        "manual", 25122, 7532, 5615)
    for row in (auto, manual):
        event, at = row["uuid"].split("@")
        assert event.startswith(SID + "-") and int(at) == row["ts"]
    assert len({r["uuid"] for r in rows}) == len(rows)
    stamps = [r["ts"] for r in rows]
    assert stamps == sorted(stamps) and stamps[0] == T + 1000
    assert rows == read(home)[0]                    # stable across reads


def test_the_same_event_id_in_two_processes_gives_two_rows(home):
    """The CLI counts events per process: two `/compact` turns both report `<sid>-6`."""
    log = Log().user("a").says("b")
    for at in (T + 50000, T + 90000):
        log.add("auto_compact_completed", {"tokens_before": 9, "tokens_after": 3}, xai=True,
                meta={"eventId": f"{SID}-6", "agentTimestampMs": at})
    put_compacted(home, log)
    ids = [r["uuid"] for r in read(home)[0] if r["role"] == "compact"]
    assert ids == [f"{SID}-6@{T + 50000}", f"{SID}-6@{T + 90000}"]


def test_a_duration_is_not_borrowed_from_a_turn_that_went_on(home):
    log = Log().user("a").completed(100, 10).says("carried on").done(elapsed=777)
    put_compacted(home, log)
    assert [r["duration_ms"] for r in read(home)[0] if r["role"] == "compact"] == [None]


def test_automatic_duration_from_the_start_when_none_is_reported(home):
    put_compacted(home, Log().user("a").started().completed(100, 10))
    assert [r["duration_ms"] for r in read(home)[0] if r["role"] == "compact"] == [1000]


def test_a_failed_automatic_compaction_does_not_colour_the_next_one(home):
    log = Log().user("a").started(500).add("auto_compact_failed", {"error": "x"}, xai=True)
    log.completed(100, 10)
    put_compacted(home, log)
    assert [(r["trigger"], r["pre_tokens"]) for r in read(home)[0] if r["role"] == "compact"] == [("manual", 100)]


# ------------------------------------------------------------------------------------------
# a session that never compacted keeps the old reader
# ------------------------------------------------------------------------------------------

def test_never_compacted_session_is_read_exactly_as_before(home, tmp_path):
    chat, log = [], Log()
    for i, prompt in enumerate(PROMPTS):
        chat += [q(prompt), a("Look.", [call("read_file", {"target_file": "a.py"}, f"c{i}")]), a(f"Answer {i}.")]
        log.user(prompt).says("Look.", stream=10 * i).tool(f"c{i}", "read_file", {"target_file": "a.py"},
                                                           stream=10 * i)
        log.output(f"c{i}", "body").says(f"Answer {i}.", stream=10 * i + 1).done()
    sdir = put_compacted(home, log, chat=chat, checkpoints=False, count=0)
    rows, feed_id = read(home)
    assert feed_id == gh.FEED_CHAT == "grok:chat"
    assert rows == gh._messages(sdir / "chat_history.jsonl", SID, 100, gh.default_format_tool)
    assert all("ts" not in r for r in rows) and rows[0]["uuid"] == f"{SID}:0"
    # and the rebuilt reader agrees with it on the same session
    rebuilt = gh._update_messages(sdir / "updates.jsonl", SID, 100, gh.default_format_tool,
                                  max_bytes=gh.MAX_READ_BYTES)
    assert shape(rebuilt) == shape(rows)
    assert [r["tools"] for r in rebuilt] == [r["tools"] for r in rows]


@pytest.mark.parametrize("how", ["checkpoints", "count"])
def test_either_sign_of_a_compaction_switches_the_reader(home, how):
    put_compacted(home, checkpoints=how == "checkpoints", count=1 if how == "count" else 0)
    assert read(home)[1] == gh.FEED_UPDATES


def test_an_empty_checkpoints_directory_is_not_a_compaction(home):
    sdir = put_compacted(home, checkpoints=False, count=0)
    (sdir / "compaction_checkpoints").mkdir()
    assert read(home)[1] == gh.FEED_CHAT


def test_a_compact_command_is_never_a_user_row(home):
    put_session(home, CWD, SID, [q("hello"), q("/compact"), q("/compact keep the plan"), q("/compactor")])
    assert [r["text"] for r in read(home)[0]] == ["hello", "/compactor"]
    put_compacted(home, Log().user("hello").user("/compact").user("/compact focus"))
    assert [r["text"] for r in read(home)[0]] == ["hello"]


# ------------------------------------------------------------------------------------------
# hostile and broken files
# ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("broken", ["missing", "symlink", "garbage", "fifo"])
def test_unreadable_updates_fall_back_to_chat_history(home, tmp_path, broken):
    sdir = put_compacted(home)
    path = sdir / "updates.jsonl"
    path.unlink()
    if broken == "symlink":
        outside = tmp_path / "outside.jsonl"
        outside.write_bytes(Log().user("OUTSIDE SECRET").bytes())
        path.symlink_to(outside)
    elif broken == "garbage":
        path.write_bytes(b'not json at all "user_message_chunk"\n\xff\xfe\n[1]\n')
    elif broken == "fifo":
        os.mkfifo(path)
    rows, feed_id = read(home)
    assert feed_id == gh.FEED_CHAT and [r["text"] for r in rows] == ["fifth task", "Five."]


def test_wrong_types_and_junk_are_skipped_not_fatal(home):
    log = Log().user("good").says("fine")
    bad = [
        {"params": ["user_message_chunk"]}, {"params": {"sessionId": SID, "update": "user_message_chunk"}},
        {"params": {"sessionId": SID, "update": {"sessionUpdate": ["user_message_chunk"]}}},
    ]
    log.rows += bad
    log.add("user_message_chunk", {"content": "user_message_chunk"})
    log.add("user_message_chunk", {"content": {"type": "text", "text": 7}, "_meta": "junk"})
    log.add("agent_message_chunk", {"content": {"type": "text", "text": {"a": 1}}})
    log.add("tool_call", {"toolCallId": {"x": 1}, "rawInput": "junk", "_meta": "junk"})
    log.add("tool_call", {"toolCallId": "t", "title": "todo_write", "rawInput": {"todos": 5},
                          "_meta": {"x.ai/tool": {"name": "todo_write"}}})
    log.add("tool_call_update", {"toolCallId": "t", "status": "completed", "rawOutput": "junk"})
    log.add("auto_compact_started", {"tokens_used": "lots"}, xai=True)
    log.add("auto_compact_completed", {"tokens_before": "a", "tokens_after": True, "elapsed_ms": []},
            xai=True, meta={"agentTimestampMs": "soon", "eventId": 5})
    log.add("turn_completed", {"elapsed_ms": "long"}, xai=True)
    log.user("still here")
    put_compacted(home, log)
    rows, feed_id = read(home)
    assert feed_id == gh.FEED_UPDATES
    assert [r["text"] for r in rows if r["role"] == "user"] == ["good", "still here"]
    compact = next(r for r in rows if r["role"] == "compact")
    assert compact["pre_tokens"] is None and compact["post_tokens"] is None
    assert compact["duration_ms"] == 1000             # from the two rows' own timestamps
    assert compact["uuid"].startswith(f"{SID}:u")


def test_updates_of_another_session_are_not_read(home):
    log = Log().user("mine")
    log.add("user_message_chunk", {"content": {"type": "text", "text": "not mine"}},
            sid="01a00000-0000-7000-8000-00000000ffff")
    put_compacted(home, log)
    assert [r["text"] for r in read(home)[0]] == ["mine"]


def test_a_giant_line_is_skipped(home, monkeypatch):
    monkeypatch.setattr(gh, "MAX_LINE_BYTES", 2000)
    sdir = put_compacted(home, Log().user("before").user("x" * 5000).user("after"))
    assert [r["text"] for r in read(home)[0]] == ["before", "after"]
    # ... also when the part that fits is complete JSON on its own
    padded = Log().user("padded").bytes().rstrip(b"\n") + b" " * 5000 + b"\n"
    (sdir / "updates.jsonl").write_bytes(padded + Log().user("after").bytes())
    assert [r["text"] for r in read(home)[0]] == ["after"]


def test_a_repeated_tool_call_is_shown_once(home):
    log = Log().user("a").tool("c1", "read_file", {"target_file": "f"}).tool("c1", "read_file", {"target_file": "f"})
    put_compacted(home, log)
    assert [t["name"] for t in read(home)[0][-1]["tools"]] == ["Read"]


def test_a_file_over_the_cap_keeps_the_newest_part(home):
    log = Log()
    for i in range(200):
        log.user(f"message {i:03d}")
    put_compacted(home, log)
    texts = [r["text"] for r in read(home, max_bytes=5000)[0]]
    assert 0 < len(texts) < 50 and texts[-1] == "message 199"
    assert texts == [f"message {i:03d}" for i in range(200 - len(texts), 200)]
    assert [r["text"] for r in read(home, limit=2)[0]] == ["message 198", "message 199"]


def test_bulky_lines_are_not_parsed(home, monkeypatch):
    log = Log().user("a").tool("c1", "read_file", {"target_file": "f"})
    for _ in range(50):
        log.output("c1", "x" * 100)
        log.add("agent_thought_chunk", {"content": {"type": "text", "text": "t"}})
    put_compacted(home, log)
    parsed = []
    real = gh._loads
    monkeypatch.setattr(gh, "_loads", lambda raw: parsed.append(raw) or real(raw))
    assert len(read(home)[0]) == 2
    assert len(parsed) == 2          # the message and the call


def test_searches_that_never_finish_do_not_pile_up(home, monkeypatch):
    monkeypatch.setattr(gh, "MAX_PENDING_SEARCHES", 2)
    log = Log().user("a")
    for i in range(3):
        log.tool(f"ws-{i}", "web_search", {"variant": "WebSearch"})
    for i in range(3):
        log.add("tool_call_update", {"toolCallId": f"ws-{i}", "status": "completed",
                                     "rawOutput": {"action": {"query": f"query-{i}"}}})
    put_compacted(home, log)
    queries = [t["summary"] for t in read(home)[0][-1]["tools"]]
    assert queries == ["", "query-1", "query-2"]          # the oldest one is given up


def test_an_absurd_number_is_junk_not_a_crash(home):
    log = Log().user("a").completed(10 ** 40, 5)
    log.rows[-1]["params"]["_meta"]["agentTimestampMs"] = 10 ** 400
    log.rows[-1]["timestamp"] = 10 ** 400
    put_compacted(home, log)
    row = read(home)[0][-1]
    assert row["ts"] is None and row["pre_tokens"] is None and row["post_tokens"] == 5


def test_an_unvouched_session_is_not_rebuilt(home):
    put_compacted(home, bound=False)
    assert read(home) == ([], gh.FEED_CHAT)


# ------------------------------------------------------------------------------------------
# search and preview use the same source
# ------------------------------------------------------------------------------------------

def test_search_and_preview_read_the_rebuilt_feed(home):
    put_compacted(home)
    hits = gh.search_sessions("second spaces", CWD, grok_home=home)
    assert [h["id"] for h in hits] == [SID]
    doc = next(gh.iter_search_docs(CWD, grok_home=home))
    assert "first task" in doc["text"] and "Done one." in doc["text"]
    assert gh.list_sessions(CWD, grok_home=home)[0]["preview"] == "first task"
