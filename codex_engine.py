"""Isolated Codex runtime adapter for Cardloop.

Claude's engine.py intentionally does not import or depend on this module.  The
web layer selects this adapter only for provider-pinned Codex chats/cards.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import AsyncGenerator, Iterable

import accounts
import adapter_env
import codex_accounts
import context_meter
from grok_jsonl import iter_jsonl


PROVIDER = "codex"
# Operator override only. Unset = the model the live Codex registry marks as its default: OpenAI
# retires Codex models every few months, and a hardcoded id here rotted into a retired one
# (gpt-5.6-sol, retired 2026-12-23) while new chats kept being stamped with it.
DEFAULT_CODEX_MODEL = os.getenv("CODEX_MODEL", "").strip()
CODEX_REASONING_LEVELS = ("low", "medium", "high", "xhigh", "max", "ultra")
# Only a live model row can opt into Persistent. A manually added model has no such row.
CODEX_EFFORTS = (*CODEX_REASONING_LEVELS, "persistent")
LATEST_ASTRA = "latest-astra"
_REGISTRY_TTL_SEC = 300.0
_registry_cache: dict = {"ts": 0.0, "data": None}
# Limits (`refresh_rate_limits`): when they were last asked for, the read in flight, the last failure.
_LIMITS_TTL_SEC = 300.0
_LIMITS_TIMEOUT_SEC = 20.0
_limits_state: dict = {"checked": 0.0, "task": None, "error": ""}
_registry_epoch = 0
_extra_limits: "dict[str, dict]" = {}      # the same three keys per account that is not the default
_COMPACT_START_TIMEOUT_SEC = 60.0          # for the turn to open; the compaction itself is not timed
_CHILD_FLUSH_SEC = 3.0                     # how often a silent parent turn still reports its sub-agents
_CHILD_STEP_TOKENS = 1000                  # a sub-agent row is updated when its size moved by more
_LEDGER_MAX_LINE = 64 * 1024               # one turn's row, its compactions included
_MCP_START_TIMEOUT_SEC = 30
_MCP_TOOL_TIMEOUT_SEC = 180                # Codex's own limit is a minute, and a tool may be waiting for a person


def _configured_extra_models() -> list[str]:
    """Model ids the live Codex registry omits but this installation can run.

    Some staged subscription models are accepted by ``codex exec -m`` before they are
    advertised by the app-server ``model/list`` response.  Keep those operator-owned and
    explicit instead of baking rollout-specific ids into the OSS model registry.
    """
    out: list[str] = []
    for value in os.getenv("CODEX_EXTRA_MODELS", "").split(","):
        model_id = value.strip()
        if re.fullmatch(r"[A-Za-z0-9._-]{2,100}", model_id) and model_id not in out:
            out.append(model_id)
    return out


def _latest_astra(rows: list[dict]) -> dict | None:
    """Newest public, numbered Astra on this login. Ignore previews and other model families."""
    candidates = {}
    for row in rows:
        match = re.fullmatch(r"gpt-(\d+(?:\.\d+)*)-astra", row.get("value") or "")
        if match:
            candidates[tuple(map(int, match[1].split(".")))] = row
    return candidates[max(candidates)] if candidates else None


async def _catalog(codex) -> list[dict]:
    raw = (await codex.models()).model_dump(mode="json", by_alias=True).get("data") or []
    rows = []
    for item in raw:
        model_id = item.get("model") or item.get("id")
        if item.get("hidden") or not model_id:
            continue
        rows.append({
            "value": model_id,
            "label": item.get("displayName") or model_id,
            "default": bool(item.get("isDefault")),
            "default_reasoning": item.get("defaultReasoningEffort"),
            "reasoning_levels": [
                e["reasoningEffort"] for e in item.get("supportedReasoningEfforts") or []
                if e.get("reasoningEffort") in CODEX_EFFORTS
            ],
        })
    return rows


def _picker_models(rows: list[dict]) -> list[dict]:
    latest = _latest_astra(rows)
    if latest:
        rows = [dict(latest, value=LATEST_ASTRA, label=f"Latest Astra · {latest['label']}",
                     default=False, resolved_model=latest["value"]), *rows]
    listed = {row["value"] for row in rows}
    for model_id in _configured_extra_models():
        if model_id not in listed and model_id != LATEST_ASTRA:
            rows.append({"value": model_id, "label": model_id, "default": False,
                         "default_reasoning": None, "reasoning_levels": list(CODEX_REASONING_LEVELS)})
    if DEFAULT_CODEX_MODEL in {row["value"] for row in rows}:
        for row in rows:
            row["default"] = row["value"] == DEFAULT_CODEX_MODEL
    return rows


async def _resolve_model(codex, model: str, effort: str | None) -> str | None:
    # Always check the selected subscription, even if another login populated the UI cache.
    if model and model != LATEST_ASTRA and effort != "persistent":
        return model
    rows = await _catalog(codex)
    if model == LATEST_ASTRA:
        latest = _latest_astra(rows)
        if not latest:
            raise CodexUnavailableError("This Codex login lists no Astra model. Choose another model or login.")
        model = latest["value"]
    if not model:
        model = next((row["value"] for row in rows if row["default"]), "")
    if effort == "persistent" and not any(
        row["value"] == model and "persistent" in row["reasoning_levels"] for row in rows
    ):
        raise CodexUnavailableError(
            f"Persistent is unavailable for {model or 'the default model'} on this Codex login. "
            "Choose another reasoning mode or model.")
    return model or None


def default_model() -> str:
    """The model a Codex run uses when neither the chat, the card nor the project names one:
    CODEX_MODEL, else the default of a registry read younger than its TTL, else "" - then
    `run_codex_engine` asks the registry itself (an old read would keep naming a model OpenAI has
    since retired on a cockpit nobody has opened). Synchronous and never raises (providers.py)."""
    if DEFAULT_CODEX_MODEL:
        return DEFAULT_CODEX_MODEL
    if time.time() - (_registry_cache.get("ts") or 0.0) >= _REGISTRY_TTL_SEC:
        return ""
    data = _registry_cache.get("data") or {}
    return next((m.get("value") or "" for m in data.get("models") or [] if m.get("default")), "")


class CodexUnavailableError(RuntimeError):
    """Raised when a Codex run is requested but the provider is unavailable."""


def codex_enabled() -> bool:
    return os.getenv("CODEX_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}


def _sdk():
    """Import the beta SDK lazily so disabled Codex cannot affect Claude startup."""
    try:
        from openai_codex import ApprovalMode, AsyncCodex, Sandbox
        return AsyncCodex, ApprovalMode, Sandbox
    except Exception as exc:  # pragma: no cover - exercised in deployment failures
        raise CodexUnavailableError(f"Codex SDK is unavailable: {exc}") from exc


# Names a Codex child never inherits from a project's env: a key there must not switch a subscription
# turn to API billing (the account check would refuse the turn instead - still a lost turn), and a home
# there must not switch the subscription that pays.
_ENV_DROP_NAMES = ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_HOME", "CODEX_SQLITE_HOME")
# The Codex shell drops *KEY*/*SECRET*/*TOKEN* names by default; a Claude turn's shell sees the
# project's secrets.env in full, so a Codex turn does too (the cockpit's own secrets are already out of
# os.environ: runtime_secrets).
_SHELL_ENV_OVERRIDES = ("shell_environment_policy.ignore_default_excludes=true",)


def _codex_config(env: "dict | None", account: "str | None" = None):
    """A CodexConfig carrying the project's env and the subscription's home (merged over os.environ by
    the SDK), or None when there is neither - then the SDK's default client is used, unchanged."""
    home = codex_accounts.env(account)
    if not env and not home:
        return None
    from openai_codex import CodexConfig
    if not env:
        return CodexConfig(env=home)
    merged = {k: v for k, v in adapter_env.with_tools_on_path(env).items()
              if isinstance(v, str) and k not in _ENV_DROP_NAMES}
    return CodexConfig(env={**merged, **home}, config_overrides=_SHELL_ENV_OVERRIDES)


