#!/usr/bin/env python3
"""A fake `grok` binary for tests (spec-095 §6.2): speaks the ACP subset the engine uses by
replaying recorded wire fixtures, and misbehaves on request.

`GROK_BIN` points at a tiny wrapper that execs this script, so the engine spawns a REAL
subprocess (real pids, real process groups) with no network and no tokens. The wrapper bakes in the
`FAKE_GROK_*` switches — the engine's hermetic child environment deliberately does not carry them.

Fixture contract (shared with tools/grok_record_fixtures.py): `tests/fixtures/grok/<name>.jsonl`,
one JSON object per line `{"dir": "c2a"|"a2c", "msg": {JSON-RPC}, "t": <float, optional>}`.
  c2a = client -> agent: the fake WAITS for a request/notification with the same `method` (ids and
        params are ignored). A c2a entry without a `method` is a recorded client reply to a server
        request; it is consumed implicitly.
  a2c = agent -> client: replayed in order. Each response `id` is rewritten to the id of the request
        it answers; every `SESSION_<n>` token becomes this process's real session id (the one the
        client resumed, or a fresh one), so the engine's own-session filter sees consistent ids.

Switches (env):
  FAKE_GROK_FIXTURE         fixture name (tests/fixtures/grok/<name>.jsonl) or absolute path
  FAKE_GROK_VERSION         text printed for `--version` (default "grok 1.0.46 (fake) [stable]")
  FAKE_GROK_MODELS          "loggedout" | "empty" | raw text for `models` (default: the 4 real models)
  FAKE_GROK_HANG_ON=<m>     never answer method <m> (a missing login hangs `authenticate` for real)
  FAKE_GROK_EXIT_ON=<m>     exit (stderr text + FAKE_GROK_EXIT_CODE) when method <m> arrives
  FAKE_GROK_GIANT_LINE=<n>  before the prompt response emit ONE line of ~n bytes
  FAKE_GROK_STOP_REASON=<s> override the prompt response's stopReason
  FAKE_GROK_PROMPT_ERROR=<json>  answer session/prompt with this JSON-RPC error object
  FAKE_GROK_IGNORE_CANCEL=1 never act on session/cancel (the engine must killpg)
  FAKE_GROK_IGNORE_CLOSE=1  never answer session/close
  FAKE_GROK_PERMISSION_WAIT seconds to wait for a client reply to a server request (default 3)
  FAKE_GROK_STDERR_FLOOD=<n> write n bytes to stderr at start (proves stderr never blocks)
  FAKE_GROK_STDERR_TEXT     last line written to stderr
  FAKE_GROK_SPAWN_CHILD=1   start a `sleep 300` grandchild in the same process group
  FAKE_GROK_IGNORE_TERM=1   leader and grandchild ignore SIGTERM (only SIGKILL ends them)
  FAKE_GROK_IGNORE_EOF=1    keep running when stdin closes (only a signal ends it)
  FAKE_GROK_PID_FILE        json {"leader": pid, "child": pid|null} written at start
  FAKE_GROK_LITTER=1        leave sandbox-blocked(-dir).<pid> placeholders in $GROK_HOME like the real one
  FAKE_GROK_AUTH_META       json merged into the authenticate result `_meta`
  FAKE_GROK_ENV_DUMP / FAKE_GROK_ARGV_DUMP / FAKE_GROK_CWD_DUMP  where to record what the engine handed us
  FAKE_GROK_LOG             append every received message (jsonl)
  FAKE_GROK_LEAK            a value written to stderr verbatim (the redaction test)
  FAKE_GROK_REALTIME=1      honour the fixture's `t` deltas

Scenario mode (spec-102) - switched on with FAKE_GROK_SCENARIO=1
  No fixture is replayed: the PROMPT TEXT picks what happens, and the fake keeps the session files the
  real CLI keeps (``$GROK_HOME/sessions/<quoted cwd>/<uuid>/``: chat_history.jsonl, updates.jsonl,
  summary.json, signals.json, compaction_checkpoints/), so history survives reloads and later turns.
  Works for any number of turns, each in its own process, like the real `--no-leader` agent. Session
  ids are real UUIDs. In the e2e harness (tests/e2e/grok_support.py) give a project
  ``("synthetic_text", {"SCENARIO": "1"})`` in FIXTURE_BY_PROJECT - the wrapper turns the key into
  FAKE_GROK_SCENARIO.

  prompt                      what the turn does
  (anything else)             answers "Fake Grok answer <turn>.", one model request
  contains ``grok:bigctx``    ... and that request is FAKE_GROK_BIG_TOKENS large
  contains ``grok:autocompact``  a tool call, an automatic compaction (start, pause, completed), the answer
  ``/compact``                a manual compaction: pause, completed (no start event, as the real CLI).
                              Chat history is REWRITTEN. session/cancel during the pause stops it
  ``/compact fail``           pause, auto_compact_failed; nothing changes

  FAKE_GROK_CONTEXT_TOKENS    request size of the first turn (default 120000); each later turn adds
  FAKE_GROK_GROWTH            ... this much (default 1500)
  FAKE_GROK_BIG_TOKENS        see grok:bigctx (default 200000)
  FAKE_GROK_COMPACTED_TOKENS  `tokens_after` of a compaction, and where growth restarts (default 14000)
  FAKE_GROK_COMPACT_PAUSE     seconds a compaction takes, so a UI test can see it run (default 1.5)
  signals.json reports a tenth of the real size on purpose - the real CLI does (M18).
"""
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "grok"
ENV = os.environ


