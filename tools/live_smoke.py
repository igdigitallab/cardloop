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
                    through the SDK, and the stop does not make the cockpit wake the model
  4. wake           a sub-agent that finishes while the chat is idle is delivered by the CLI
                    itself, and the cockpit sees that and does not wake the model a second time
  5. resume         after a restart that killed a background shell, the first message is
                    answered in its own turn (the CLI closes an idle turn for the dead task
                    first; taken as the end, it showed the answer as a background run)

It never touches the real cockpit's data or service. What it shares with it is the
subscription login the CLI uses, so it spends a few model turns (six requests of ~40K
context, about 5 minutes). The scratch session's own transcripts are removed at the end.

Exit codes: 0 all checks passed (a check the run could not exercise is reported as SKIP),
            1 a check failed, 2 the private cockpit did not start.

Run:  venv/bin/python tools/live_smoke.py [--model opus] [--effort high] [--keep]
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


def _child_env(port: int, password: str, work: Path) -> dict:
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
    for k in ("CLAUDE_CONFIG_DIR", "CLAUDE_CLI_PATH"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


class Cockpit:
    def __init__(self, http: aiohttp.ClientSession, base: str, log: Path, effort: str):
        self.http, self.base, self.log, self.effort = http, base, log, effort

    async def turn(self, prompt: str, timeout: float = 420) -> "list[dict]":
        events: "list[dict]" = []
        async with self.http.post(f"{self.base}/api/projects/{PROJECT_ID}/chat",
                                  json={"prompt": prompt, "think_mode": self.effort},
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
    return out


async def _run(args) -> int:
    work = Path(tempfile.mkdtemp(prefix=WORK_PREFIX))
    app, proj = _build(work)
    (app / "data" / "topics.json").write_text(json.dumps(
        {PROJECT_ID: {"project": PROJECT_ID, "cwd": str(proj), "model": args.model, "git_enabled": False}}))
    (app / "data" / "sessions.json").write_text("{}")
    port, password = _free_port(), "smoke-" + os.urandom(8).hex()
    py = REPO / "venv" / "bin" / "python"
    log_path = app / "server.log"
    log_f = open(log_path, "w")
    procs: "list[subprocess.Popen]" = []

    def start() -> None:
        procs.append(subprocess.Popen([str(py if py.exists() else sys.executable), str(app / "bot.py")],
                                      cwd=str(app), env=_child_env(port, password, work),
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
            results = await _checks(Cockpit(http, base, log_path, args.effort), proj, restart)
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
    ap.add_argument("--keep", action="store_true", help="keep the temp dir and the scratch transcripts")
    return asyncio.run(_run(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