def _mcp_servers() -> "dict[str, dict]":
    """The MCP servers a Codex chat gets: those CODEX_MCP_SERVERS names, taken from the operator's Claude config.
    Handed over per thread on purpose: every `codex exec` on this host reads ~/.codex/config.toml, and a background
    script must not inherit a phone or a mailbox. Local servers only: the remote ones sign in with the Claude CLI's
    own tokens, which Codex cannot use."""
    names = [name.strip() for name in os.getenv("CODEX_MCP_SERVERS", "").split(",") if name.strip()]
    if not names:
        return {}
    try:
        known = json.loads(accounts._main_state_file().read_text(encoding="utf-8"))["mcpServers"]
    except Exception as exc:
        print(f"[codex] CODEX_MCP_SERVERS is set, but the Claude config lists no MCP servers: {exc!r}")
        return {}
    out: "dict[str, dict]" = {}
    for name in names:
        server = known.get(name) if isinstance(known, dict) else None
        if not isinstance(server, dict) or not isinstance(server.get("command"), str):
            print(f"[codex] MCP server {name!r} is not a local server of the Claude config: skipped")
            continue
        out[name] = {
            "command": server["command"], "args": [str(a) for a in server.get("args") or []],
            "env": {str(k): str(v) for k, v in (server.get("env") or {}).items()},
            "startup_timeout_sec": _MCP_START_TIMEOUT_SEC, "tool_timeout_sec": _MCP_TOOL_TIMEOUT_SEC,
            # The turn already runs with full access and no one to ask: a tool marked destructive would only be refused.
            "default_tools_approval_mode": "approve",
        }
    return out


def client(env: "dict | None" = None, account: "str | None" = None):
    """An AsyncCodex on this subscription (None = the default one)."""
    AsyncCodex, _, _ = _sdk()
    config = _codex_config(env, account)
    return AsyncCodex(config) if config is not None else AsyncCodex()


def reset_cache() -> None:
    """The default subscription changed, or one was signed in or out: ask Codex again."""
    global _registry_epoch
    _registry_epoch += 1                 # a probe already running answers for the previous login
    _registry_cache.update(ts=0.0, data=None)
    _limits_state["checked"] = 0.0
    _extra_limits.clear()


def _explain(exc: BaseException) -> BaseException:
    """OpenAI seals a conversation's reasoning to the account that produced it, and refuses it from
    another one with a sentence about encrypted content that says nothing to the operator."""
    if "encrypted content" not in str(exc).lower().replace("_", " "):
        return exc
    return CodexUnavailableError(
        "This conversation was started on another ChatGPT account and Codex will not continue it on this one. "
        "Choose the previous subscription in the limits menu or start a new chat.")


def _account_auth(account_response) -> tuple[bool, str | None, str | None]:
    raw = account_response.model_dump(mode="json", by_alias=True)
    account = raw.get("account") or {}
    auth_type = account.get("type")
    # Cardloop intentionally accepts subscription auth only. Never silently bill
    # an API key because one happened to exist in the service environment.
    authenticated = auth_type == "chatgpt"
    return authenticated, auth_type, account.get("planType")


async def provider_info(*, force: bool = False) -> dict:
    """Return feature-flag, auth, models, efforts, and capability metadata."""
    if not codex_enabled():
        return {
            "provider": PROVIDER,
            "enabled": False,
            "available": False,
            "authenticated": False,
            "auth_type": None,
            "models": [],
            "reasoning_levels": list(CODEX_EFFORTS),
            "capabilities": _capabilities(),
            "error": "Codex is disabled by CODEX_ENABLED=false",
        }
    now = time.time()
    if not force and _registry_cache["data"] is not None and now - _registry_cache["ts"] < _REGISTRY_TTL_SEC:
        return _registry_cache["data"]
    _sdk()
    epoch = _registry_epoch
    try:
        # A signed-out default must not disable every other subscription in the picker.
        # This fallback is for model discovery only. Turns still require their own login.
        slots = codex_accounts.list_accounts()
        probe = None
        if not any(a["active"] and a["signed_in"] for a in slots):
            probe = next((a["id"] for a in slots if a["signed_in"]), None)
        async with client(account=probe) as codex:
            account = await codex.account()
            authenticated, auth_type, plan_type = _account_auth(account)
            if not authenticated:
                raise CodexUnavailableError(
                    "Codex is not signed in with a ChatGPT subscription (an API key is not accepted): limits menu → "
                    "Manage subscriptions → Log in"
                )
            models = _picker_models(await _catalog(codex))
            data = {
                "provider": PROVIDER,
                "enabled": True,
                "available": True,
                "authenticated": True,
                "auth_type": auth_type,
                "plan_type": plan_type if not probe else None,
                "models": models,
                "reasoning_levels": list(CODEX_EFFORTS),
                "capabilities": _capabilities(),
                "error": None,
            }
    except Exception as exc:
        data = {
            "provider": PROVIDER,
            "enabled": True,
            "available": False,
            "authenticated": False,
            "auth_type": None,
            "models": [],
            "reasoning_levels": list(CODEX_EFFORTS),
            "capabilities": _capabilities(),
            "error": str(exc),
        }
    if epoch == _registry_epoch:
        _registry_cache.update(ts=now, data=data)
    return data


def capabilities() -> dict:
    """Public accessor for the static capability map (spec-092: runtime.capability_conflicts
    needs this without paying for an account/auth probe — capabilities never depend on live
    auth state, only on what this harness can structurally do)."""
    return _capabilities()


def _capabilities() -> dict:
    return {
        "chat": True,
        "board": True,
        "history": True,
        "search": True,
        "usage": True,
        "plan_mode": True,
        "multi_agent": True,
        "skills": True,
        "plugins": True,
        "interrupt": True,
        "compact": True,
        "early_compact": True,
    }


