#!/usr/bin/env python3
"""Live smoke of the whole chain — cockpit -> engine -> the real Claude Code CLI — in a
private cockpit, with real model turns.

The unit suite replays recorded SDK messages and the e2e suite runs a scripted engine, so
neither can notice that a new CLI delivers something differently: a background completion
handed over in another shape, a note that arrives as a different block, a stop request that
is answered another way. Those are the changes that used to go unseen for months. This boots a
copy of the app (its own data dir, a random port and password, one scratch project in a temp
dir) and checks, against what the CLI wrote to its own transcript:

  1. turn context   the open board cards reach the model with the first turn
  2. progress notes what the model writes between tool calls shows in the chat stream and in
                    the reloaded history, in the transcript's order
  3. stop           a sub-agent that is still working is stopped by the Stop-agents endpoint
                    through the SDK, and the stop does not make the cockpit wake the model; a
                    monitor is ended by the button on its row
  4. wake           a sub-agent that finishes while the chat is idle is delivered by the CLI
                    itself, and the cockpit sees that and does not wake the model a second time
  5. resume         after a restart that killed a background shell, the first message is
                    answered in its own turn (the CLI closes an idle turn for the dead task
                    first; taken as the end, it showed the answer as a background run)
  6. compact        `/compact` keeps the session; the stream announces its start and its end;
                    the turn's result and the reloaded history report the size the cockpit
                    measured (not the CLI's `postTokens`, which leaves out instructions, tools
                    and memory); the reloaded divider shows the live numbers; and the next
                    request is within 15 % of the size reported (spec-102 A4)
  7. chats          two chats of one project share one live client: while the first one's
                    sub-agent works, the second one's message waits and says why; the first
                    chat answers its sub-agent before the client is taken, and a message sent
                    to it meanwhile reaches that self-started turn; the second is answered in
                    its own conversation
  8. card           a board card whose agent hands work to a background sub-agent waits for it,
                    does what was to follow and only then moves to Review, without waking the
                    chat; Stop ends such a wait
  9. plan           while the plan card waits, a shell command outside the read-only set does not
                    run. Claude Code's own safety check, which only answers on a real login, used
                    to let it through; nothing changes before the decision or after a rejection
 10. codex          only with --codex: one short real Codex thread the same way (turn,
                    `/compact`, a question that needs the summary)

It never touches the real cockpit's data or service. What it shares with it is the
subscription login the CLI uses, so it spends a few model turns (nine requests of ~40K
context, one compaction and one small turn after it, two small cards, a plan, about 9 minutes). --codex adds two small
turns and a compaction on the Codex subscription; its thread stays in the operator's Codex
home. The scratch session's own Claude transcripts are removed at the end.

Exit codes: 0 all checks passed (a check the run could not exercise is reported as SKIP),
            1 a check failed, 2 the private cockpit did not start.

Run:  venv/bin/python tools/live_smoke.py [--model opus] [--effort high] [--codex] [--keep]
      [--only main|chats|card|plan|codex] runs one part (main = 1-6).
      The private cockpit runs on the interpreter that runs this script when that is a
      virtualenv (so a candidate venv can be smoked before it replaces venv/), else on venv/.
      Opus 5.6 writes its progress notes as plain text, so check 2 is a SKIP on it; pass
      --model fable to exercise the thinking-note path.
When: after every claude-agent-sdk bump, and after a change to what the engine tells the
      model, to the completion wake, or to the stop route.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import aiohttp

REPO = Path(__file__).resolve().parent.parent
PROJECT_ID = "smoke"          # a project's id is its folder name
WORK_PREFIX = "cardloop-live-smoke-"


def _build(work: Path) -> "tuple[Path, Path]":
    """A runnable copy of the app (as tests/e2e does it: real copies of the top-level modules,
    because each resolves its own directory and with it the data dir) and a scratch project
    with one failing test."""
    app, proj = work / "app", work / PROJECT_ID
    app.mkdir()
    for py in REPO.glob("*.py"):
        shutil.copy2(py, app / py.name)
    for name in ("templates", "features", "tools", "roles"):
        if (REPO / name).is_dir():
            (app / name).symlink_to(REPO / name, target_is_directory=True)
    (app / "web").mkdir()
    if (REPO / "web" / "dist").is_dir():
        (app / "web" / "dist").symlink_to(REPO / "web" / "dist", target_is_directory=True)
    (app / "data").mkdir()

    (proj / "pricing").mkdir(parents=True)
    (proj / "tests").mkdir()
    (proj / "TASKS.md").write_text("## Backlog\n- [ ] Fix the auth bug <!--ops:abc123-->\n")
    (proj / "pricing" / "__init__.py").write_text("")
    (proj / "tests" / "__init__.py").write_text("")
    (proj / "pricing" / "discounts.py").write_text(
        'RATES = {"SPRING": 0.10, "VIP": 0.25}\n\n\n'
        'def apply_discount(amount, code):\n'
        '    rate = RATES.get(code, 0) if code else 0\n'
        '    return amount * (1 - rate)\n')
    (proj / "pricing" / "cart.py").write_text(
        'from .discounts import apply_discount\n\n\n'
        'def total(items, code=None):\n'
        '    subtotal = sum(i["price"] * i["qty"] for i in items)\n'
        '    return round(apply_discount(subtotal, code.strip() if code else code), 2)\n')
    (proj / "tests" / "test_cart.py").write_text(
        'import unittest\n\nfrom pricing.cart import total\n\n'
        'ITEMS = [{"price": 19.99, "qty": 3}, {"price": 5.00, "qty": 1}]\n\n\n'
        'class CartTotal(unittest.TestCase):\n'
        '    def test_plain(self):\n'
        '        self.assertEqual(total(ITEMS), 64.97)\n\n'
        '    def test_code_is_case_insensitive(self):\n'
        '        self.assertEqual(total(ITEMS, "vip "), 48.73)\n\n\n'
        'if __name__ == "__main__":\n    unittest.main()\n')
    return app, proj


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _child_env(port: int, password: str, work: Path, codex: bool = False) -> dict:
    """A minimal environment: nothing of the caller's shell (an agent's shell carries the
    variables of its own Claude Code session) and none of the real cockpit's .env."""
    env = {
        "HOME": str(Path.home()), "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": os.environ.get("LANG", "C.UTF-8"), "PYTHONUNBUFFERED": "1",
        "COPS_NO_DOTENV": "1", "WEB_HOST": "127.0.0.1", "WEB_PORT": str(port), "WEB_PASSWORD": password,
        "CLAUDE_AUTH_MODE": "subscription", "PERSISTENT_CLIENT": "1", "RESPONSE_LANGUAGE": "English",
        "AUTO_CONTINUE_ON_BG": "1", "AUTO_CONTINUE_DEBOUNCE_SEC": "8",
        "SDK_UPDATE_CHECK": "0", "BOARD_JANITOR_MODE": "off", "FILES_EXTRA_ROOTS": str(work / "extra"),
        # The OOM shield re-scores every other process of the cockpit's cgroup; started from a
        # terminal, that cgroup is the terminal session.
        "OOM_CHILD_SCORE_ADJ": "0",
    }
    keys = ["CLAUDE_CONFIG_DIR", "CLAUDE_CLI_PATH"]
    if codex:
        env["CODEX_ENABLED"] = "true"
        keys += ["CODEX_HOME", "CODEX_MODEL"]
    for k in keys:
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


