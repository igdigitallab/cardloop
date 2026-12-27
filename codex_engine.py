"""Isolated Codex runtime adapter for Cardloop.

Claude's engine.py intentionally does not import or depend on this module.  The
web layer selects this adapter only for provider-pinned Codex chats/cards.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
from pathlib import Path
from typing import AsyncGenerator, Iterable

import adapter_env
import codex_accounts
from grok_jsonl import iter_jsonl


PROVIDER = "codex"
# Operator override only. Unset = the model the live Codex registry marks as its default: OpenAI
# retires Codex models every few months, and a hardcoded id here rotted into a retired one
# (gpt-5.6-sol, retired 2026-12-23) while new chats kept being stamped with it.
DEFAULT_CODEX_MODEL = os.getenv("CODEX_MODEL", "").strip()
CODEX_REASONING_LEVELS = ("low", "medium", "high", "xhigh", "max", "ultra")
_REGISTRY_TTL_SEC = 300.0
_registry_cache: dict = {"ts": 0.0, "data": None}
# Limits (`refresh_rate_limits`): when they were last asked for, the read in flight, the last failure.
_LIMITS_TTL_SEC = 300.0
_LIMITS_TIMEOUT_SEC = 20.0
_limits_state: dict = {"checked": 0.0, "task": None, "error": ""}
_registry_epoch = 0
_extra_limits: "dict[str, dict]" = {}      # the same three keys per account that is not the default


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


def _registry_default(raw_models: list) -> str:
    """The model the app-server's `model/list` marks `isDefault` ("" when it marks none)."""
    for item in raw_models:
        if item.get("isDefault") and not item.get("hidden"):
            return item.get("model") or item.get("id") or ""
    return ""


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
            "reasoning_levels": list(CODEX_REASONING_LEVELS),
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
            response = await codex.models()
            raw_models = response.model_dump(mode="json", by_alias=True).get("data") or []
            models = []
            for item in raw_models:
                if item.get("hidden"):
                    continue
                models.append({
                    "value": item.get("model") or item.get("id"),
                    "label": item.get("displayName") or item.get("model") or item.get("id"),
                    "default": bool(item.get("isDefault")),
                    "default_reasoning": item.get("defaultReasoningEffort"),
                    "reasoning_levels": [
                        effort.get("reasoningEffort")
                        for effort in item.get("supportedReasoningEfforts") or []
                        if effort.get("reasoningEffort")
                    ],
                })
            listed = {item.get("value") for item in models}
            for model_id in _configured_extra_models():
                if model_id not in listed:
                    models.append({
                        "value": model_id,
                        "label": model_id,
                        "default": False,
                        "default_reasoning": None,
                        "reasoning_levels": list(CODEX_REASONING_LEVELS),
                    })
            data = {
                "provider": PROVIDER,
                "enabled": True,
                "available": True,
                "authenticated": True,
                "auth_type": auth_type,
                "plan_type": plan_type if not probe else None,
                "models": models,
                "reasoning_levels": list(CODEX_REASONING_LEVELS),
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
            "reasoning_levels": list(CODEX_REASONING_LEVELS),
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
        terminal = any(word in activity.lower() for word in ("complete", "fail", "close"))
        return {
            "type": "subagent",
            "subtype": "notification" if terminal else "progress",
            "task_id": getattr(item, "agent_thread_id", ""),
            "description": getattr(item, "agent_path", ""),
            "status": "failed" if "fail" in activity.lower() else ("completed" if terminal else "running"),
            "summary": activity,
            "last_tool_name": None,
        }
    return None


def normalize_notification(notification) -> Iterable[dict]:
    """Translate one SDK notification into Cardloop's provider-neutral events."""
    payload = notification.payload
    kind = type(payload).__name__
    if kind == "AgentMessageDeltaNotification":
        yield {"type": "text_delta", "text": payload.delta}
    elif kind == "ThreadTokenUsageUpdatedNotification":
        usage = payload.token_usage
        yield {"type": "context", **context_fields(usage.last.total_tokens, usage.model_context_window)}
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
        elif type(item).__name__ == "ContextCompactionThreadItem":
            # The size comes in its own tokenUsage update, sometimes before item/completed.
            yield {"type": "compact", "trigger": "auto", "pre_tokens": None, "post_tokens": None}
    elif kind == "ErrorNotification" and not payload.will_retry:
        message = getattr(payload.error, "message", None) or str(payload.error)
        yield {"type": "error", "exc": RuntimeError(message)}
    elif kind == "AccountRateLimitsUpdatedNotification":
        yield {"type": "rate_limit", "status": "updated", "snapshot": payload.rate_limits.model_dump(mode="json", by_alias=True)}


def context_fields(tokens, window) -> dict:
    """One scale for live updates, the final frame and a reopened thread."""
    window = window if type(window) is int and window > 0 else None
    return {
        "context_tokens": tokens if type(tokens) is int and tokens >= 0 else None,
        "context_window": window,
        "context_warn_at": math.ceil(window * 0.75) if window else None,
        "context_warn_red": math.ceil(window * 0.90) if window else None,
    }


def _usage_dict(usage) -> dict:
    if usage is None:
        return {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0, "reasoning_output_tokens": 0, "total_tokens": 0}
    last = usage.last
    return {
        "input_tokens": last.input_tokens,
        "output_tokens": last.output_tokens,
        "cached_input_tokens": last.cached_input_tokens,
        "reasoning_output_tokens": last.reasoning_output_tokens,
        "total_tokens": last.total_tokens,
        "context_window": usage.model_context_window,
    }


def _append_usage(data_dir: Path | None, *, thread_id: str, model: str, project_name: str,
                  session_key: str, entrypoint: str, usage: dict, duration_ms: int | None) -> None:
    if data_dir is None:
        return
    try:
        path = data_dir / "codex_usage.jsonl"
        row = {
            "ts": time.time(), "provider": PROVIDER, "thread_id": thread_id,
            "project": project_name, "session_key": session_key, "entrypoint": entrypoint,
            "model": model, "duration_ms": duration_ms, **usage,
        }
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


async def run_codex_engine(
    *, project_name: str, cwd: str, prompt: str, session_key: str, model: str | None = None,
    resume_thread_id: str | None = None, ctx: dict | None = None, ephemeral: bool = False,
    effort: str | None = None, plan_mode: bool = False, multi_agent: bool = False,
    chat_id: str | None = None, entrypoint: str = "chat", env: dict | None = None,
    codex_account: str | None = None, **_ignored,
) -> AsyncGenerator[dict, None]:
    """Run one Codex turn and yield Cardloop-normalized events. `env` is the project's environment
    (secrets.env + the cockpit media vars), handed to the Codex process as a Claude turn gets it."""
    if not codex_enabled():
        yield {"type": "error", "exc": CodexUnavailableError("Codex is disabled by CODEX_ENABLED=false")}
        return
    _, ApprovalMode, Sandbox = _sdk()
    account_id = codex_account or codex_accounts.active_id()
    if codex_account and not codex_accounts.can_run(codex_account):
        yield {"type": "error", "exc": CodexUnavailableError(
            "The selected Codex subscription is signed out or removed. Choose another in the limits menu.")}
        return
    login = codex_accounts.login_key(account_id)
    selected_model = model or default_model()
    selected_effort = effort if effort in CODEX_REASONING_LEVELS else None
    sandbox = Sandbox.read_only if plan_mode else Sandbox.full_access
    developer_instructions = _developer_instructions(
        project_name, cwd, plan_mode=plan_mode, multi_agent=multi_agent, media=adapter_env.media_hint(env),
    )
    codex = client(env, account_id)
    turn = None
    try:
        await codex.__aenter__()
        authenticated, auth_type, _ = _account_auth(await codex.account())
        if not authenticated:
            raise CodexUnavailableError(
                f"Codex requires ChatGPT subscription auth (current auth: {auth_type or 'none'}): limits menu → "
                "Manage subscriptions → Log in"
            )
        if not selected_model:
            # Cold registry cache and no CODEX_MODEL: ask this session's registry rather than let
            # the app-server fall back to ~/.codex/config.toml (the operator's own CLI setting).
            listed = (await codex.models()).model_dump(mode="json", by_alias=True).get("data") or []
            selected_model = _registry_default(listed) or None
        thread_kwargs = {
            "approval_mode": ApprovalMode.deny_all,
            "cwd": cwd,
            "developer_instructions": developer_instructions,
            "model": selected_model,
            "sandbox": sandbox,
        }
        if resume_thread_id:
            thread = await codex.thread_resume(resume_thread_id, **thread_kwargs)
        else:
            thread = await codex.thread_start(ephemeral=ephemeral, **thread_kwargs)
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
        final_turn = None
        usage = None
        async for notification in turn.stream():
            for event in normalize_notification(notification):
                if event["type"] == "text":
                    final_text = event.get("text", "")
                elif event["type"] == "rate_limit" and event.get("snapshot"):
                    _save_rate_limits((ctx or {}).get("DATA"), event["snapshot"], account_id, login)
                elif event["type"] == "error" and event.get("exc") is not None:
                    event = {**event, "exc": _explain(event["exc"])}
                yield event
            payload = notification.payload
            payload_kind = type(payload).__name__
            if payload_kind == "ThreadTokenUsageUpdatedNotification":
                usage = payload.token_usage
            elif payload_kind == "TurnCompletedNotification":
                final_turn = payload.turn
        # A chat can spend a different subscription from the global default.
        state = _limits_state if account_id == codex_accounts.active_id() else _extra_limits.get(account_id)
        if state is not None:
            state["checked"] = 0.0
        usage_data = _usage_dict(usage)
        duration_ms = getattr(final_turn, "duration_ms", None)
        _append_usage(
            (ctx or {}).get("DATA"), thread_id=thread.id, model=selected_model,
            project_name=project_name, session_key=session_key, entrypoint=entrypoint,
            usage=usage_data, duration_ms=duration_ms,
        )
        if plan_mode and ctx is not None and final_text:
            create_plan = ctx.get("create_pending_plan")
            if callable(create_plan):
                create_plan(ctx, session_key, chat_id, final_text, provider=PROVIDER,
                            codex_thread_id=thread.id, model=selected_model)
        yield {
            "type": "result", "thread_id": thread.id, "session_id": None,
            "model": selected_model, "duration_ms": duration_ms,
            **context_fields(usage_data["total_tokens"] if usage else None, usage_data.get("context_window")),
            "usage": usage_data,
        }
    except Exception as exc:
        yield {"type": "error", "exc": _explain(exc)}
    finally:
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


def _rollout_context(thread_id: str, raw_path: str) -> dict | None:
    """Read only the recent token_count events of this thread's own rollout, off the event loop."""
    try:
        path = Path(raw_path).resolve()
        home = codex_home()
        if not (path.name.startswith("rollout-") and path.name.endswith(f"-{thread_id}.jsonl")
                and any(path.is_relative_to((home / d).resolve()) for d in ("sessions", "archived_sessions"))):
            return None
        latest = None
        for _, row in iter_jsonl(path, max_bytes=512 * 1024, max_line=16 * 1024):
            payload = row.get("payload")
            if row.get("type") != "event_msg" or not isinstance(payload, dict) or payload.get("type") != "token_count":
                continue
            info = payload.get("info")
            last = info.get("last_token_usage") if isinstance(info, dict) else None
            if isinstance(last, dict):
                reading = context_fields(last.get("total_tokens"), info.get("model_context_window"))
                if reading["context_tokens"] is not None:
                    latest = reading
        return latest
    except (OSError, ValueError, RuntimeError):
        return None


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
        for _, row in iter_jsonl(data_dir / "codex_usage.jsonl", max_bytes=4 * 1024 * 1024, max_line=8192):
            tid = row.get("thread_id")
            if isinstance(tid, str) and tid in missing:
                reading = context_fields(row.get("total_tokens"), row.get("context_window"))
                if reading["context_tokens"]:
                    readings[tid] = reading
    return readings


def history_messages(thread_payload: dict) -> list[dict]:
    thread = thread_payload.get("thread") or {}
    out: list[dict] = []
    for turn in thread.get("turns") or []:
        for raw_item in turn.get("items") or []:
            item = raw_item.get("root", raw_item)
            kind = item.get("type")
            if kind == "userMessage":
                text = "\n".join(
                    part.get("text", "") for part in item.get("content") or []
                    if part.get("type") == "text" and part.get("text")
                )
                if text:
                    out.append({"role": "user", "text": text, "tools": [], "uuid": item.get("id")})
            elif kind == "agentMessage" and item.get("text"):
                out.append({"role": "assistant", "text": item["text"], "tools": [], "uuid": item.get("id")})
            elif kind == "contextCompaction":
                out.append({"role": "compact", "text": "", "tools": [], "uuid": item.get("id"),
                            "ts": item.get("completedAtMs")})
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