def _developer_instructions(project_name: str, cwd: str, *, plan_mode: bool, multi_agent: bool,
                            media: str = "") -> str:
    instructions = [
        "You are the Codex engine inside Cardloop.",
        "Before taking task actions, read the durable global rules at $HOME/CLAUDE.md completely.",
        "Then read the nearest applicable CLAUDE.md in the project, if present; the closest file wins for project-local rules.",
        "Do not copy those rules into another file. Follow them in place.",
        f"The selected project is {project_name!r} and its working directory is {cwd!r}.",
    ]
    if plan_mode:
        instructions.extend([
            "This is a planning turn. Inspect and reason in read-only mode.",
            "Do not edit files or mutate external state. Return a concrete implementation plan for operator approval.",
        ])
    if multi_agent:
        instructions.append(
            "Use native Codex subagents when independent parallel work materially improves the result, and synthesize their findings."
        )
    if media:
        instructions.append(media)
    return "\n".join(instructions)


def _enum_value(value) -> str:
    return str(getattr(value, "value", value))


def _item_root(item):
    return getattr(item, "root", item)


def _tool_event(item) -> dict | None:
    item = _item_root(item)
    kind = type(item).__name__
    if kind == "CommandExecutionThreadItem":
        return {"type": "tool", "name": "Bash", "input": {"command": item.command, "cwd": str(item.cwd)}}
    if kind == "FileChangeThreadItem":
        changes = []
        for change in item.changes:
            changes.append(change.model_dump(mode="json", by_alias=True))
        path = next((c.get("path") for c in changes if c.get("path")), "")
        return {"type": "tool", "name": "Edit", "input": {"file_path": path, "changes": changes}}
    if kind == "McpToolCallThreadItem":
        return {"type": "tool", "name": getattr(item, "tool", "MCP"), "input": getattr(item, "arguments", {}) or {}}
    if kind == "DynamicToolCallThreadItem":
        return {"type": "tool", "name": item.tool, "input": item.arguments if isinstance(item.arguments, dict) else {"input": item.arguments}}
    if kind == "WebSearchThreadItem":
        return {"type": "tool", "name": "WebSearch", "input": {"query": item.query}}
    if kind == "ImageViewThreadItem":
        return {"type": "tool", "name": "Read", "input": {"file_path": str(getattr(item, "path", ""))}}
    return None


def _subagent_event(item, *, completed: bool) -> dict | None:
    item = _item_root(item)
    kind = type(item).__name__
    if kind == "CollabAgentToolCallThreadItem":
        receivers = list(getattr(item, "receiver_thread_ids", []) or [])
        task_id = receivers[0] if receivers else getattr(item, "id", "")
        status = _enum_value(getattr(item, "status", "running"))
        terminal_ok = status in {"completed", "success"}
        return {
            "type": "subagent",
            "subtype": "notification" if completed else "started",
            "task_id": task_id,
            "description": getattr(item, "prompt", None) or _enum_value(getattr(item, "tool", "subagent")),
            "status": "completed" if completed and terminal_ok else ("failed" if completed else "running"),
            "summary": None,
            "last_tool_name": None,
        }
    if kind == "SubAgentActivityThreadItem":
        activity = _enum_value(getattr(item, "kind", "progress"))
        status = {"completed": "completed", "closed": "completed", "failed": "failed",
                  "interrupted": "stopped"}.get(activity, "running")
        return {
            "type": "subagent",
            "subtype": "notification" if status != "running" else ("started" if activity == "started" else "progress"),
            "task_type": "local_agent",
            "task_id": getattr(item, "agent_thread_id", ""),
            "description": getattr(item, "agent_path", ""),
            "status": status,
            "summary": activity,
            "last_tool_name": None,
        }
    return None


def normalize_notification(notification) -> Iterable[dict]:
    """Translate one SDK notification into Cardloop's provider-neutral events. Token usage and
    compaction need the turn's history, so `_ContextTracker` handles those."""
    payload = notification.payload
    kind = type(payload).__name__
    if kind == "AgentMessageDeltaNotification":
        yield {"type": "text_delta", "text": payload.delta}
    elif kind in {"ItemStartedNotification", "ItemCompletedNotification"}:
        completed = kind == "ItemCompletedNotification"
        item = _item_root(payload.item)
        subagent = _subagent_event(item, completed=completed)
        if subagent:
            yield subagent
        if not completed:
            tool = _tool_event(item)
            if tool:
                yield tool
        elif type(item).__name__ == "AgentMessageThreadItem" and getattr(item, "text", ""):
            yield {"type": "text", "text": item.text}
    elif kind == "ErrorNotification" and not payload.will_retry:
        message = getattr(payload.error, "message", None) or str(payload.error)
        yield {"type": "error", "exc": RuntimeError(message)}
    elif kind == "AccountRateLimitsUpdatedNotification":
        yield {"type": "rate_limit", "status": "updated", "snapshot": payload.rate_limits.model_dump(mode="json", by_alias=True)}


def context_fields(tokens, window) -> dict:
    """The meter's reading of a Codex thread: one policy for live updates, the final frame and a
    reopened thread (context_meter)."""
    return context_meter.reading(PROVIDER, tokens, window)


def _usage_dict(request, total: "int | None", window: "int | None") -> dict:
    """The counters of the last model request, plus the conversation's size as `total_tokens` (the two
    differ after a compaction)."""
    out = {name: getattr(request, name, 0) if request is not None else 0
           for name in ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_output_tokens")}
    out["total_tokens"] = total or 0
    if window:
        out["context_window"] = window
    return out


def _cache_fields(request) -> dict:
    """The line under an answer, in Claude's terms. Codex counts cached tokens inside input tokens."""
    prompt = getattr(request, "input_tokens", 0) if request is not None else 0
    if not prompt:
        return dict.fromkeys(("prompt_tokens", "cache_read_tokens", "fresh_tokens", "cache_hit_pct"))
    read = request.cached_input_tokens
    return {"prompt_tokens": prompt, "cache_read_tokens": read, "fresh_tokens": max(prompt - read, 0),
            "cache_hit_pct": round(read / prompt * 100)}


def _append_usage(data_dir: Path | None, *, thread_id: str, model: str, project_name: str,
                  session_key: str, entrypoint: str, usage: dict, duration_ms: int | None,
                  compactions: "list[dict] | None" = None, effort: str | None = None) -> None:
    if data_dir is None:
        return
    try:
        path = data_dir / "codex_usage.jsonl"
        row = {
            "ts": time.time(), "provider": PROVIDER, "thread_id": thread_id,
            "project": project_name, "session_key": session_key, "entrypoint": entrypoint,
            "model": model, "duration_ms": duration_ms, **usage,
        }
        if effort:
            row["effort"] = effort
        if compactions:
            row["compactions"] = compactions
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as exc:
        print(f"[codex] usage ledger write failed: {exc}")


def _limits_path(data_dir: Path, account: "str | None") -> Path:
    aid = account or codex_accounts.active_id()
    return data_dir / ("codex_rate_limits.json" if aid == codex_accounts.MAIN_ID else f"codex_rate_limits.{aid}.json")


def _save_rate_limits(data_dir: Path | None, snapshot: dict, account: "str | None" = None, login: str = "") -> None:
    """Persist the newest rate-limit snapshot so the badge survives a restart, with the time it was
    read; the UI dims an old one instead of presenting it as live. `login` = whose numbers they are
    (codex_accounts.login_key when the question was asked)."""
    if data_dir is None or not snapshot:
        return
    try:
        path = _limits_path(data_dir, account)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"ts": time.time(), "login": login, "snapshot": snapshot}, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(path)
    except Exception as exc:
        print(f"[codex] rate-limit snapshot write failed: {exc}")