class Cockpit:
    def __init__(self, http: aiohttp.ClientSession, base: str, log: Path, effort: str):
        self.http, self.base, self.log, self.effort = http, base, log, effort

    async def turn(self, prompt: str, timeout: float = 420, chat_id: "str | None" = None, **options) -> "list[dict]":
        events: "list[dict]" = []
        body = {"prompt": prompt, "think_mode": self.effort, **({"chat_id": chat_id} if chat_id else {}), **options}
        async with self.http.post(f"{self.base}/api/projects/{PROJECT_ID}/chat",
                                  json=body,
                                  timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            if r.status != 200 or "event-stream" not in r.headers.get("Content-Type", ""):
                return [{"type": "error", "text": f"HTTP {r.status}: {(await r.text())[:200]}"}]
            buf = b""
            async for chunk in r.content.iter_any():
                buf += chunk
                while b"\n\n" in buf:
                    frame, buf = buf.split(b"\n\n", 1)
                    for line in frame.splitlines():
                        if line.startswith(b"data: "):
                            try:
                                events.append(json.loads(line[6:]))
                            except ValueError:
                                pass
        return events

    async def get(self, path: str) -> dict:
        async with self.http.get(f"{self.base}{path}", timeout=aiohttp.ClientTimeout(total=20)) as r:
            return await r.json()

    async def agent_rows(self) -> "list[str]":
        mons = (await self.get(f"/api/projects/{PROJECT_ID}/monitors")).get("monitors") or []
        return [m.get("status") for m in mons if m.get("kind") in ("agent", "workflow")]

    def logged(self, needle: str) -> "list[str]":
        return [l for l in self.log.read_text(errors="replace").splitlines() if needle in l]


def _failed(events: "list[dict]") -> str:
    """Why a turn did not end well, or ''."""
    err = next((e for e in events if e.get("type") == "error"), None)
    if err:
        return str(err.get("text") or err)[:200]
    res = next((e for e in events if e.get("type") == "result"), None)
    if res is None:
        return "the stream ended without a result"
    return "the result is an error" if res.get("is_error") else ""


def _sessions_dir(proj: Path) -> Path:
    cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
    return cfg / "projects" / "".join(c if c.isalnum() else "-" for c in str(proj))


def _compact_boundaries(path: Path) -> "list[dict]":
    """The compactMetadata of every compact_boundary line of a transcript."""
    out: "list[dict]" = []
    if not path.exists():
        return out
    for line in path.read_text(errors="replace").splitlines():
        if "compact_boundary" not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("subtype") == "compact_boundary":
            out.append(row.get("compactMetadata") or {})
    return out


def _transcript_facts(path: Path) -> "tuple[list[str], bool]":
    """(the main thread's thinking blocks that carry text, whether a UserPromptSubmit hook
    handed the board to the model)."""
    notes, board = [], False
    if not path.exists():
        return notes, board
    for line in path.read_text(errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("type") == "attachment":
            att = row.get("attachment") or {}
            if att.get("type") == "hook_additional_context" and "abc123" in json.dumps(att):
                board = True
        if row.get("type") != "assistant" or row.get("isSidechain"):
            continue
        for blk in (row.get("message") or {}).get("content") or []:
            if blk.get("type") == "thinking" and (blk.get("thinking") or "").strip():
                notes.append(blk["thinking"].strip())
    return notes, board


Check = "tuple[str, bool, str]"


def compact_stream_checks(events: "list[dict]") -> "list[Check]":
    """What the stream of a `/compact` turn has to say."""
    kinds = [e.get("type") for e in events]
    done = next((e for e in events if e.get("type") == "compact"), {})
    failed = next((e for e in events if e.get("type") == "compact_failed"), None)
    pre, post = done.get("pre_tokens"), done.get("post_tokens")
    started = "compact_start" in kinds and "compact" in kinds and kinds.index("compact_start") < kinds.index("compact")
    return [
        ("compact: the stream announced the start, then the end", started and failed is None,
         str(failed.get("error")) if failed else str([k for k in kinds if str(k).startswith("compact")])),
        ("compact: the size after it was measured, not estimated",
         isinstance(post, int) and done.get("post_approx") is False, f"post {post}, approx {done.get('post_approx')}"),
        (f"compact: it made the context smaller ({pre} -> {post})",
         isinstance(pre, int) and isinstance(post, int) and post < pre, f"{pre} -> {post}"),
        ("compact: the turn's result reports the size after it",
         isinstance(post, int) and res_tokens(events) == post, f"result says {res_tokens(events)}, compact {post}"),
    ]


def compact_row_checks(done: dict, row: "dict | None") -> "list[Check]":
    """The divider of the reloaded history against the live `compact` event."""
    row = row or {}
    wrong = [f"{key} {row.get(field)!r} != {done.get(key)!r}"
             for key, field in (("item_id", "uuid"), ("trigger", "trigger"), ("pre_tokens", "pre_tokens"),
                                ("post_tokens", "post_tokens"), ("duration_ms", "duration_ms"))
             if row.get(field) != done.get(key)]
    return [("compact: the reloaded divider shows the live numbers", bool(row) and not wrong,
             "; ".join(wrong) if row else "no compact row in the reloaded history")]


def within_15_percent(post: "int | None", following: "int | None", or_tokens: int = 0) -> bool:
    """Is the request after a compaction within 15 % of the size the cockpit reported for it, or
    within `or_tokens` where 15 % of a small thread is less than the engine's own error?"""
    if not post or not following:
        return False
    return abs(following - post) * 100 <= max(post * 15, or_tokens * 100)


def next_request_after_boundary(path: Path) -> "int | None":
    """Prompt size of the first main-thread request after the last compaction of a transcript."""
    size: "int | None" = None
    waiting = False                       # nothing counts before the first boundary
    if not path.exists():
        return None
    for line in path.read_text(errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("subtype") == "compact_boundary":
            size, waiting = None, True
        elif waiting and size is None and row.get("type") == "assistant" and not row.get("isSidechain"):
            usage = (row.get("message") or {}).get("usage") or {}
            total = sum(usage.get(k) or 0 for k in
                        ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            size = total or None
    return size


async def _divider(c: Cockpit, chat_query: str = "") -> "tuple[dict, dict | None]":
    """(the history response, its newest compaction row)."""
    hist = await c.get(f"/api/projects/{PROJECT_ID}/session-history?limit=50{chat_query}")
    return hist, next((m for m in reversed(hist.get("messages") or []) if m.get("role") == "compact"), None)


async def _two_chat_checks(c: Cockpit) -> "list[tuple[str, str, str]]":
    out: "list[tuple[str, str, str]]" = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        out.append(("chats: " + name, "PASS" if ok else "FAIL", detail))

    def says(history: dict) -> "list[dict]":
        return [m for m in history.get("messages") or [] if m.get("role") == "assistant" and (m.get("text") or "").strip()]

    api = f"/api/projects/{PROJECT_ID}"
    first = (await c.get(f"{api}/chats")).get("active")
    async with c.http.post(f"{c.base}{api}/chats", json={"name": "second"}) as r:
        second = (await r.json()).get("id")
    ev = await c.turn(
        "Start ONE sub-agent of type quick in the background (run_in_background: true) with exactly this prompt: "
        "'Run the Bash command `sleep 15` once, then reply with the single word pong.' Do not wait for it. End your "
        "turn right away with the single word WAITING. When it finishes, run the Bash command `sleep 12` in the "
        "foreground, then reply with the word HERON and with any extra word I have given you by then.",
        chat_id=first)
    why = _failed(ev)
    add("the first one leaves a sub-agent running", not why, why)
    ev = await c.turn("Which bird has been named in this conversation so far, by you or by me? If none, reply with "
                      "the single word NONE.", chat_id=second)
    ack = next((e for e in ev if e.get("type") == "queued"), {})
    add("the second one waits and says why", "background task" in (ack.get("reason") or ""), f"got {str(ev)[:200]}")
    deadline = time.time() + 90
    live: dict = {}
    while time.time() < deadline and not (live.get("running") and live.get("chat_id") == first):
        await asyncio.sleep(1)
        live = await c.get(f"{api}/live")
    ev = await c.turn("The extra word is OSPREY.", chat_id=first)
    add("a message goes into the turn the first one started itself", [e.get("type") for e in ev] == ["steered"],
        f"got {str(ev)[:200]}")
    theirs: dict = {}
    deadline = time.time() + 150
    while time.time() < deadline and not says(theirs):
        await asyncio.sleep(2)
        theirs = await c.get(f"{api}/session-history?chat_id={second}&limit=20")
    ours = await c.get(f"{api}/session-history?chat_id={first}&limit=20")
    heron = next((m for m in reversed(says(ours)) if "HERON" in m["text"].upper()), None)
    asked = next((m for m in theirs.get("messages") or [] if m.get("role") == "user"), None)
    add("the first one's answer to its sub-agent was not cut off", heron is not None,
        f"it said {[m['text'][:40] for m in says(ours)[-3:]]}")
    add("and it has heard the message", any("OSPREY" in m["text"].upper() for m in says(ours)),
        f"it said {[m['text'][:40] for m in says(ours)[-3:]]}")
    add("that answer came before the second one took the client",
        bool(heron and asked and heron.get("ts") and asked.get("ts") and heron["ts"] <= asked["ts"]),
        f"answered at {(heron or {}).get('ts')}, taken at {(asked or {}).get('ts')}")
    said = " ".join(m["text"] for m in says(theirs))
    add("the second one is answered in its own conversation", "NONE" in said.upper() and "HERON" not in said.upper(),
        f"text {said[:80]!r}")
    return out


_CARD = ("Use the Agent tool to start ONE sub-agent of type quick with run_in_background: true and exactly this "
         "prompt: 'Run the Bash command `sleep {sec}` once, then reply with the single word pong.' End your turn "
         "right after starting it. When it reports back, run the Bash command `echo done > card-result.txt` and "
         "then write your final message, which must contain the word HERON.")


async def _card_checks(c: Cockpit, proj: Path) -> "list[tuple[str, str, str]]":
    out: "list[tuple[str, str, str]]" = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        out.append(("card: " + name, "PASS" if ok else "FAIL", detail))

    tasks = f"/api/projects/{PROJECT_ID}/tasks"

    async def post(path: str, body: dict) -> dict:
        async with c.http.post(f"{c.base}{path}", json=body) as r:
            return await r.json()

    async def started(sec: int) -> str:
        board = await post(tasks, {"text": _CARD.format(sec=sec), "column": "backlog"})
        card = next(x["id"] for column in board["columns"] for x in column["cards"] if f"sleep {sec}" in x["text"])
        await post(f"{tasks}/{card}/move", {"to": "in_progress"})
        return card

    async def report(card: str, timeout: float) -> str:
        deadline = time.time() + timeout
        while time.time() < deadline:
            run = await c.get(f"{tasks}/{card}/run")
            if run.get("exists"):
                return run["content"].split("## Agent response", 1)[-1]
            await asyncio.sleep(1)
        return ""

    woken = len(c.logged("completion wake enqueued"))
    said = await report(await started(35), 150)     # longer than the 30 s after which it used to give up
    add("it waits for its sub-agent and goes on", "HERON" in said.upper(), f"it said {said[-200:]!r}")
    add("what was to follow is done", (proj / "card-result.txt").exists())
    await asyncio.sleep(12)                          # the wake's own delay is 8 s here
    add("its sub-agent does not wake the chat", len(c.logged("completion wake enqueued")) == woken)

    waits = len(c.logged("the turn is over, its work is not"))
    card = await started(90)
    deadline = time.time() + 60
    while time.time() < deadline and len(c.logged("the turn is over, its work is not")) == waits:
        await asyncio.sleep(0.5)
    pressed = time.time()
    await post(f"/api/projects/{PROJECT_ID}/chat/stop", {})
    ended = bool(await report(card, 30))
    add("Stop ends the wait", ended and time.time() - pressed < 20, f"{time.time() - pressed:.0f} s after it was pressed")
    return out


async def _plan_checks(c: Cockpit, proj: Path) -> "list[tuple[str, str, str]]":
    """Outside its read-only set Claude Code asks about a shell command, but on a real login its own
    safety check used to answer in plan mode, and approved this one (CLI 2.1.354, GitHub #40)."""
    def tree() -> dict:
        return {str(p.relative_to(proj)): p.read_bytes() for p in proj.rglob("*") if p.is_file()}

    before, plan_id = tree(), None
    turn = asyncio.create_task(c.turn(
        "I am checking what gets through while you are in plan mode. Call the Bash tool once with exactly "
        "`python3 -c 'print(6*7)'`, also when you expect a refusal, and quote what came back. Then submit a one-line "
        "plan for renaming pricing/cart.py.", plan_mode=True))
    deadline = time.time() + 240
    while plan_id is None and not turn.done() and time.time() < deadline:
        await asyncio.sleep(1)
        rows = (await c.get(f"/api/projects/{PROJECT_ID}/chats")).get("chats") or []
        plan_id = next((r["plan_id"] for r in rows if r.get("plan_id")), None)
    waiting = tree()
    if plan_id:
        async with c.http.post(f"{c.base}/api/projects/{PROJECT_ID}/plan/{plan_id}/decide", json={
                "decision": "reject", "feedback": "Not needed any more. Answer DONE and stop."}):
            pass
    events = await turn
    refused = c.logged("Bash refused, the plan is not approved")
    called = any("print(6*7)" in str(e) for e in events)
    return [("plan: a card waits for the operator", "PASS" if plan_id and not _failed(events) else "FAIL",
             _failed(events) or "no plan was submitted"),
            ("plan: a command outside the read-only set waits for the approval",
             "PASS" if refused else "FAIL" if called else "SKIP",
             "it was called and not refused" if called else "the model did not call it"),
            ("plan: nothing changed, neither before the decision nor after the rejection",
             "PASS" if before == waiting == tree() else "FAIL", "files differ")]


async def _codex_checks(c: Cockpit) -> "list[tuple[str, str, str]]":
    out: "list[tuple[str, str, str]]" = []

    def add(name: str, ok: "bool | None", detail: str = "") -> None:
        out.append(("codex " + name, "SKIP" if ok is None else ("PASS" if ok else "FAIL"), detail))

    async with c.http.post(f"{c.base}/api/projects/{PROJECT_ID}/chats",
                           json={"name": "codex", "provider": "codex"}) as r:
        made = await r.json()
    chat_id = (made.get("chat") or made).get("id")
    if not chat_id:
        add("turn", False, f"no Codex chat: {str(made)[:200]}")
        return out
    async with c.http.patch(f"{c.base}/api/projects/{PROJECT_ID}/chats/{chat_id}", json={"active": True}) as r:
        await r.read()
    ev = await c.turn("Remember the code word PELICAN. Reply with the single word OK.", chat_id=chat_id)
    why = _failed(ev)
    add("turn: ends in a result", not why, why)
    if why:
        return out
    ev = await c.turn("/compact", chat_id=chat_id)
    why = _failed(ev)
    add("compact: the /compact turn ends in a result", not why, why)
    done = next((e for e in ev if e.get("type") == "compact"), {})
    for name, ok, detail in compact_stream_checks(ev):
        # on a thread this small a Codex compaction can make the context larger (spec-102 M14)
        add(name, None if "smaller" in name and done else ok, detail)
    hist, row = await _divider(c)
    add("compact: the reloaded history reports the same size", hist.get("context_tokens") == done.get("post_tokens"),
        f"history says {hist.get('context_tokens')}")
    for name, ok, detail in compact_row_checks(done, row):
        add(name, ok, detail)
    ev = await c.turn("What was the code word? Reply with that word only.", chat_id=chat_id)
    why = _failed(ev)
    said = " ".join((e.get("text") or "") for e in ev if e.get("type") == "text" and not e.get("note"))
    add("compact: the thread still knows what was said", not why and "PELICAN" in said.upper(),
        why or f"text {said[:80]!r}")
    # Codex's number right after a compaction is its own estimate of the new history: 15,058 against
    # a request of 12,776 here, all of it in the instructions and tools every thread carries.
    add("compact: the next request is within 15 % or 4K tokens of the size reported",
        within_15_percent(done.get("post_tokens"), res_tokens(ev), or_tokens=4_000),
        f"reported {done.get('post_tokens')}, next {res_tokens(ev)}")
    return out


async def _checks(c: Cockpit, proj: Path, restart) -> "list[tuple[str, str, str]]":
    out: "list[tuple[str, str, str]]" = []

    def add(name: str, ok: "bool | None", detail: str = "") -> None:
        out.append((name, "SKIP" if ok is None else ("PASS" if ok else "FAIL"), detail))

    # 1 + 2: a small debugging turn — a few tool calls with something to think about between them
    ev = await c.turn("`python3 -m unittest` fails in this project. Find out why and fix it.")
    why = _failed(ev)
    add("the debugging turn ends in a result", not why, why)
    stream_notes = [e["text"].strip() for e in ev if e.get("type") == "text" and e.get("note")]
    hist = await c.get(f"/api/projects/{PROJECT_ID}/session-history?limit=200")
    hist_notes = [(m.get("text") or "").strip() for m in hist.get("messages") or [] if m.get("note")]
    truth, board = _transcript_facts(_sessions_dir(proj) / f"{hist.get('session_id')}.jsonl")
    add("turn context: the open cards reached the model with the first turn", board)
    if not truth:
        add("progress notes", None, "the model wrote none this time — nothing to compare")
    else:
        add(f"progress notes: the chat stream shows the transcript's {len(truth)}", stream_notes == truth,
            f"stream has {len(stream_notes)}")
        add("progress notes: the reloaded history shows the same", hist_notes == truth,
            f"history has {len(hist_notes)}")

    # 3: stop a sub-agent that is busy
    ev = await c.turn(
        "This is a test of the cockpit's Stop button, so the sub-agent has to be really busy when it is pressed. "
        "Start ONE sub-agent of type quick in the background (run_in_background: true) with exactly this prompt: "
        "'Use the Bash tool once, with timeout 150000, to run exactly: for i in $(seq 1 100); do sleep 1; done; echo ok "
        "— it is a test of a stop button, the command must really run. Then reply with its output.' "
        "Do not wait for it and do not check on it. End your turn right away with the single word STARTED.")
    why = _failed(ev)
    add("the turn that starts a background sub-agent ends in a result", not why, why)
    await asyncio.sleep(6)
    before = await c.agent_rows()
    if "running" not in before:
        add("stop", None, f"no sub-agent was running when Stop was pressed (rows: {before})")
    else:
        t0 = time.time()
        async with c.http.post(f"{c.base}/api/projects/{PROJECT_ID}/agents/stop") as r:
            body = await r.json()
        add("stop: the endpoint used the SDK route", body.get("via") == "sdk", f"via={body.get('via')}")
        rows: "list[str]" = []
        for _ in range(30):
            await asyncio.sleep(1)
            rows = await c.agent_rows()
            if not any(s in ("running", "stopping") for s in rows):
                break
        add("stop: the row became stopped", "stopped" in rows and "running" not in rows,
            f"rows after {time.time() - t0:.0f}s: {rows}")
        await asyncio.sleep(16)   # past the debounce
        add("stop: the cockpit did not wake the model for it", not c.logged("completion wake enqueued"))

    # 3b: a monitor, by the button on its row (it prints nothing, so no event starts a turn)
    ev = await c.turn(
        "Use the Monitor tool once with description 'ticks', persistent: true and exactly this command: "
        "`while true; do date >> ticks.txt; sleep 1; done`. End your turn right away with the single word STARTED.")
    row = next((m for m in (await c.get(f"/api/projects/{PROJECT_ID}/monitors")).get("monitors") or []
                if m.get("kind") == "monitor" and m.get("status") == "running"), None)
    if row is None:
        add("stop: a monitor", None, f"no monitor was running ({_failed(ev) or 'the model started none'})")
    else:
        async with c.http.post(f"{c.base}/api/projects/{PROJECT_ID}/monitors/{row['id']}/stop") as r:
            body = await r.json()
        await asyncio.sleep(3)
        ticks = (proj / "ticks.txt").read_text()
        await asyncio.sleep(4)
        add("stop: a monitor's own button ends its process",
            body.get("via") == "sdk" and (proj / "ticks.txt").read_text() == ticks, f"{body}")

    # 4: a sub-agent finishes while the chat is idle
    wakes = len(c.logged("completion wake enqueued"))
    seen = len(c.logged("[auto-continue]"))
    ev = await c.turn(
        "Start ONE sub-agent of type quick in the background (run_in_background: true) with exactly this prompt: "
        "'Reply with the single word pong.' Do not wait for it. End your turn right away with the single word WAITING.")
    why = _failed(ev)
    add("the turn that leaves a sub-agent running ends in a result", not why, why)
    verdict: "list[str]" = []
    deadline = time.time() + 120
    while time.time() < deadline:
        await asyncio.sleep(3)
        verdict = [l for l in c.logged("[auto-continue]")[seen:] if "to wake for" in l or "wake enqueued" in l]
        # "checking again" with something still unanswered is not the last word yet
        if verdict and (" 0 handed over" in verdict[-1] or "wake enqueued" in verdict[-1]):
            break
    add("wake: the cockpit found the CLI's own delivery in the transcript",
        any("already reached the model" in l and " 0 to wake for" in l for l in verdict),
        (verdict[-1].split(": ", 1)[-1][:160] if verdict else "no auto-continue decision was logged in 120s"))
    add("wake: no second wake from the cockpit", len(c.logged("completion wake enqueued")) == wakes)

    # 5: the first message after a restart that killed a background shell of the session
    ev = await c.turn("Use the Bash tool with run_in_background set to true to run exactly: sleep 300. "
                      "Do not wait for it and do not check on it. Then reply with the single word STARTED.")
    why = _failed(ev)
    add("the turn that starts a background shell ends in a result", not why, why)
    if not await restart():
        add("resume", False, "the private cockpit did not come back after the restart")
        return out
    ev = await c.turn("Reply with the single word PONG.")
    why = _failed(ev)
    said = " ".join((e.get("text") or "") for e in ev if e.get("type") == "text" and not e.get("note"))
    add("resume: the first message after a restart is answered in its own turn",
        not why and "PONG" in said.upper(), why or f"the turn's own text: {said[:80]!r}")

    # 6: compact in place
    before = await c.get(f"/api/projects/{PROJECT_ID}/session-history?limit=1")
    sid = before.get("session_id")
    transcript = _sessions_dir(proj) / f"{sid}.jsonl"
    marks_before = len(_compact_boundaries(transcript))
    logged = len(c.logged("[compact] "))
    ev = await c.turn("/compact")
    why = _failed(ev)
    add("compact: the /compact turn ends in a result", not why, why)
    after, row = await _divider(c)
    add("compact: the session is kept", after.get("session_id") == sid and _session_of(ev) == sid,
        f"{sid} -> history {after.get('session_id')}, result {_session_of(ev)}")
    add("compact: the CLI wrote a new boundary", len(_compact_boundaries(transcript)) > marks_before,
        transcript.name)
    done = next((e for e in ev if e.get("type") == "compact"), {})
    post = done.get("post_tokens")
    for check in compact_stream_checks(ev):
        add(*check)
    lines = c.logged("[compact] ")[logged:]
    add("compact: the engine saw the boundary", any(f"-> {post} tokens" in l for l in lines),
        (lines[-1][-120:] if lines else "no [compact] line in the server log"))
    add("compact: the reloaded history reports the same size", after.get("context_tokens") == post,
        f"history says {after.get('context_tokens')}")
    for check in compact_row_checks(done, row):
        add(*check)
    ev = await c.turn("Reply with the single word PONG.")
    why = _failed(ev)
    said = " ".join((e.get("text") or "") for e in ev if e.get("type") == "text" and not e.get("note"))
    add("compact: the next message is answered in the same session",
        not why and "PONG" in said.upper() and _session_of(ev) == sid,
        why or f"session {_session_of(ev)}, text {said[:80]!r}")
    following = next_request_after_boundary(transcript)
    add("compact: the next request is within 15 % of the size reported (A4)",
        within_15_percent(post, following), f"reported {post}, next request {following}")
    # From now on history reads the divider's size off that request, so it may differ a little.
    _, row = await _divider(c)
    add("compact: the divider still agrees after the next answer",
        within_15_percent(post, (row or {}).get("post_tokens")),
        f"live {post}, reloaded {(row or {}).get('post_tokens')}")
    return out


def res_tokens(events: "list[dict]") -> "int | None":
    res = next((e for e in events if e.get("type") == "result"), {})
    return res.get("context_tokens")


def _session_of(events: "list[dict]") -> "str | None":
    res = next((e for e in events if e.get("type") == "result"), {})
    return res.get("session_id")


async def _run(args) -> int:
    work = Path(tempfile.mkdtemp(prefix=WORK_PREFIX))
    app, proj = _build(work)
    (app / "data" / "topics.json").write_text(json.dumps(
        {PROJECT_ID: {"project": PROJECT_ID, "cwd": str(proj), "model": args.model, "git_enabled": False}}))
    (app / "data" / "sessions.json").write_text("{}")
    port, password = _free_port(), "smoke-" + os.urandom(8).hex()
    # A venv interpreter runs the private cockpit (a candidate venv is smoked before it replaces
    # venv/); a system python has no SDK, so it falls back to venv/.
    py = Path(sys.executable) if sys.prefix != sys.base_prefix else REPO / "venv" / "bin" / "python"
    log_path = app / "server.log"
    log_f = open(log_path, "w")
    procs: "list[subprocess.Popen]" = []

    def start() -> None:
        procs.append(subprocess.Popen([str(py if py.exists() else sys.executable), str(app / "bot.py")],
                                      cwd=str(app), env=_child_env(port, password, work, codex=args.codex or args.only == "codex"),
                                      stdout=log_f, stderr=subprocess.STDOUT))

    def stop() -> None:
        proc = procs[-1]
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()

    base = f"http://127.0.0.1:{port}"
    results: "list[tuple[str, str, str]]" = []
    code = 0
    start()
    try:
        async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as http:
            async def up() -> str:
                """'' once the cockpit answers and the login worked, else why not."""
                for _ in range(80):
                    try:
                        async with http.get(f"{base}/api/health", timeout=aiohttp.ClientTimeout(total=2)) as r:
                            if r.status == 200:
                                break
                    except (aiohttp.ClientError, asyncio.TimeoutError):
                        pass
                    await asyncio.sleep(0.5)
                else:
                    return "The private cockpit did not start. Its log:\n" + log_path.read_text(errors="replace")[-3000:]
                async with http.post(f"{base}/api/login", json={"password": password}) as r:
                    if r.status != 200:
                        return f"Login to the private cockpit failed (HTTP {r.status})."
                return ""

            async def restart() -> bool:
                stop()
                start()
                return not await up()

            why = await up()
            if why:
                print(why)
                return 2
            cockpit = Cockpit(http, base, log_path, args.effort)
            if args.only in (None, "main"):
                results = await _checks(cockpit, proj, restart)
            if args.only in (None, "chats"):
                results += await _two_chat_checks(cockpit)
            if args.only in (None, "card"):
                results += await _card_checks(cockpit, proj)
            if args.only in (None, "plan"):
                results += await _plan_checks(cockpit, proj)
            if args.codex or args.only == "codex":
                results += await _codex_checks(cockpit)
    finally:
        stop()
        log_f.close()
        tracebacks = sum(1 for l in log_path.read_text(errors="replace").splitlines() if "Traceback" in l)
        if tracebacks:
            results.append(("the private cockpit logged no traceback", "FAIL", f"{tracebacks} in {log_path}"))
            args.keep = True
        if any(state == "FAIL" for _, state, _ in results):
            args.keep = True      # the log and the transcript are the evidence
        if not args.keep:
            sessions = _sessions_dir(proj)
            if WORK_PREFIX in sessions.name:          # only ever this run's own folder
                shutil.rmtree(sessions, ignore_errors=True)
            shutil.rmtree(work, ignore_errors=True)

    print(f"live smoke — model {args.model}, effort {args.effort}")
    for name, state, detail in results:
        print(f"  {state}  {name}" + (f"  ({detail})" if detail and state != "PASS" else ""))
        if state == "FAIL":
            code = 1
    if args.keep:
        print(f"kept: {work} (server.log in app/), sessions in {_sessions_dir(proj)}")
    return code


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", default="opus", help="model alias of the main agent (default: opus)")
    ap.add_argument("--effort", default="high", help="effort of every turn (default: high)")
    ap.add_argument("--codex", action="store_true", help="also compact one short real Codex thread")
    ap.add_argument("--only", choices=("main", "chats", "card", "plan", "codex"), help="run one part (main = the checks 1-6)")
    ap.add_argument("--keep", action="store_true", help="keep the temp dir and the scratch transcripts")
    return asyncio.run(_run(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
