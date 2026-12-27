"""ollama_backend.py — local inference as a BACKEND of the Claude harness (spec-092 P3).

Not a provider. Ollama 0.33+ serves a NATIVE Anthropic `/v1/messages` (real `tool_use`
blocks, real Anthropic SSE, a correct multi-step `tool_use` -> `tool_result` -> `end_turn`
round trip — measured, see docs/internal/specs/spec-092-ollama-probe.md), so pointing the
bundled CLI at it with `ANTHROPIC_BASE_URL` buys the ENTIRE agent loop — tools, hooks,
sub-agents, plan mode, ask mode — for an env dict, instead of a third engine with its own
tool set. That is why `runtime.OLLAMA_BACKEND` is a backend of `provider="claude"` and why
`validate_runtime_change` explicitly refuses `provider="ollama"`.

This module owns exactly four things and nothing else:
  * the feature flag and endpoint (env),
  * a LIVE availability probe (the box is real hardware that disappears — see below),
  * the model list that endpoint currently serves,
  * the context window each of those models runs in (spec-099 A).

⚠️ Availability MUST be a live probe, never a config flag. The GPU is shared with ComfyUI
under automatic event-driven arbitration: `comfy-wake.path` fires `gpu-switch comfy` the
moment anyone queues an image on the studio host, which `docker stop`s ollama. It fired
twice in 15 minutes during the original probe, unattended. A config flag would advertise a
backend that is not there and the turn would die as a bare TCP refusal.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import urllib.error
import urllib.request

import runtime_secrets as _rs  # spec-096 P3b: the cockpit scrubs secrets out of os.environ at start

BACKEND = "ollama"

# How long a successful probe is trusted. Short on purpose: the backend can vanish between
# two turns, and a stale "available" is worse than a slow menu — it produces a turn that
# dies mid-sentence instead of a row that is visibly greyed out.
_PROBE_TTL_SEC = 60.0
# A FAILED probe is cached for less: the box usually comes back on its own once ComfyUI
# releases the card, and making the operator wait a full minute to see it return would
# read as "still broken".
_PROBE_FAIL_TTL_SEC = 15.0
_PROBE_TIMEOUT_SEC = 3.0

_cache: dict = {"data": None, "ts": 0.0, "ok": False}

# (pinned num_ctx | None, training length | None) of one model build.
_Limits = "tuple[int | None, int | None]"
# (model name, digest) -> its limits. A model's parameters only change together with its digest,
# so a probe asks about each build once.
_limits_cache: "dict[tuple[str, str], _Limits]" = {}
# model name -> limits of the build currently served; what context_window() reads. Replaced as a
# whole (the probe runs in a thread, readers are on the event loop), never edited in place.
_limits: "dict[str, _Limits]" = {}


def ollama_enabled() -> bool:
    return (os.environ.get("OLLAMA_ENABLED", "") or "").strip().lower() in ("1", "true", "yes", "on")


def base_url() -> str:
    """The endpoint the CLI is pointed at. No trailing slash — the CLI appends `/v1/...`."""
    return (os.environ.get("OLLAMA_BASE_URL", "") or "http://127.0.0.1:11434").rstrip("/")


def default_model() -> str:
    """OLLAMA_DEFAULT_MODEL: the local model a chat lands on when it is switched to the local
    backend, or when it names a model the box does not serve.

    Without it the landing model is whatever `/api/tags` lists first, and ollama lists the
    MOST RECENTLY PULLED model first — so pulling a small test model silently changed which
    model every newly switched chat ran on. With MAX_LOADED_MODELS=1 that also evicts the
    model the box's other clients keep warm. Unset, or naming a model the box does not
    serve, keeps the endpoint's own order.
    """
    return (os.environ.get("OLLAMA_DEFAULT_MODEL", "") or "").strip()


def _put_default_first(models: list[dict]) -> list[dict]:
    """Every consumer that needs ONE model takes `models[0]` (the server's substitution in
    webapp, the chat's fallback) or `m.default` (the picker) — so the default goes first
    AND carries the flag; the rest keep the endpoint's order."""
    want = default_model()
    if not want or not any(m["value"] == want for m in models):
        return models
    ordered = sorted(models, key=lambda m: m["value"] != want)  # stable
    ordered[0] = {**ordered[0], "default": True}
    return ordered


def label() -> str:
    """OLLAMA_LABEL: how the runtime menu names the local row. Unset = "Ollama (local)"."""
    return (os.environ.get("OLLAMA_LABEL", "") or "").strip() or "Ollama (local)"


def model_labels() -> "dict[str, str]":
    """OLLAMA_MODEL_LABELS (`<model>=<label>; <model>=<label>`): display names for the model
    picker. A display name only — the id that reaches the endpoint never changes."""
    out: "dict[str, str]" = {}
    for pair in (os.environ.get("OLLAMA_MODEL_LABELS", "") or "").split(";"):
        name, sep, text = pair.partition("=")
        if sep and name.strip() and text.strip():
            out[name.strip()] = text.strip()
    return out


def context_window(model: "str | None") -> "int | None":
    """The window `model` really runs in on this endpoint, or None when nobody has said.

    Ollama does not refuse an oversized prompt: it silently drops the START of it — the system
    prompt, the tool definitions, CLAUDE.md — and answers 200 with a `usage` that looks healthy
    (measured, spec-099 §Problem 3). So both the CLI's own compaction and the cockpit's meter
    have to know this number, and a guess that is too big is the harmful direction.

    1. `num_ctx` in the model's own Modelfile — ollama applies it over the server default to
       every request that names no window, and /v1/messages never names one.
    2. OLLAMA_CONTEXT_WINDOW — the server's OLLAMA_CONTEXT_LENGTH, for models without one.

    Either is capped at the model's training length, as ollama itself does when it loads one
    (llm/server.go: `if opts.NumCtx > trainCtx`).

    ⚠️ /api/ps is not a source (it reports whoever loaded the runner, e.g. another client's 32K),
    and the training length alone is not one either: it is only the ceiling.
    """
    pinned, trained = _limits.get(model or "", (None, None))
    window = pinned
    if not window:
        m = re.fullmatch(r"\s*(\d+)\s*", os.environ.get("OLLAMA_CONTEXT_WINDOW", "") or "")
        window = int(m.group(1)) if m else 0
    if not window:
        return None
    return min(window, trained) if trained else window


def auth_token() -> str:
    """Ollama ignores it, but the CLI refuses to start without SOME credential."""
    return (_rs.get("OLLAMA_AUTH_TOKEN", "") or "local").strip() or "local"


def _fetch_tags(url: str) -> list[dict]:
    req = urllib.request.Request(f"{url}/api/tags", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=_PROBE_TIMEOUT_SEC) as resp:  # noqa: S310 — operator-configured host
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    return [m for m in (payload.get("models") or []) if isinstance(m, dict)]


def _fetch_limits(url: str, name: str) -> "_Limits":
    """What bounds a model's window: the `num_ctx` its Modelfile pins and its training length."""
    req = urllib.request.Request(
        f"{url}/api/show", data=json.dumps({"model": name}).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=_PROBE_TIMEOUT_SEC) as resp:  # noqa: S310 — operator-configured host
        payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    m = re.search(r"^\s*num_ctx\s+(\d+)\s*$", str(payload.get("parameters") or ""), re.M)
    info = payload.get("model_info") or {}
    trained = info.get(f"{info.get('general.architecture')}.context_length")
    return (int(m.group(1)) if m else None,
            trained if isinstance(trained, int) and trained > 0 else None)


def _learn_limits(url: str, raw: list[dict]) -> None:
    """Refresh `_limits` for the models just listed. Best-effort: a model whose details cannot be
    read falls back to OLLAMA_CONTEXT_WINDOW, and never costs another model the window we know."""
    global _limits
    known: "dict[str, _Limits]" = {}
    reachable = True
    for m in raw:
        name = str(m.get("name") or "").strip()
        if not name:
            continue
        key = (name, str(m.get("digest") or ""))
        if key not in _limits_cache and reachable:
            try:
                _limits_cache[key] = _fetch_limits(url, name)
            except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
                print(f"[ollama] cannot read the parameters of {name}: {type(exc).__name__}")
                # An HTTP status is about this one model. Anything else is the box going away
                # mid-probe: stop asking, or a menu waits out one timeout per model.
                reachable = isinstance(exc, (urllib.error.HTTPError, ValueError))
        if key in _limits_cache:
            known[name] = _limits_cache[key]
    _limits = known


async def backend_info(*, force: bool = False) -> dict:
    """`{backend, enabled, available, models, base_url, error}` — the row the picker shows.

    Never raises: an unreachable box is a normal, frequent state, not an error condition of
    this function. `available=False` carries the reason so the greyed row can say why.
    """
    if not ollama_enabled():
        return {
            "backend": BACKEND, "enabled": False, "available": False, "models": [],
            "base_url": base_url(),
            "error": "local inference is off (set OLLAMA_ENABLED=true)",
        }
    now = time.time()
    cached = _cache["data"]
    ttl = _PROBE_TTL_SEC if _cache["ok"] else _PROBE_FAIL_TTL_SEC
    if not force and cached is not None and (now - _cache["ts"]) < ttl:
        return cached

    url = base_url()
    try:
        raw = await asyncio.to_thread(_fetch_tags, url)
        await asyncio.to_thread(_learn_limits, url, raw)
        labels = model_labels()
        models = _put_default_first([
            {"value": name, "label": labels.get(name, name),
             **({"context_window": w} if (w := context_window(name)) else {})}
            for name in (str(m.get("name") or "").strip() for m in raw)
            if name
        ])
        info = {
            "backend": BACKEND, "enabled": True, "available": bool(models), "models": models,
            "base_url": url,
            "error": None if models else "the endpoint answered but serves no models",
        }
        _cache.update(data=info, ts=now, ok=bool(models))
        return info
    except (urllib.error.URLError, OSError, ValueError, TimeoutError) as exc:
        # The single most common case by far: the GPU was handed to ComfyUI and the
        # container is stopped, so the host still pings while the port refuses.
        info = {
            "backend": BACKEND, "enabled": True, "available": False, "models": [],
            "base_url": url,
            "error": f"{url} is not answering ({type(exc).__name__}) — the GPU may be held by another stack",
        }
        _cache.update(data=info, ts=now, ok=False)
        return info


def reset_cache() -> None:
    """Test hook / explicit refresh — the probe cache is process-wide."""
    global _limits
    _cache.update(data=None, ts=0.0, ok=False)
    _limits_cache.clear()
    _limits = {}