async def read_rate_limits(account: "str | None" = None) -> dict:
    """Ask Codex for the subscription's limits: a RateLimitSnapshot plus `ordinaryUsageAllowed`.

    Starts one app-server for about a second and spends no quota. Asking is the only way that works:
    the pushed `account/rateLimits/updated` carries no turn id, so the SDK files it in its global
    queue and a turn's own stream never sees it."""
    from pydantic import BaseModel, ConfigDict

    class _Raw(BaseModel):
        model_config = ConfigDict(extra="allow")

    codex = client(account=account)
    try:
        # Not `async with`: when the timeout cancels a start that hangs, the SDK leaves the process
        # and its blocked worker thread behind, one more on every retry. close() ends both.
        await codex.__aenter__()
        response = await codex._client.request(
            "account/rateLimits/read", {"excludeResetCreditDetails": True}, response_model=_Raw)
    finally:
        await codex.close()
    raw = response.model_dump(mode="json")
    limits = raw.get("rateLimits") or {}
    return {**limits, "ordinaryUsageAllowed": raw.get("ordinaryUsageAllowed")} if limits else {}


async def _refresh_rate_limits(data_dir: Path, account: str, state: dict) -> None:
    login = codex_accounts.login_key(account)
    try:
        snapshot = await asyncio.wait_for(read_rate_limits(account), _LIMITS_TIMEOUT_SEC)
        error = ""
    except Exception as exc:
        snapshot, error = {}, str(exc) or type(exc).__name__
    if error and error != state["error"]:
        print(f"[codex] could not read the limits of {account!r}: {error}")
    state["error"] = error
    _save_rate_limits(data_dir, snapshot, account, login)


def refresh_rate_limits(data_dir: Path | None, account: "str | None" = None) -> "asyncio.Task | None":
    """Start reading the limits in the background when the last read is older than the TTL; None when
    it is not. Concurrent callers share one read, and a failed one waits out the TTL as well, so a
    signed-out Codex does not start a process on every poll of the badge."""
    active = codex_accounts.active_id()
    aid = account or active
    state = _limits_state if aid == active else _extra_limits.setdefault(aid, {"checked": 0.0, "task": None, "error": ""})
    task = state["task"]
    if task is not None and not task.done():
        return task
    now = time.time()
    if data_dir is None or now - state["checked"] < _LIMITS_TTL_SEC:
        return None
    state.update(checked=now, task=asyncio.create_task(_refresh_rate_limits(data_dir, aid, state)))
    return state["task"]


def _window_label(window: dict, fallback: str) -> str:
    mins = window.get("windowDurationMins")
    if not isinstance(mins, int) or mins <= 0:
        return fallback
    if mins % 10080 == 0:
        weeks = mins // 10080
        return "Week" if weeks == 1 else f"{weeks} weeks"
    if mins % 1440 == 0:
        days = mins // 1440
        return "Day" if days == 1 else f"{days} days"
    if mins % 60 == 0:
        return f"{mins // 60}-hour window"
    return f"{mins}-minute window"


def _window_spent(window: dict | None) -> bool:
    pct = (window or {}).get("usedPercent")
    return isinstance(pct, (int, float)) and pct >= 100


def _norm_codex_window(window: dict | None, fallback_label: str, *, reached: bool) -> dict | None:
    """One RateLimitWindow → the same row shape the Claude limits use."""
    if not isinstance(window, dict):
        return None
    pct = window.get("usedPercent")
    resets_at = window.get("resetsAt")
    if isinstance(resets_at, (int, float)) and 0 < resets_at < 1_000_000_000:
        # Defensive: a relative "seconds from now" would render as 1970 and read as "soon"
        # forever. Anything below ~2001 cannot be an absolute unix timestamp.
        resets_at = time.time() + resets_at
    return {
        "status": "rejected" if reached or _window_spent(window) else "allowed",
        "resets_at": int(resets_at) if isinstance(resets_at, (int, float)) else None,
        "utilization": (pct / 100.0) if isinstance(pct, (int, float)) else None,
        "label": _window_label(window, fallback_label),
    }


def rate_limits_for_ui(data_dir: Path | None, account: "str | None" = None) -> dict | None:
    """Last known Codex limits in the frontend's row shape, or None if never read.

    `ts` is when the snapshot was read — a window may have rolled over since, and the badge shows
    the age. `refresh_rate_limits` is what keeps it young.
    """
    if data_dir is None:
        return None
    try:
        raw = json.loads(_limits_path(data_dir, account).read_text(encoding="utf-8"))
    except Exception:
        return None
    now_in = codex_accounts.login_key(account)
    if raw.get("login") and now_in and raw["login"] != now_in:
        return None                                       # the previous login's numbers
    snapshot = raw.get("snapshot") or {}
    # "A limit was reached" names no window: blame the spent one, and both only when neither is
    # (a workspace or credit limit). Otherwise a used-up week would lead with the 5-hour window's
    # "3%, resets in 2h".
    reached = bool(snapshot.get("rateLimitReachedType")) and not (
        _window_spent(snapshot.get("primary")) or _window_spent(snapshot.get("secondary")))
    limits: dict = {}
    primary = _norm_codex_window(snapshot.get("primary"), "Primary window", reached=reached)
    if primary:
        limits["primary"] = primary
    secondary = _norm_codex_window(snapshot.get("secondary"), "Secondary window", reached=reached)
    if secondary:
        limits["secondary"] = secondary
    credits = snapshot.get("credits") or {}
    # An empty wallet matters once the plan itself stops serving. While Codex says ordinary usage is
    # allowed it is just an unused top-up, and a red row beside 16 % would be a false alarm.
    if (credits and not credits.get("unlimited") and not credits.get("hasCredits")
            and snapshot.get("ordinaryUsageAllowed") is not True):
        # The failure Igor actually hit: auth fine, subscription fine, wallet empty.
        limits["credits"] = {
            "status": "rejected", "resets_at": None, "utilization": None,
            "label": "Credits (empty)",
        }
    if not limits:
        return None
    return {
        "ts": raw.get("ts"),
        "plan_type": snapshot.get("planType"),
        "limit_name": snapshot.get("limitName"),
        "limits": limits,
    }


