"""A scripted model for the REAL Claude Code CLI that ships with the SDK.

A test that replays recorded messages, or calls our callbacks by hand, checks what we believe the CLI
does. This one checks what it does: the CLI talks to a local endpoint that answers every request with
the next tool call of a script, runs the tools for real and brings its permission questions to the
engine. No subscription, no network, about three seconds per session.

A script belongs to a conversation by its token: the prompt "[[MAIN]] ..." plays scripts["MAIN"],
and a sub-agent started with the prompt "[[SUB]] ..." plays scripts["SUB"].
"""
import json
import os
import re
import subprocess
from pathlib import Path

import claude_agent_sdk
from aiohttp import web

CLI = os.environ.get("CLAUDE_CLI_PATH") or str(Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude")


def available() -> bool:
    return os.access(CLI, os.X_OK)


def plan_file(body: dict) -> str:
    """The plan file the CLI names in its plan-mode instructions."""
    return re.search(r"/[^\s\"\\]+/plans/[\w-]+\.md", json.dumps(body))[0]


class ScriptedModel:
    """scripts: {token: [(tool name, input or callable(request body) -> input), ...]}"""

    def __init__(self, scripts: dict):
        self.scripts = scripts
        self.results: "dict[str, list[tuple[bool, str]]]" = {}    # token -> [(is_error, text)] in order
        self.first_request: "dict[str, str]" = {}                 # token -> the request that opened it
        self._answers = 0

    def outcome(self, token: str) -> "list[tuple[str, bool, str]]":
        """[(tool name, is_error, text)] of every call of this script that was answered."""
        return [(call[0], *res) for call, res in zip(self.scripts[token], self.results.get(token, []))]

    def _next(self, body: dict) -> dict:
        users = [m["content"] for m in body["messages"] if m["role"] == "user"]
        token = None
        for number, content in enumerate(users):        # the last prompt with a token is the turn that runs
            text = content if isinstance(content, str) else json.dumps([b for b in content if b.get("type") == "text"])
            for name in self.scripts:
                if f"[[{name}]]" in text:
                    token, first = name, number
        if token is None or not body.get("tools"):
            return {"type": "text", "text": "ok"}       # a title, a summary: not a turn of ours
        self.first_request.setdefault(token, json.dumps(body))
        results = [b for c in users[first:] if isinstance(c, list) for b in c if b.get("type") == "tool_result"]
        self.results[token] = [
            (bool(b.get("is_error")), b["content"] if isinstance(b.get("content"), str) else json.dumps(b.get("content")))
            for b in results]
        if len(results) >= len(self.scripts[token]):
            return {"type": "text", "text": f"{token} finished"}
        name, tool_input = self.scripts[token][len(results)]
        return {"type": "tool_use", "id": f"toolu_{token}_{len(results)}", "name": name,
                "input": tool_input(body) if callable(tool_input) else tool_input}

    async def _handle(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            body = {}
        if "messages" not in body or request.path.endswith("count_tokens"):
            return web.json_response({"input_tokens": 1})
        block = self._next(body)
        stop = "tool_use" if block["type"] == "tool_use" else "end_turn"
        usage = {"input_tokens": 1, "output_tokens": 1}
        self._answers += 1      # the CLI merges answers that share an id
        message = {"id": f"msg_{self._answers}", "type": "message", "role": "assistant", "model": body.get("model"),
                   "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}
        if not body.get("stream"):
            return web.json_response({**message, "content": [block], "stop_reason": stop})
        if stop == "tool_use":
            opened = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        else:
            opened, delta = {**block, "text": ""}, {"type": "text_delta", "text": block["text"]}
        events = [{"type": "message_start", "message": message},
                  {"type": "content_block_start", "index": 0, "content_block": opened},
                  {"type": "content_block_delta", "index": 0, "delta": delta},
                  {"type": "content_block_stop", "index": 0},
                  {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": usage},
                  {"type": "message_stop"}]
        return web.Response(text="".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events),
                            content_type="text/event-stream")

    async def __aenter__(self) -> "ScriptedModel":
        app = web.Application(client_max_size=64 * 2 ** 20)
        app.router.add_route("*", "/{path:.*}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        self.url = f"http://127.0.0.1:{self._runner.addresses[0][1]}"
        return self

    async def __aexit__(self, *exc) -> None:
        await self._runner.cleanup()


class World:
    """A throw-away home with a made-up login, a git project and a directory outside it."""

    def __init__(self, root: Path, settings: "dict | None" = None):
        self.root, self.home, self.project, self.outside = root, root / "home", root / "project", root / "outside"
        for d in (self.home / ".claude", self.project, self.outside):
            d.mkdir(parents=True)
        (self.home / ".claude" / "settings.json").write_text(json.dumps(settings or {}))
        (self.home / ".claude" / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "made-up", "refreshToken": "made-up", "expiresAt": 4e12, "refreshTokenExpiresAt": 4e12,
            "scopes": ["user:inference"], "subscriptionType": "max"}}))
        # Trusted, as a folder is once its owner has worked in it: the CLI then honours more of what a
        # project says about itself (the rights of a skill in a subfolder, measured).
        (self.home / ".claude.json").write_text(json.dumps({"projects": {str(self.project): {
            "hasTrustDialogAccepted": True, "hasCompletedProjectOnboarding": True}}}))
        (self.project / "notes.txt").write_text("original")

    def commit(self) -> None:
        for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "start"]):
            subprocess.run(["git", *args], cwd=self.project, check=True)

    @property
    def memory(self) -> Path:
        """The CLI's memory directory of this project."""
        return self.home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.project)) / "memory"

    def state(self) -> dict:
        """Everything a turn could have changed: files with their content, branches, the agent's memory."""
        files = {str(p.relative_to(self.root)): p.read_text(errors="replace")
                 for base in (self.project, self.outside, self.memory) if base.exists()
                 for p in sorted(base.rglob("*")) if p.is_file() and ".git" not in p.parts}
        branches = subprocess.run(["git", "branch", "--format=%(refname:short)"], cwd=self.project,
                                  capture_output=True, text=True, check=True).stdout.split()
        return {"files": files, "branches": branches}
