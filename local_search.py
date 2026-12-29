"""local_search.py — web search for a run on the local inference backend.

The CLI's built-in WebSearch is not a client-side tool: it asks the API to run the search, and
only Anthropic's servers do. Ollama answers the same request through ollama.com, so on a local
endpoint every search ends in "Web search error: unavailable" (measured, ollama 0.40.26) and an
agent that can fetch a page still has no way to find one.

This module gives a local run one in-process MCP tool, `mcp__websearch__web_search`, backed by a
SearXNG instance the operator runs (LOCAL_SEARCH_URL, JSON format enabled). engine.py wires it in
only when the run's backend is local AND the URL is set, and denies the built-in WebSearch for
that run, so the model is never offered a tool that cannot work. A cloud run is untouched.
"""
from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.parse
import urllib.request

SERVER = "websearch"
TOOL = "web_search"
TOOL_ID = f"mcp__{SERVER}__{TOOL}"

_TIMEOUT_SEC = 20.0
_DEFAULT_RESULTS = 8
_MAX_RESULTS = 20
_SNIPPET_CHARS = 400

PROMPT = (
    "# Web search on this backend\n"
    f"The built-in WebSearch does not exist here. To search the web call `{TOOL_ID}` (if its "
    f"schema is not loaded yet: ToolSearch with `select:{TOOL_ID}`), then read the pages that "
    "matter with WebFetch. Wherever a skill or a document says WebSearch, use this tool. Name "
    "the URLs you relied on in the answer."
)

# A sub-agent gets one contract whatever its role, and a role may have no search tool at all.
SUBAGENT_PROMPT = (
    f"If `{TOOL_ID}` is among your tools, it is how you search the web here: the built-in "
    "WebSearch does not exist on this backend. If it is not, you have no web search — say so "
    "instead of trying."
)


def search_url() -> str:
    return (os.environ.get("LOCAL_SEARCH_URL", "") or "").strip().rstrip("/")


def enabled() -> bool:
    return bool(search_url())


def _query(base: str, query: str, language: str) -> dict:
    params = {"q": query, "format": "json"}
    if language:
        params["language"] = language
    req = urllib.request.Request(f"{base}/search?{urllib.parse.urlencode(params)}",
                                 headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT_SEC) as resp:  # noqa: S310 — operator-configured host
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def format_results(query: str, payload: dict, limit: int) -> str:
    """The text the model reads. An empty page names the engines that failed: "nothing found"
    and "every engine refused us" call for different next steps."""
    rows, seen = [], set()
    for r in payload.get("results") or []:
        url = str(r.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        date = str(r.get("publishedDate") or "")[:10]
        snippet = " ".join(str(r.get("content") or "").split())[:_SNIPPET_CHARS]
        rows.append(f"{len(rows) + 1}. {' '.join(str(r.get('title') or url).split())}"
                    f"{f' ({date})' if date else ''}\n   {url}{f'{chr(10)}   {snippet}' if snippet else ''}")
        if len(rows) >= limit:
            break
    if rows:
        return f"Web search results for: {query}\n\n" + "\n".join(rows)
    down = [": ".join(str(x) for x in e) for e in (payload.get("unresponsive_engines") or [])
            if isinstance(e, (list, tuple))]
    why = f" Engines that did not answer: {'; '.join(down)}." if down else ""
    return f"No results for: {query}.{why}"


async def run_search(args: dict) -> dict:
    """The tool body. Never raises: a failed search is a result the model can act on."""
    query = str(args.get("query") or "").strip()
    if not query:
        return {"content": [{"type": "text", "text": "web_search: `query` is empty"}], "is_error": True}
    try:
        limit = int(args.get("max_results") or _DEFAULT_RESULTS)
    except (TypeError, ValueError):
        limit = _DEFAULT_RESULTS
    limit = min(max(limit, 1), _MAX_RESULTS)
    try:
        payload = await asyncio.to_thread(
            _query, search_url(), query, str(args.get("language") or "").strip())
    except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
        return {"content": [{"type": "text", "text": f"web_search failed: {type(exc).__name__}: {exc}"}],
                "is_error": True}
    return {"content": [{"type": "text", "text": format_results(query, payload, limit)}]}


def build_server() -> dict:
    """`{"websearch": <sdk-mcp-server>}`, or {} when search is not configured."""
    if not enabled():
        return {}
    from claude_agent_sdk import ToolAnnotations, create_sdk_mcp_server, tool

    schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "What to search for."},
            "max_results": {"type": "integer", "minimum": 1, "maximum": _MAX_RESULTS,
                            "description": f"How many results to return (default {_DEFAULT_RESULTS})."},
            "language": {"type": "string",
                         "description": "Optional result language, e.g. `en` or `ru`."},
        },
        "required": ["query"],
    }
    web_search = tool(
        TOOL,
        "Search the web. Returns titles, URLs and snippets; open a result with WebFetch to read "
        "it. Replaces the built-in WebSearch, which this backend does not have.",
        schema,
        annotations=ToolAnnotations(readOnlyHint=True),     # usable while a plan waits, as WebSearch is
    )(run_search)
    return {SERVER: create_sdk_mcp_server(name=SERVER, version="1.0.0", tools=[web_search])}


def swap_agent_tools(agents: "dict | None") -> "dict | None":
    """A roster whose roles name WebSearch gets this tool in its place — in the denylist too, or a
    role written to stay offline would search through the replacement. A role with no tool list
    inherits the session's tools, which already carry it."""
    import dataclasses

    if not agents:
        return agents

    def swap(names):
        return [TOOL_ID if t == "WebSearch" else t for t in names] if names else names

    return {name: dataclasses.replace(d, tools=swap(d.tools), disallowedTools=swap(d.disallowedTools))
            for name, d in agents.items()}