async def _start_compaction(codex, thread_id: str):
    """Ask for `thread/compact/start` and return the handle of the turn it opens. The ACK names no turn
    and the router drops the events of a turn nobody subscribed to, so this subscribes the way the SDK's
    own turn start does, through its private pieces (the SDK version is pinned)."""
    unsupported = ("This version of the Codex SDK cannot compact a thread in place (its turn router changed). "
                   "Start a new session, or go back to the SDK version Cardloop pins.")
    try:
        from openai_codex.api import AsyncTurnHandle
        sync = codex._client._sync
        router = sync._router
        thread_lock, send = sync._thread_start_lock, sync.thread_compact
        pending_turn, prepare_turn = router.pending_turn, router.prepare_turn
        condition, states = router._turn_condition, router._turn_states
        failures = router._pending_turn_requests
    except (ImportError, AttributeError) as exc:
        raise CodexUnavailableError(unsupported) from exc

    def opened():
        with thread_lock(thread_id), pending_turn(thread_id) as cursors:
            send(thread_id)
            deadline = time.monotonic() + _COMPACT_START_TIMEOUT_SEC
            with condition:
                while True:
                    # By `turn/started`, not by any event: a usage reading the server re-sends for an
                    # older turn opens a state of this thread too, and that turn never completes again.
                    turn_id = next((
                        tid for tid, state in states.items()
                        if state.thread_id == thread_id and tid not in cursors
                        and any(getattr(event, "method", None) == "turn/started" for event in state.events.values())
                    ), None)
                    if turn_id is not None:
                        return turn_id, prepare_turn(turn_id, thread_id, cursors, for_handle=True)
                    # A process that died leaves its error here.
                    if failures.get(thread_id) is not None:
                        raise failures[thread_id]
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise CodexUnavailableError("Codex did not start the compaction in time")
                    condition.wait(left)

    try:
        turn_id, subscription = await asyncio.to_thread(opened)
        return AsyncTurnHandle(codex, thread_id, turn_id, _subscription=subscription)
    except (AttributeError, TypeError) as exc:
        raise CodexUnavailableError(unsupported) from exc


class _RouterTee:
    """The token readings of turns nobody subscribes to: the size the server re-sends on resume, and a
    sub-agent's (a child thread). Written by the SDK's reader thread, read by the event loop."""

    def __init__(self):
        self._lock = threading.Lock()
        self._readings: "dict[tuple[str, str], tuple[int, int | None]]" = {}      # newest last

    def install(self, codex) -> None:
        router = getattr(getattr(getattr(codex, "_client", None), "_sync", None), "_router", None)
        route = getattr(router, "route_notification", None)
        if route is None:
            return

        def tee(notification):
            try:
                self.note(notification.payload)
            except Exception:      # an exception here would kill the reader thread and the turn with it
                pass
            return route(notification)

        router.route_notification = tee

    def note(self, payload) -> None:
        if type(payload).__name__ != "ThreadTokenUsageUpdatedNotification":
            return
        usage = payload.token_usage
        key = (payload.thread_id, payload.turn_id)
        with self._lock:
            self._readings.pop(key, None)
            self._readings[key] = (usage.last.total_tokens, usage.model_context_window)

    def before(self, thread_id: str, turn_id: "str | None" = None) -> "tuple[int, int | None] | None":
        """The newest reading of this thread that does not belong to `turn_id`."""
        with self._lock:
            return next((reading for (thread, turn), reading in reversed(self._readings.items())
                         if thread == thread_id and turn != turn_id), None)

    def others(self, thread_id: str) -> "dict[str, tuple[int, int | None]]":
        """The newest reading of every other thread."""
        with self._lock:
            return {thread: reading for (thread, _), reading in self._readings.items() if thread != thread_id}


def _ms_between(start, end) -> "int | None":
    return end - start if type(start) is int and type(end) is int and end >= start else None


class _ContextTracker:
    """One turn's token readings and compaction items, turned into `context` / `compact*` events.
    While a compaction runs the readings are held back: they include the summarizer's own request, and
    only the last one before the item completes is the new size."""

    def __init__(self, before, *, manual: bool):
        self._before = before                  # () -> (tokens, window) as measured before this turn
        self.manual = manual
        self.request = None                    # token breakdown of the last request of the conversation
        self.reading = None                    # (tokens, window), once this turn measured or outdated it
        self.compactions: "list[dict]" = []
        self._emitted = None
        self._answered = False                 # the final answer is out: a compaction now is an early one
        self._running: "dict | None" = None
        self._held = None
        self._ended = False                    # a compaction of this turn finished or failed

    def size(self) -> tuple:
        return self.reading if self.reading is not None else self._before()

    def context_event(self) -> dict:
        return {"type": "context", **context_fields(*self.size())}

    def feed(self, payload) -> "list[dict]":
        kind = type(payload).__name__
        if kind == "ThreadTokenUsageUpdatedNotification":
            usage = payload.token_usage
            if self._running is not None:
                self._held = usage
                return []
            self.request = usage.last
            self.reading = (usage.last.total_tokens, usage.model_context_window)
            if self.reading == self._emitted:
                return []
            self._emitted = self.reading
            return [self.context_event()]
        if kind in {"ItemStartedNotification", "ItemCompletedNotification"}:
            completed = kind == "ItemCompletedNotification"
            item = _item_root(payload.item)
            item_kind = type(item).__name__
            if item_kind == "ContextCompactionThreadItem":
                if completed:
                    return self._finish(item, getattr(payload, "completed_at_ms", None))
                return [self._start(item.id, getattr(payload, "started_at_ms", None))]
            if (completed and item_kind == "AgentMessageThreadItem"
                    and _enum_value(getattr(item, "phase", None)) == "final_answer"):
                self._answered = True
        elif kind == "ErrorNotification" and not payload.will_retry:
            return self.fail(getattr(payload.error, "message", None) or str(payload.error))
        elif kind == "TurnCompletedNotification":
            if _enum_value(getattr(payload.turn, "status", None)) == "interrupted":
                return self.fail(None, cancelled=True)
            message = getattr(getattr(payload.turn, "error", None), "message", None)
            return self.fail(message or "Codex ended the turn before the compaction finished")
        return []

    def _start(self, item_id, started_ms) -> dict:
        trigger = "manual" if self.manual else "early" if self._answered else "auto"
        self._running = {"item": item_id, "trigger": trigger, "pre": self.size()[0], "started_ms": started_ms}
        self._held = None
        return {"type": "compact_start", "trigger": trigger, "pre_tokens": self._running["pre"],
                "started_at": started_ms / 1000 if started_ms else time.time()}

    def _finish(self, item, completed_ms) -> "list[dict]":
        events = [] if self._running else [self._start(item.id, getattr(item, "started_at_ms", None))]
        running, held = self._running, self._held
        post = held.last.total_tokens if held is not None else None
        # No reading of the new size: unknown. The old size is certainly wrong now.
        self.reading = (post, (held.model_context_window if held is not None else None) or self.size()[1])
        self._running = self._held = None
        self._ended = True
        ms = _ms_between(running["started_ms"], completed_ms)
        self.compactions.append(
            {"item": item.id, "trigger": running["trigger"], "pre": running["pre"], "post": post, "ms": ms})
        events.append({"type": "compact", "trigger": running["trigger"], "pre_tokens": running["pre"],
                       "post_tokens": post, "post_approx": False, "duration_ms": ms, "item_id": item.id})
        self._emitted = self.reading
        events.append(self.context_event())
        return events

    def fail(self, error: "str | None", *, cancelled: bool = False) -> "list[dict]":
        """End a compaction that did not finish. A `/compact` turn that never got as far as its item
        reports one too: the operator asked for it."""
        events = []
        if self._running is None:
            if not self.manual or self._ended:
                return events
            events.append(self._start(None, None))
        if error:
            error = str(_explain(RuntimeError(error)))
        events.append({"type": "compact_failed", "trigger": self._running["trigger"], "error": error,
                       "cancelled": cancelled})
        self._running = self._held = None
        self._ended = True
        return events