def out(obj):
    sys.stdout.write((obj if isinstance(obj, str) else json.dumps(obj, separators=(",", ":"))) + "\n")
    sys.stdout.flush()


def errw(text):
    sys.stderr.write(text)
    sys.stderr.flush()


def dump(path_env, payload):
    path = ENV.get(path_env)
    if path:
        Path(path).write_text(json.dumps(payload))


def run_subcommand(argv):
    if argv == ["--version"]:
        print(ENV.get("FAKE_GROK_VERSION", "grok 1.0.46 (fake) [stable]"))
        return 0
    if argv == ["models"]:
        mode = ENV.get("FAKE_GROK_MODELS", "")
        if mode == "loggedout":
            print("You are not logged in. Run `grok login`.")
        elif mode == "empty":
            print("You are logged in with grok.com.\n\nDefault model: none\n\nAvailable models:")
        elif mode:
            print(mode)
        else:
            print("You are logged in with grok.com.\n\nDefault model: grok-4.7\n\nAvailable models:\n"
                  "  * grok-4.7 (default)\n  - grok-4.7-build-fast\n  - grok-4.6\n  - grok-4.5")
        return 0
    return 2


class Fake:
    def __init__(self):
        name = ENV.get("FAKE_GROK_FIXTURE", "simple_text")
        path = Path(name) if name.startswith("/") else FIXTURES / (name + ".jsonl")
        self.entries = []
        for line in path.read_text().splitlines():
            if line.strip():
                e = json.loads(line)
                if e.get("dir") in ("c2a", "a2c"):
                    self.entries.append(e)
        self.inbox = queue.Queue()
        self.idmap = {}
        self.sid_map = {}
        self.nonce = uuid.uuid4().hex[:8]
        self.prompt_id = None
        self.log_path = ENV.get("FAKE_GROK_LOG")
        threading.Thread(target=self._read_stdin, daemon=True).start()

    # --- io ---------------------------------------------------------------------------
    def _read_stdin(self):
        for line in sys.stdin:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if self.log_path:
                with open(self.log_path, "a") as fh:
                    fh.write(json.dumps(msg) + "\n")
            self.inbox.put(msg)
        self.inbox.put(None)  # EOF

    def recv(self, timeout=None):
        try:
            return self.inbox.get(timeout=timeout)
        except queue.Empty:
            return "timeout"

    def rewrite(self, raw):
        def sub(m):
            tok = m.group(0)
            return self.sid_map.setdefault(tok, f"fake-{tok.lower()}-{self.nonce}")
        return re.sub(r"SESSION_\d+", sub, raw)

    def emit(self, entry):
        msg = json.loads(self.rewrite(json.dumps(entry["msg"])))
        if "method" not in msg and ("result" in msg or "error" in msg):
            msg["id"] = self.idmap.get(entry["msg"].get("id"), msg.get("id"))
            stop = ENV.get("FAKE_GROK_STOP_REASON")
            if stop and isinstance(msg.get("result"), dict) and "stopReason" in msg["result"]:
                msg["result"]["stopReason"] = stop
            if ENV.get("FAKE_GROK_PROMPT_ERROR") and msg["id"] == self.prompt_id:
                msg = {"jsonrpc": "2.0", "id": msg["id"], "error": json.loads(ENV["FAKE_GROK_PROMPT_ERROR"])}
            meta_over = ENV.get("FAKE_GROK_AUTH_META")
            if meta_over and isinstance(msg.get("result"), dict) and "email" in (msg["result"].get("_meta") or {}):
                msg["result"]["_meta"].update(json.loads(meta_over))
        out(msg)

    # --- generic replies ----------------------------------------------------------------
    def generic(self, msg):
        method, mid = msg.get("method"), msg.get("id")
        if method == "session/cancel":
            return  # a notification nobody scripted: ignore
        if method == "session/set_config_option":
            p = msg.get("params") or {}
            if str(p.get("value", "")).startswith("bad-"):
                out({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Invalid params",
                                                            "data": "unknown model id"}})
            else:
                out({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": [
                    {"id": p.get("configId"), "currentValue": p.get("value")}]}})
        elif method == "session/close":
            if not ENV.get("FAKE_GROK_IGNORE_CLOSE"):
                out({"jsonrpc": "2.0", "id": mid, "result": {"_meta": {"x.ai/closeOutcome": "closed"}}})
        elif mid is not None:
            out({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unsupported {method}"}})

    # --- replay -------------------------------------------------------------------------
    def wait_for_method(self, method):
        """Block until the client sends `method`, answering anything else generically."""
        while True:
            msg = self.recv()
            if msg is None:
                self.eof()  # stdin EOF = graceful shutdown, like the real agent
            if ENV.get("FAKE_GROK_EXIT_ON") and msg.get("method") == ENV["FAKE_GROK_EXIT_ON"]:
                self.die()
            if msg.get("method") == method:
                if method == "session/cancel" and ENV.get("FAKE_GROK_IGNORE_CANCEL"):
                    continue
                return msg
            self.generic(msg)

    def eof(self):
        if ENV.get("FAKE_GROK_IGNORE_EOF"):
            while True:
                time.sleep(3600)
        sys.exit(0)

    def die(self):
        errw(ENV.get("FAKE_GROK_STDERR_TEXT", "fake grok: fatal error") + "\n")
        sys.exit(int(ENV.get("FAKE_GROK_EXIT_CODE", "3")))

    def run(self):
        pos = 0
        n = len(self.entries)
        while pos < n:
            e = self.entries[pos]
            msg = e["msg"]
            if e["dir"] == "a2c":
                if ENV.get("FAKE_GROK_REALTIME") and e.get("t") and pos:
                    prev = self.entries[pos - 1].get("t") or 0
                    time.sleep(max(0.0, min(2.0, e["t"] - prev)))
                if "method" in msg and "id" in msg:  # a server -> client REQUEST (permission)
                    self.emit(e)
                    reply = self.recv(timeout=float(ENV.get("FAKE_GROK_PERMISSION_WAIT", "3")))
                    if isinstance(reply, dict) and reply.get("method") is None:
                        pass  # answered; the recorded client reply entry is skipped below
                    pos += 1
                    continue
                self.emit(e)
                pos += 1
                continue
            # c2a
            if "method" not in msg:
                pos += 1
                continue
            method = msg["method"]
            got = self.wait_for_method(method)
            if "id" in got and "id" in msg:
                self.idmap[msg["id"]] = got["id"]
            if method == "session/prompt":
                self.prompt_id = got.get("id")
                giant = int(ENV.get("FAKE_GROK_GIANT_LINE", "0") or 0)
                if giant:
                    out({"jsonrpc": "2.0", "method": "session/update", "params": {
                        "sessionId": got["params"]["sessionId"], "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "x" * giant}}}})
            if method in ("session/resume", "session/load"):
                self.sid_map["SESSION_1"] = (got.get("params") or {}).get("sessionId") or "fake-resumed"
            if ENV.get("FAKE_GROK_HANG_ON") == method:
                while True:
                    time.sleep(3600)
            pos += 1
        # fixture exhausted: stay alive like the real agent until stdin closes
        while True:
            msg = self.recv()
            if msg is None:
                self.eof()
            self.generic(msg)


class Scenario(Fake):
    """FAKE_GROK_SCENARIO=1 (see the module docstring): the prompt text picks the behaviour."""

    def __init__(self):
        super().__init__()
        self.prelude = {}      # request method -> the recorded result
        methods = {}
        for line in (FIXTURES / "synthetic_text.jsonl").read_text().splitlines():
            entry = json.loads(line)
            msg = entry["msg"]
            if entry["dir"] == "c2a" and "method" in msg:
                methods[msg.get("id")] = msg["method"]
            elif entry["dir"] == "a2c" and "result" in msg and msg.get("id") in methods:
                self.prelude[methods[msg["id"]]] = msg["result"]
        self.sid = ""
        self.dir = None
        self.events = 0        # the real CLI numbers events per process

    # --- session files ----------------------------------------------------------------
    def open_session(self, sid, cwd):
        self.sid = sid
        self.cwd = cwd
        self.dir = Path(ENV["GROK_HOME"]) / "sessions" / urllib.parse.quote(cwd, safe="") / sid
        self.dir.mkdir(parents=True, exist_ok=True)
        state = self.dir / "fake_state.json"
        self.state = json.loads(state.read_text()) if state.exists() else {
            "turns": 0, "prompts": 0, "answers": 0, "compactions": 0, "size": 0,
            "created": datetime.now(timezone.utc).isoformat()}

    def save(self):
        (self.dir / "fake_state.json").write_text(json.dumps(self.state))
        (self.dir / "summary.json").write_text(json.dumps({
            "info": {"id": self.sid, "cwd": self.cwd}, "session_summary": "",
            "created_at": self.state["created"], "updated_at": datetime.now(timezone.utc).isoformat(),
            "current_model_id": "grok-4.7"}))
        (self.dir / "signals.json").write_text(json.dumps({
            "userMessageCount": self.state["prompts"], "assistantMessageCount": self.state["answers"],
            "compactionCount": self.state["compactions"], "contextWindowTokens": 256000,
            "contextTokensUsed": self.state["size"] // 10}))

    def history(self, row, mode="a"):
        with (self.dir / "chat_history.jsonl").open(mode) as fh:
            fh.write(json.dumps(row) + "\n")

    def update(self, kind, body=None, *, meta=None, wire=True, xai=False):
        """One notification: on the wire (unless ``wire=False``) and appended to updates.jsonl."""
        self.events += 1
        now = time.time()
        params = {"sessionId": self.sid, "update": {"sessionUpdate": kind, **(body or {})},
                  "_meta": {"eventId": f"{self.sid}-{self.events}", "agentTimestampMs": int(now * 1000),
                            **(meta or {})}}
        if wire:
            out({"jsonrpc": "2.0", "method": "_x.ai/session_notification" if xai else "session/update",
                 "params": params})
        with (self.dir / "updates.jsonl").open("a") as fh:
            fh.write(json.dumps({"timestamp": int(now), "timestamp_us": int(now * 1e6),
                                 "method": "_x.ai/session/update" if xai else "session/update",
                                 "params": params}, separators=(",", ":")) + "\n")

    # --- turns ------------------------------------------------------------------------
    def pause(self, seconds):
        """Wait like a busy agent. True when the client cancelled meanwhile."""
        end = time.time() + seconds
        while time.time() < end:
            msg = self.recv(timeout=max(0.01, end - time.time()))
            if msg == "timeout":
                break
            if msg is None:
                self.eof()
            if msg.get("method") == "session/cancel":
                if not ENV.get("FAKE_GROK_IGNORE_CANCEL"):
                    return True
                continue
            self.generic(msg)
        return False

    def respond(self, mid, stop="end_turn", meta=None):
        out({"jsonrpc": "2.0", "id": mid, "result": {
            "stopReason": stop, "_meta": {"sessionId": self.sid, "totalTokens": 0, **(meta or {})}}})

    def compact(self, automatic):
        """True = compacted, False = cancelled."""
        before = self.state["size"] or int(ENV.get("FAKE_GROK_CONTEXT_TOKENS", "120000"))
        after = int(ENV.get("FAKE_GROK_COMPACTED_TOKENS", "14000"))
        if automatic:
            self.update("auto_compact_started", {"tokens_used": before, "context_window": 256000,
                                                 "percentage": before * 100 // 256000,
                                                 "reason": "Context window 80% full"}, xai=True)
        if self.pause(float(ENV.get("FAKE_GROK_COMPACT_PAUSE", "1.5"))):
            self.update("auto_compact_cancelled", xai=True)
            return False
        checkpoints = self.dir / "compaction_checkpoints"
        checkpoints.mkdir(exist_ok=True)
        checkpoint = str(uuid.uuid4())
        (checkpoints / f"{checkpoint}.json").write_text(json.dumps({"checkpoint_id": checkpoint}))
        self.state.update(size=after, compactions=self.state["compactions"] + 1)
        self.history({"type": "system", "content": "You are a fake."}, "w")
        self.history({"type": "user", "synthetic_reason": "compaction_meta", "content": [
            {"type": "text", "text": "This session is being continued from a summary."}]})
        done = {"tokens_before": before, "tokens_after": after, "summary_preview": None}
        if automatic:
            done["elapsed_ms"] = int(float(ENV.get("FAKE_GROK_COMPACT_PAUSE", "1.5")) * 1000)
        self.update("compaction_checkpoint", {"checkpoint_id": checkpoint}, wire=False, xai=True)
        self.update("auto_compact_completed", done, xai=True)
        self.save()
        return True

    def request(self, size):
        self.update("response_completed", {"usage": {
            "input_tokens": size - size // 2, "cache_read_input_tokens": size // 2,
            "cache_creation_input_tokens": 0, "output_tokens": 20, "reasoning_tokens": 0}}, xai=True)

    def turn_completed(self, started):
        self.update("turn_completed", {"stop_reason": "end_turn",
                                       "elapsed_ms": int((time.time() - started) * 1000)}, xai=True)

    def prompt(self, mid, text):
        started = time.time()
        words = text.split()
        self.state["turns"] += 1
        if words[:1] == ["/compact"]:
            if words[1:2] == ["fail"]:
                if self.pause(float(ENV.get("FAKE_GROK_COMPACT_PAUSE", "1.5"))):
                    self.update("auto_compact_cancelled", xai=True)
                    self.respond(mid, "cancelled")
                    return
                self.update("auto_compact_failed", {"error": "scripted compaction failure"}, xai=True)
                self.save()
                self.respond(mid)
                return
            if not self.compact(automatic=False):
                self.respond(mid, "cancelled")
                return
            self.update("user_message_chunk", {"content": {"type": "text", "text": text},
                                               "_meta": {"hostTurn": True}}, wire=False)
            self.turn_completed(started)
            self.respond(mid)
            return
        index = self.state["prompts"]
        self.state["prompts"] += 1
        if not (self.dir / "chat_history.jsonl").exists():
            self.history({"type": "system", "content": "You are a fake."})
        self.history({"type": "user", "prompt_index": index, "content": [
            {"type": "text", "text": f"<user_query>\n{text}\n</user_query>"}]})
        self.update("user_message_chunk", {"content": {"type": "text", "text": text},
                                           "_meta": {"modelId": "grok-4.7", "promptIndex": index}}, wire=False)
        if "grok:autocompact" in text:
            call = f"call-{self.state['turns']}"
            stream = {"streamStartMs": int(time.time() * 1000)}
            self.update("tool_call", {"toolCallId": call, "title": "read_file",
                                      "rawInput": {"target_file": "notes.txt"},
                                      "_meta": {"x.ai/tool": {"name": "read_file"}}}, meta=stream)
            self.history({"type": "assistant", "content": "", "tool_calls": [
                {"id": call, "name": "read_file", "arguments": json.dumps({"target_file": "notes.txt"})}]})
            if not self.compact(automatic=True):
                self.respond(mid, "cancelled")
                return
        self.state["answers"] += 1
        answer = f"Fake Grok answer {self.state['turns']}."
        self.update("agent_message_chunk", {"content": {"type": "text", "text": answer}},
                    meta={"streamStartMs": int(time.time() * 1000) + 1})
        self.history({"type": "assistant", "content": answer})
        first = int(ENV.get("FAKE_GROK_CONTEXT_TOKENS", "120000"))
        size = self.state["size"] + int(ENV.get("FAKE_GROK_GROWTH", "1500")) if self.state["size"] else first
        if "grok:bigctx" in text:
            size = int(ENV.get("FAKE_GROK_BIG_TOKENS", "200000"))
        self.state["size"] = size
        self.request(size)
        self.turn_completed(started)
        self.save()
        self.respond(mid, meta={"inputTokens": size, "outputTokens": 20, "usage": {
            "inputTokens": size, "outputTokens": 20, "totalTokens": size + 20,
            "cachedReadTokens": size // 2, "reasoningTokens": 0, "costUsdTicks": 0}})

    def run(self):
        while True:
            msg = self.recv()
            if msg is None:
                self.eof()
            method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
            if ENV.get("FAKE_GROK_EXIT_ON") == method:
                self.die()
            if ENV.get("FAKE_GROK_HANG_ON") == method:
                while True:
                    time.sleep(3600)
            if method in ("initialize", "authenticate"):
                result = json.loads(json.dumps(self.prelude[method]))
                if method == "authenticate" and ENV.get("FAKE_GROK_AUTH_META"):
                    result["_meta"].update(json.loads(ENV["FAKE_GROK_AUTH_META"]))
                out({"jsonrpc": "2.0", "id": mid, "result": result})
            elif method == "session/new":
                self.open_session(str(uuid.uuid4()), params["cwd"])
                self.save()
                out({"jsonrpc": "2.0", "id": mid, "result": {**self.prelude[method], "sessionId": self.sid}})
            elif method == "session/resume":
                self.open_session(params["sessionId"], params["cwd"])
                out({"jsonrpc": "2.0", "id": mid, "result": {"_meta": {"sessionId": self.sid}}})
            elif method == "session/prompt":
                self.prompt(mid, "".join(part.get("text", "") for part in params.get("prompt") or []))
            else:
                self.generic(msg)


def main():
    argv = sys.argv[1:]
    dump("FAKE_GROK_ARGV_DUMP", argv)
    if not (argv[:3] == ["agent", "--no-leader", "stdio"]):
        sys.exit(run_subcommand(argv))
    dump("FAKE_GROK_ENV_DUMP", {k: v for k, v in ENV.items() if not k.startswith("FAKE_")})
    dump("FAKE_GROK_CWD_DUMP", os.getcwd())
    if ENV.get("FAKE_GROK_IGNORE_TERM"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = None
    if ENV.get("FAKE_GROK_SPAWN_CHILD"):
        # same session + process group as us; SIG_IGN is inherited, so IGNORE_TERM covers it too
        child = subprocess.Popen(["sleep", "300"])
    dump("FAKE_GROK_PID_FILE", {"leader": os.getpid(), "child": child.pid if child else None})
    if ENV.get("FAKE_GROK_LITTER") and ENV.get("GROK_HOME"):
        home = Path(ENV["GROK_HOME"])
        d = home / f"sandbox-blocked-dir.{os.getpid()}"
        d.mkdir(exist_ok=True)
        os.chmod(d, 0)
        f = home / f"sandbox-blocked.{os.getpid()}"
        f.write_text("")
        os.chmod(f, 0)
    if ENV.get("FAKE_GROK_LEAK"):
        errw(f"debug: {ENV['FAKE_GROK_LEAK']}\n")
    flood = int(ENV.get("FAKE_GROK_STDERR_FLOOD", "0") or 0)
    if flood:
        def pump():
            chunk = "e" * 65535 + "\n"
            sent = 0
            while sent < flood:
                errw(chunk)
                sent += len(chunk)
            if ENV.get("FAKE_GROK_STDERR_TEXT"):
                errw(ENV["FAKE_GROK_STDERR_TEXT"] + "\n")
        threading.Thread(target=pump, daemon=True).start()
    elif ENV.get("FAKE_GROK_STDERR_TEXT") and not ENV.get("FAKE_GROK_EXIT_ON"):
        errw(ENV["FAKE_GROK_STDERR_TEXT"] + "\n")
    (Scenario() if ENV.get("FAKE_GROK_SCENARIO") else Fake()).run()


if __name__ == "__main__":
    main()