async def _stored_reading(codex, thread_id: str, data_dir: Path | None) -> tuple:
    """(tokens, window) of a resumed thread from its rollout, then our ledger."""
    try:
        response = await codex._client.thread_read(thread_id, include_turns=False)
        thread = response.model_dump(mode="json", by_alias=True).get("thread") or {}
    except Exception:
        thread = {}
    reading = (await asyncio.to_thread(thread_contexts, {thread_id: thread}, data_dir))[thread_id]
    return reading["context_tokens"], reading["context_window"]


async def _with_ticks(stream, every: float):
    """`stream`, plus a None whenever it stayed silent for `every` seconds. A tick never cancels the
    pending read."""
    iterator = stream.__aiter__()
    pending = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(iterator.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=every)
            if not done:
                yield None
                continue
            read, pending = pending, None
            try:
                item = read.result()
            except StopAsyncIteration:
                return
            yield item
    finally:
        if pending is not None:            # torn down mid-read: the stream closes its own subscription
            pending.cancel()
            await asyncio.wait({pending})
        await iterator.aclose()


def _child_progress(tee: _RouterTee, parent: str, children: dict, sent: dict) -> "Iterable[dict]":
    """A `subagent` progress event for every sub-agent of this turn whose context moved."""
    for thread_id, (tokens, window) in tee.others(parent).items():
        if thread_id not in children or abs(tokens - sent.get(thread_id, 0)) <= _CHILD_STEP_TOKENS:
            continue
        sent[thread_id] = tokens
        description, status = children[thread_id]
        yield {"type": "subagent", "subtype": "progress", "task_id": thread_id, "task_type": "local_agent",
               "description": description, "status": status, "summary": None, "last_tool_name": None,
               "context_tokens": tokens, "context_window": window}


def _note_compaction(ctx: "dict | None", session_key: str, event: dict) -> None:
    note = (ctx or {}).get("note_compaction")
    if note is None:
        return
    try:
        note(session_key, PROVIDER, dict(event))
    except Exception as exc:
        print(f"[codex] compaction note failed: {exc}")


async def run_codex_engine(
    *, project_name: str, cwd: str, prompt: str, session_key: str, model: str | None = None,
    resume_thread_id: str | None = None, ctx: dict | None = None, ephemeral: bool = False,
    effort: str | None = None, plan_mode: bool = False, multi_agent: bool = False,
    chat_id: str | None = None, entrypoint: str = "chat", env: dict | None = None,
    codex_account: str | None = None, early_compact: bool = False, **_ignored,
) -> AsyncGenerator[dict, None]:
    """Run one Codex turn and yield Cardloop-normalized events. `env` is the project's environment
    (secrets.env + the cockpit media vars), handed to the Codex process as a Claude turn gets it.
    A `/compact` prompt compacts the resumed thread instead of being sent to the model;
    `early_compact` has Codex compact by itself right after an answer past the early point."""
    if not codex_enabled():
        yield {"type": "error", "exc": CodexUnavailableError("Codex is disabled by CODEX_ENABLED=false")}
        return
    _, ApprovalMode, Sandbox = _sdk()
    account_id = codex_account or codex_accounts.active_id()
    if codex_account and not codex_accounts.can_run(codex_account):
        yield {"type": "error", "exc": CodexUnavailableError(
            "The selected Codex subscription is signed out or removed. Choose another in the limits menu.")}
        return
    manual = context_meter.is_compact_command(prompt)
    if manual and not resume_thread_id:
        yield {"type": "error", "exc": CodexUnavailableError("Nothing to compact: this chat has no Codex thread yet.")}
        return
    data_dir = (ctx or {}).get("DATA")
    login = codex_accounts.login_key(account_id)
    selected_model = model or default_model()
    selected_effort = effort if not manual and effort in CODEX_EFFORTS else None
    sandbox = Sandbox.read_only if plan_mode else Sandbox.full_access
    developer_instructions = _developer_instructions(
        project_name, cwd, plan_mode=plan_mode, multi_agent=multi_agent, media=adapter_env.media_hint(env),
    )
    codex = client(env, account_id)
    tee = _RouterTee()
    thread = turn = tracker = final_turn = None
    finished = recorded = False

    def record() -> None:
        """The ledger row of this turn, written once: before `result`, or on the way out of a turn that
        failed or was stopped."""
        nonlocal recorded
        if recorded or tracker is None or not (finished or tracker.request or tracker.compactions):
            return
        recorded = True
        total = tracker.reading[0] if tracker.reading else 0
        _append_usage(
            data_dir, thread_id=thread.id, model=selected_model, project_name=project_name,
            session_key=session_key, entrypoint=entrypoint,
            usage=_usage_dict(tracker.request, total, tracker.size()[1]),
            duration_ms=getattr(final_turn, "duration_ms", None), compactions=tracker.compactions, effort=selected_effort,
        )

    def result() -> dict:
        tokens, window = tracker.size()
        total = tracker.reading[0] if tracker.reading else 0
        return {
            "type": "result", "thread_id": thread.id, "session_id": None,
            "model": selected_model, "duration_ms": getattr(final_turn, "duration_ms", None),
            **context_fields(tokens, window), **_cache_fields(tracker.request),
            "usage": _usage_dict(tracker.request, total, window),
        }

    try:
        await codex.__aenter__()
        tee.install(codex)                      # before the resume, which re-sends the old size
        authenticated, auth_type, _ = _account_auth(await codex.account())
        if not authenticated:
            raise CodexUnavailableError(
                f"Codex requires ChatGPT subscription auth (current auth: {auth_type or 'none'}): limits menu → "
                "Manage subscriptions → Log in"
            )
        selected_model = await _resolve_model(codex, selected_model, selected_effort)
        thread_kwargs = {
            "approval_mode": ApprovalMode.deny_all,
            "cwd": cwd,
            "developer_instructions": developer_instructions,
            "model": selected_model,
            "sandbox": sandbox,
        }
        # Per thread and per process: the operator's config.toml is never written.
        config: dict = {}
        if early_compact:
            config["model_post_turn_compact_threshold_percent"] = context_meter.CODEX_EARLY_PERCENT
        servers = {} if plan_mode else _mcp_servers()      # a planning turn changes nothing outside either
        if servers:
            config["mcp_servers"] = servers
        if config:
            thread_kwargs["config"] = config
        if resume_thread_id:
            thread = await codex.thread_resume(resume_thread_id, **thread_kwargs)
        else:
            thread = await codex.thread_start(ephemeral=ephemeral, **thread_kwargs)
        # The old size is loaded before the turn: a compaction needs it, and so does a turn that
        # measures nothing. Read now, the rollout cannot yet hold the summarizer's request.
        stored = (None, None)
        if resume_thread_id and tee.before(thread.id) is None:
            stored = await _stored_reading(codex, thread.id, data_dir)
        # Made before the turn starts: a `/compact` that cannot even open its turn is a failed compaction
        # (`compact_failed` and a normal result), not an error.
        tracker = _ContextTracker(
            lambda: tee.before(thread.id, getattr(turn, "id", None)) or stored, manual=manual)
        if manual:
            if context_meter.compact_focus(prompt):
                yield {"type": "text", "note": True, "text":
                       "Codex takes no instructions for compaction: the text after /compact was ignored."}
            turn = await _start_compaction(codex, thread.id)
        else:
            turn = await thread.turn(
                prompt,
                approval_mode=ApprovalMode.deny_all,
                cwd=cwd,
                effort=selected_effort,
                model=selected_model,
                sandbox=sandbox,
            )
        if ctx is not None:
            ctx["running"][session_key] = turn
        final_text = ""
        children: "dict[str, tuple]" = {}      # child thread id -> (description, status)
        child_sizes: "dict[str, int]" = {}
        async with contextlib.aclosing(_with_ticks(turn.stream(), _CHILD_FLUSH_SEC)) as ticks:
            async for notification in ticks:
                if notification is not None:
                    payload = notification.payload
                    events = tracker.feed(payload)
                    # A failed `/compact` lost nothing: it ends in `compact_failed` and a normal result.
                    swallow = manual and any(event["type"] == "compact_failed" for event in events)
                    for event in events:
                        if event["type"] == "compact":
                            _note_compaction(ctx, session_key, event)
                        yield event
                    if type(payload).__name__ == "TurnCompletedNotification":
                        final_turn = payload.turn
                    for event in normalize_notification(notification):
                        if event["type"] == "text":
                            final_text = event.get("text", "")
                        elif event["type"] == "rate_limit" and event.get("snapshot"):
                            _save_rate_limits(data_dir, event["snapshot"], account_id, login)
                        elif event["type"] == "error" and event.get("exc") is not None:
                            if swallow:
                                continue
                            event = {**event, "exc": _explain(event["exc"])}
                        elif event["type"] == "subagent" and event.get("task_id"):
                            children[event["task_id"]] = (event.get("description"), event.get("status"))
                        yield event
                for event in _child_progress(tee, thread.id, children, child_sizes):
                    yield event
        finished = True
        # A chat can spend a different subscription from the global default.
        state = _limits_state if account_id == codex_accounts.active_id() else _extra_limits.get(account_id)
        if state is not None:
            state["checked"] = 0.0
        record()
        if plan_mode and ctx is not None and final_text:
            create_plan = ctx.get("create_pending_plan")
            if callable(create_plan):
                create_plan(ctx, session_key, chat_id, final_text, provider=PROVIDER,
                            codex_thread_id=thread.id, model=selected_model)
        yield tracker.context_event()
        yield result()
    except Exception as exc:
        exc = _explain(exc)
        events = tracker.fail(str(exc) or type(exc).__name__) if tracker is not None else []
        for event in events:
            yield event
        if manual and events:
            record()
            yield tracker.context_event()
            yield result()
        else:
            yield {"type": "error", "exc": exc}
    finally:
        record()
        if ctx is not None and turn is not None and ctx.get("running", {}).get(session_key) is turn:
            # The web handler owns final lock removal. Restore its sentinel so a
            # concurrently arriving request still observes the slot as occupied.
            ctx["running"][session_key] = True
        await codex.close()


async def read_thread(thread_id: str) -> dict:
    """Read a Codex thread with turns without consulting Claude transcripts."""
    async with client() as codex:
        # thread/read does not require resume and works for inactive threads.
        response = await codex._client.thread_read(thread_id, include_turns=True)
        return response.model_dump(mode="json", by_alias=True)


def _rollout_events(thread_id: str, raw_path: str | None, max_bytes: int) -> Iterable[tuple[object, dict]]:
    """Stream a bounded tail of this thread's own rollout. A missing file never blocks history."""
    if not isinstance(raw_path, str):
        return
    try:
        path = Path(raw_path).resolve()
        home = codex_home()
        if not (path.name.startswith("rollout-") and path.name.endswith(f"-{thread_id}.jsonl")
                and any(path.is_relative_to((home / d).resolve()) for d in ("sessions", "archived_sessions"))):
            return
        for _, row in iter_jsonl(path, max_bytes=max_bytes, max_line=16 * 1024):
            payload = row.get("payload")
            if row.get("type") == "event_msg" and isinstance(payload, dict):
                yield row.get("timestamp"), payload
    except (OSError, ValueError, RuntimeError):
        return


def _rollout_context(thread_id: str, raw_path: str) -> dict | None:
    """Read only the recent token_count events of this thread's own rollout, off the event loop."""
    latest = None
    for _, payload in _rollout_events(thread_id, raw_path, 512 * 1024):
        if payload.get("type") != "token_count":
            continue
        info = payload.get("info")
        last = info.get("last_token_usage") if isinstance(info, dict) else None
        if isinstance(last, dict):
            reading = context_fields(last.get("total_tokens"), info.get("model_context_window"))
            if reading["context_tokens"] is not None:
                latest = reading
    return latest


def _thread_context(thread_id: str, thread: dict) -> dict:
    """Current occupancy is the LAST request, never the sum of all requests in a thread.

    thread/read on 0.180 omits tokenUsage. The rollout also covers interrupted turns and
    compactions. If unavailable, our ledger records the same last-request counters per turn.
    """
    usage = thread.get("tokenUsage") or {}
    current = context_fields((usage.get("last") or {}).get("totalTokens"), usage.get("modelContextWindow"))
    if current["context_tokens"] is not None:
        return current
    if isinstance(thread.get("path"), str):
        reading = _rollout_context(thread_id, thread["path"])
        if reading:
            return reading
    return current


def thread_contexts(threads: dict[str, dict], data_dir: Path | None) -> dict[str, dict]:
    """Read one history window or a whole session picker with at most one ledger scan."""
    readings = {tid: _thread_context(tid, thread) for tid, thread in threads.items()}
    missing = {tid for tid, reading in readings.items() if reading["context_tokens"] is None}
    if missing and data_dir:
        for _, row in iter_jsonl(data_dir / "codex_usage.jsonl", max_bytes=4 * 1024 * 1024,
                                 max_line=_LEDGER_MAX_LINE):
            tid = row.get("thread_id")
            if isinstance(tid, str) and tid in missing:
                reading = context_fields(row.get("total_tokens"), row.get("context_window"))
                if reading["context_tokens"]:
                    readings[tid] = reading
    return readings


def compaction_ledger(data_dir: Path | None, thread_id: str) -> dict[str, dict]:
    """item id -> {trigger, pre, post, ms} of one thread's compactions, for `history_messages`.
    Blocking IO: call it off the event loop."""
    out: dict[str, dict] = {}
    if data_dir:
        for _, row in iter_jsonl(data_dir / "codex_usage.jsonl", max_bytes=16 * 1024 * 1024,
                                 max_line=_LEDGER_MAX_LINE):
            if row.get("thread_id") != thread_id or not isinstance(row.get("compactions"), list):
                continue
            for entry in row["compactions"]:
                if isinstance(entry, dict) and isinstance(entry.get("item"), str):
                    out[entry["item"]] = entry
    return out


def recover_compactions(thread_id: str, raw_path: str | None, page: list[dict]) -> None:
    """Fill gaps on this history page when a compaction predates our ledger or the turn is still open.

    The binary can also record a request to the summarizer. Use the last reading BEFORE the
    item started and its zero-input, zero-output boundary reading, never the next user turn.
    Blocking IO. Only the requested completed items may change, never a value recorded live.
    """
    missing = {r["uuid"]: r for r in page if r.get("role") == "compact" and isinstance(r.get("uuid"), str)
               and (r.get("pre_tokens") is None or r.get("post_tokens") is None)}
    if not missing:
        return
    recent = deque(maxlen=8)  # prior request, possible resume / summarizer readings, boundary
    for timestamp, p in _rollout_events(thread_id, raw_path, 32 * 1024 * 1024):
        if p.get("type") == "token_count":
            info = p.get("info")
            last = info.get("last_token_usage") if isinstance(info, dict) else None
            total = last.get("total_tokens") if isinstance(last, dict) else None
            if type(total) is not int or total <= 0 or not isinstance(timestamp, str):
                continue
            try:
                at = datetime.fromisoformat(timestamp)
                if at.tzinfo is None:
                    continue
                ms = round(at.timestamp() * 1000)
            except (ValueError, OSError, OverflowError):
                continue
            recent.append((ms, total, last.get("input_tokens") == last.get("output_tokens") == 0))
            continue
        item = p.get("item")
        if (p.get("type") != "item_completed" or p.get("thread_id") != thread_id
                or not isinstance(item, dict) or item.get("type") != "ContextCompaction"
                or not isinstance(item.get("id"), str) or item["id"] not in missing):
            continue
        start, end = p.get("started_at_ms"), p.get("completed_at_ms")
        if _ms_between(start, end) is None:
            continue
        target = missing.pop(item["id"])
        if target.get("pre_tokens") is None:
            target["pre_tokens"] = next((n for ms, n, _ in reversed(recent) if ms < start), None)
        if target.get("post_tokens") is None and recent:
            ms, total, boundary = recent[-1]
            if boundary and start <= ms <= end:
                target["post_tokens"] = total
        if not missing:
            break


def history_messages(thread_payload: dict, compactions: "dict[str, dict] | None" = None) -> list[dict]:
    thread = thread_payload.get("thread") or {}
    out: list[dict] = []
    for turn in thread.get("turns") or []:
        # turn/steer appends user items to the same turn. Its first prompt still owns the replay.
        has_prompt = False
        answered = False
        for raw_item in turn.get("items") or []:
            item = raw_item.get("root", raw_item)
            kind = item.get("type")
            if kind == "userMessage":
                text = "\n".join(
                    part.get("text", "") for part in item.get("content") or []
                    if part.get("type") == "text" and part.get("text")
                )
                if text:
                    out.append({"role": "user", "text": text, "tools": [], "uuid": item.get("id"),
                                **({"steered": True} if has_prompt else {})})
                    has_prompt = True
            elif kind == "agentMessage" and item.get("text"):
                if item.get("phase") == "final_answer":
                    answered = True
                row = {"role": "assistant", "text": item["text"], "tools": [], "uuid": item.get("id")}
                if item.get("phase") in ("commentary", "final_answer"):
                    row["note"] = item["phase"] == "commentary"
                out.append(row)
            elif kind == "contextCompaction":
                started, completed = item.get("startedAtMs"), item.get("completedAtMs")
                if completed is None and started is not None:
                    continue                    # still running, or it never finished
                known = (compactions or {}).get(item.get("id")) or {}
                # A manual compact has its own turn. Native auto can even precede the user item.
                trigger = known.get("trigger")
                if not trigger and not answered and (has_prompt or any(
                        raw.get("root", raw).get("type") == "userMessage" for raw in turn["items"])):
                    trigger = "auto"
                ms = _ms_between(started, completed)
                out.append({"role": "compact", "text": "", "tools": [], "uuid": item.get("id"), "ts": completed,
                            "trigger": trigger, "pre_tokens": known.get("pre"),
                            "post_tokens": known.get("post"), "post_approx": False,
                            "duration_ms": ms if ms is not None else known.get("ms")})
    return out  # session-history pages these after filtering service messages


async def list_threads(*, cwd: str | None = None, limit: int = 30, search_term: str | None = None) -> list[dict]:
    async with client() as codex:
        response = await codex.thread_list(limit=limit, search_term=search_term)
        rows = response.model_dump(mode="json", by_alias=True).get("data") or []
    if cwd:
        rows = [row for row in rows if row.get("cwd") == cwd]
    return rows


def usage_rows(data_dir: Path, *, days: int | None = None) -> list[dict]:
    path = data_dir / "codex_usage.jsonl"
    if not path.is_file():
        return []
    cutoff = time.time() - days * 86400 if days else 0
    rows = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            row = json.loads(line)
            if row.get("ts", 0) >= cutoff:
                rows.append(row)
    except Exception:
        return rows
    return rows


def codex_home() -> Path:
    """Where every conversation lives, whichever subscription ran it: the home the cockpit shares with
    the operator's own Codex (spec-098; codex_accounts keeps the databases and rollouts there)."""
    return codex_accounts.main_home()


async def delete_thread(thread_id: str) -> None:
    """spec-098: ask the app-server to delete one thread (`thread/delete {threadId}`).

    The SDK has typed wrappers only for fork/archive/unarchive, so this goes through the client's
    raw request (P0, codex-cli 0.153.2). It removes the rollout, the `threads` row and the `logs`
    rows by thread id; it leaves shell snapshots, freed SQLite pages and WAL frames behind (the
    forget adapter sweeps those). It does NOT refuse a thread another process holds: that refusal
    is the caller's. Raises on an app-server error (an unknown thread included)."""
    from pydantic import BaseModel, ConfigDict

    class _Raw(BaseModel):
        model_config = ConfigDict(extra="allow")

    async with client() as codex:
        await codex._client.request("thread/delete", {"threadId": thread_id}, response_model=_Raw)
