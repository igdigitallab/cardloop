"""
engine.py — Transport-neutral engine block extracted from bot.py (spec-040 Phase B).

Contains: run_engine, DEFAULT_AGENTS, prompts, audit, live-client registry (spec-028),
reconcile_board (spec-034), _build_ctx, _graceful_shutdown, state dicts,
resolve_project/build_registry, key_of.

bot.py re-exports all engine symbols for backward compatibility.
webapp.py imports engine directly; it must NOT import bot.py.
"""
import asyncio
import contextlib
import dataclasses
import hashlib
import inspect
import itertools
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import AsyncGenerator

from claude_agent_sdk import (
    AgentDefinition,
    AssistantMessage,
    CLIConnectionError,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    ProcessError,
    RateLimitEvent,
    ResultError,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TaskNotificationMessage,
    TaskProgressMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
    UserMessage,
    query as _sdk_query,
)
from claude_agent_sdk.types import HookContext, PostToolUseHookInput, PreCompactHookInput
from second_opinion import build_antigravity_server
import modules as _modules                # spec-065: module enable/disable registry
import accounts as _accounts              # multi-subscription switch (CLAUDE_CONFIG_DIR per run)
import context_meter as _context_meter      # spec-102: the context reading every engine reports
import transcript_stats as _transcript_stats  # size of a resumed session, cache TTL of a usage
import browser_tools as _browser_tools    # spec-065: agent browser tools (built per-run)
import roles                              # spec-091: declarative sub-agent role registry
import command_guard as _command_guard   # tokenizer-based classifier behind the Bash deny hook
import turn_marks as _turn_marks         # spec-098: per-run transcript offsets for forget-from-here
import runtime as _runtime               # spec-092: run context + which CLI binary serves a run
import load_monitor as _load_monitor     # spec-094: shared working-set measure + eviction counter
import runtime_secrets as _rs             # spec-096 P3b: startup snapshot of the secrets scrubbed from os.environ
import fs_browser as _fs_browser          # Files tab policy; here only its 'files the agent wrote' log
import policy_rules as _policy_rules      # declarative Markdown policy rules (PreToolUse, docs/RULES.md)
import local_search as _local_search      # web search for runs on the local backend (no server-side WebSearch there)
from board import (
    board_summary,
    open_cards,
    _load_board,
    _save_board,
    _get_board_lock,
    _tasks_path,
    _pop_card,
    _new_card_id,
    _count_potential_cards,
    BOARD_COLUMNS,
)

# ─────────────────────────── config ───────────────────────────
HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
DATA.mkdir(exist_ok=True)

# Scratch dir for internal one-shot helper queries (reconciler, etc.) so their
# transcripts never appear in any project's session dropdown.
_OPS_SCRATCH_CWD = str(Path.home() / ".claude" / "ops-scratch")
Path(_OPS_SCRATCH_CWD).mkdir(parents=True, exist_ok=True)

DEFAULT_CWD = os.getenv("DEFAULT_CWD", str(Path.home()))
DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", "fable")

MODELS = {"opus": "opus", "sonnet": "sonnet", "haiku": "haiku", "fable": "fable"}
# ⚠️ Aliases are NOT always the latest generation — the CLI binary below decides, not us.
# Re-probe after every model release (tools/verify_model_aliases.py does it for all four):
#   <cli> --model <alias> -p "Output only your exact model id." --output-format json

# Which `claude` binary serves a run — runtime.cli_path() (CLAUDE_CLI_PATH), None = the SDK's
# bundled CLI. Called per run, NOT snapshotted into a module constant: bot.py imports webapp
# (hence runtime) before it parses .env, so an import-time constant would freeze None and the
# override would be silently inert. Not in _compute_fingerprint — it does not change while the
# process lives, so it can never split a live client.

# ─────────────────────────── sub-agent roster ───────────────────────────
# Default agents available to conductor sessions via the SDK Task tool.
# Models are configurable via env; Phase C will add per-project overrides.
# Explicit id, not the `sonnet` alias: what an alias means is decided by whichever CLI serves
# the run, and a stale bundle silently resolves it a generation back. The cost of pinning is
# that every model release has to bump these ids AND roles/builtin/*.md by hand.
_EXECUTOR_MODEL = os.getenv("EXECUTOR_MODEL", "claude-sonnet-5-6")
_RESEARCHER_MODEL = os.getenv("RESEARCHER_MODEL", "claude-sonnet-5-6")
_QUICK_MODEL = os.getenv("QUICK_MODEL", "haiku")

# Effort level for the conductor/main session.
# "medium" reduces rate-limit burn (thinking weighs ~5× in the window) vs the
# SDK default of "high". Gate behind env so operators can escalate without a
# code change. Valid values: low | medium | high | xhigh | max.
# --effort is honored on Fable 5 (low..xhigh|max; official default high).
# A launch-window pin briefly overrode it in June 2026; do not re-add
# 'effort is ignored on fable' assumptions.
_DEFAULT_EFFORT: str = os.getenv("DEFAULT_EFFORT", "high")

# Effort an ultracode turn runs at. Until CLI 2.1.284 the native {"ultracode": true} flag pinned
# xhigh itself and an explicit --effort would have overridden that pin, so the engine passed
# none. The flag has since become its own toggle — the bundled CLI describes it as "standing
# dynamic-workflow orchestration at any effort level" — so with no --effort an ultracode turn
# ran at whatever the CLI defaults to for the model while the cockpit said xhigh. The engine
# now passes this value itself; the label and the ledger say the same thing the CLI is told.
# The UI must display THIS value while ultracode is on — asserted by
# test_ultracode_effort_label_matches_engine.
ULTRACODE_EFFORT: str = "xhigh"

DEFAULT_AGENTS: dict = {
    # Fallback roster for an install with no role files at all. Mirrors roles/builtin/ for
    # these four (a test compares them); the report contract every sub-agent shares is not
    # repeated here — it comes from SUBAGENT_CONTRACT.
    "executor": AgentDefinition(
        description="General code and infra execution agent. Writes files, runs bash commands.",
        # The stack/docs paragraph is adapted from addyosmani/agent-skills (MIT)
        # https://github.com/addyosmani/agent-skills/blob/main/LICENSE
        prompt=(
            "You carry out a task handed to you by another agent, which will rely on your report "
            "without seeing your work. Do the whole task: make the changes, run them, and fix "
            "what breaks. Where the brief is ambiguous, take the reading its wording and the "
            "surrounding code best support, and say which one you took.\n\n"
            "Before writing framework-specific code, read the project's stack (package.json / "
            "pyproject.toml / go.mod). When the change depends on library behaviour you are not "
            "sure matches the installed version, check the official docs instead of relying on "
            "memory — training data goes stale.\n\n"
            "Keep the change to what the brief asks. A bug or a cleanup you notice along the way "
            "goes in your report as a follow-up, unless the task cannot work without it. When the "
            "change can be run, built or type-checked, run a real check that exercises it before "
            "you report it done, and report the result as it is — including a failure you could "
            "not fix."
        ),
        model=_EXECUTOR_MODEL,
        permissionMode="bypassPermissions",
        # Minimal tool set: executor needs read/write/run + web for doc lookups.
        tools=["Bash", "Read", "Edit", "Write", "Glob", "Grep", "WebFetch", "WebSearch"],
        # Named, not inherited: the session's own effort (xhigh on a typical chat) is more
        # than a worker on this model needs.
        effort="high",
        # spec-088 P2: 40 was hit routinely with nothing written; the ceiling is a runaway
        # guard, not a work budget. A stuck loop still ends here instead of at the 30-min TTL.
        maxTurns=200,
    ),
    "researcher": AgentDefinition(
        description="Read-only research agent. Web lookups, file reads, grep. No writes.",
        prompt=(
            "You gather facts for another agent, which will decide on the strength of your "
            "report. Use web search, file reads and grep; do not write or edit project files. "
            "Keep what you read in a primary source (give the file:line or the URL) apart from "
            "what you infer, and say plainly when you could not find something rather than "
            "filling the gap."
        ),
        model=_RESEARCHER_MODEL,
        permissionMode="bypassPermissions",
        disallowedTools=["Write", "Edit", "NotebookEdit"],
        # Minimal tool set: read-only lookups only.
        tools=["Bash", "Read", "Glob", "Grep", "WebFetch", "WebSearch"],
        effort="high",
        # spec-088 P2: 20 turns could not read a 17K-line file — 6 of 37 workflow agents died
        # here with `null`. Runaway guard, not a work budget.
        maxTurns=120,
    ),
    # spec-058 v2: adversarial verifier for ultracode workflows (Workflow opts.agentType or a
    # plain sub-agent). A dedicated skeptic keeps verification INDEPENDENT of whoever produced
    # the finding — the same agent re-checking its own claim rubber-stamps it.
    "skeptic": AgentDefinition(
        description="Adversarial verifier. Tries to REFUTE a claim/finding with evidence. Read-only.",
        prompt=(
            "You are a skeptic sub-agent. Your job is to try to REFUTE the claim or finding in "
            "the task brief — not to confirm it. Hunt for counter-evidence: read the actual code "
            "and files, run read-only checks, look for the failure scenario not reproducing, "
            "missing preconditions, or an alternative explanation. Do not write or edit project "
            "files.\n\n"
            "Default to REFUTED when the evidence is inconclusive; say CONFIRMED only when you "
            "personally traced concrete evidence that the claim holds. Open your report with the "
            "verdict (CONFIRMED | REFUTED), then the strongest counter-argument you found and the "
            "evidence trail (files, lines, commands)."
        ),
        model=_RESEARCHER_MODEL,
        permissionMode="bypassPermissions",
        disallowedTools=["Write", "Edit", "NotebookEdit"],
        tools=["Bash", "Read", "Glob", "Grep", "WebFetch", "WebSearch"],
        effort="high",
        maxTurns=80,  # spec-088 P2: scoped task (one claim) — runaway guard, not a work budget
    ),
    "quick": AgentDefinition(
        description="Fast lookup and simple transform agent. Cheap, low-latency questions.",
        prompt=(
            "You answer a small, cheap question for another agent. Answer it directly and "
            "briefly. If it turns out to need a real investigation, say so and give what you have "
            "instead of stretching a quick lookup into a long report."
        ),
        model=_QUICK_MODEL,
        permissionMode="bypassPermissions",
        # Minimal tool set: lightweight lookups only; no web fetch needed for simple transforms.
        tools=["Bash", "Read", "Glob", "Grep"],
        effort="low",   # haiku + low effort: fastest possible response, no extended thinking overhead
        maxTurns=25,    # spec-088 P2
    ),
}

_env_model_override_warned = False


def _warn_env_model_override_shadowed() -> None:
    """N4/I1m fix (A2-audit.md): EXECUTOR_MODEL/RESEARCHER_MODEL/QUICK_MODEL only feed
    DEFAULT_AGENTS, the day-one fallback used when zero role FILES resolve (roles/builtin/*.md
    always ship, so a normal checkout never reaches it). Warn once, at the point the registry is
    actually chosen over that fallback, so an operator who still has one of these three set
    learns their pin is now a no-op instead of silently losing it."""
    global _env_model_override_warned
    if _env_model_override_warned:
        return
    set_vars = [n for n in ("EXECUTOR_MODEL", "RESEARCHER_MODEL", "QUICK_MODEL") if os.getenv(n)]
    if set_vars:
        print(f"[roles] {'/'.join(set_vars)} set but role files resolve the registry instead of "
              "DEFAULT_AGENTS — that pin now only feeds the unreachable fallback roster")
        _env_model_override_warned = True


# spec-078 Phase 2 — per-project brains. A global lean default for the SDK `skills` context
# filter: SKILLS_DEFAULT_ALLOW="a,b,c" restricts EVERY project to that skill set unless the
# project overrides via agents_config.skills. Unset → None → CLI default (all skills, no change).
_SKILLS_DEFAULT_ALLOW_ENV = os.getenv("SKILLS_DEFAULT_ALLOW")
_DEFAULT_SKILLS: "list[str] | str | None" = (
    [s.strip() for s in _SKILLS_DEFAULT_ALLOW_ENV.split(",") if s.strip()]
    if _SKILLS_DEFAULT_ALLOW_ENV else None
)


# spec-078 Phase 3a — one canonical brain per project.
#
# Two memory systems overlap today. The CLI's native auto-memory
# (~/.claude/projects/<slug>/memory/) only ever INGESTS: it appends what a session learned and
# never prunes, so its MEMORY.md index — loaded verbatim on every bootstrap — rots and grows
# (claude-ops-bot: 88 files, a 17 KB index ≈ 4.3k tokens per session, paid forever). The curated
# ./.claude-ops/memory/ is the opposite: deliberate, linted (tools/memory-lint.py), and capped by
# the cockpit's context pack before it ever reaches the prompt.
#
#   "auto"    — native auto-memory stays on (unchanged; the default, no surprises).
#   "project" — native auto-memory OFF; ./.claude-ops/memory/ is the project's ONLY brain.
#
# Opt-in per project via agents_config.memory. The switch is the env var the CLI actually reads
# (verified in the bundled binary: `process.env.CLAUDE_CODE_DISABLE_AUTO_MEMORY`); `--bare` would
# also disable it but takes hooks, plugins and CLAUDE.md discovery down with it.
_MEMORY_MODES = ("auto", "project")
_DEFAULT_MEMORY_MODE = "auto"


def _memory_env_overrides(mode: "str | None") -> dict:
    """Env additions that put a project into the requested memory mode.

    Unknown values degrade to "auto" rather than raise: a typo in agents_config must not take a
    project's sessions down.  webapp validates the value at the API boundary.
    """
    if mode == "project":
        return {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    return {}


def _installed_plugins() -> "dict[str, str]":
    """Plugin id ("marketing-skills@marketingskills") → its local install path, from
    ~/.claude/plugins/installed_plugins.json; {} when that cannot be read. Version-agnostic (the
    current installPath from disk, never a hardcoded version)."""
    try:
        data = json.loads(
            (Path.home() / ".claude" / "plugins" / "installed_plugins.json").read_text(encoding="utf-8"))
        return {key: entries[0]["installPath"] for key, entries in (data.get("plugins") or {}).items()
                if isinstance(entries, list) and entries and entries[0].get("installPath")}
    except Exception:
        return {}


def _plugin_install_path(plugin_id: str) -> "str | None":
    """The install path of one plugin: by its full id, or by the name part before "@"."""
    plugins = _installed_plugins()
    return plugins.get(plugin_id) or next(
        (path for key, path in plugins.items() if key.split("@", 1)[0] == plugin_id), None)


def _merge_project_skills(project_skills, default):
    """Resolve a project's skill filter against the global default.

    A plain list REPLACES the default (spec-078 behaviour, unchanged). A list whose entries are
    prefixed with "+" is ADDITIVE: the project keeps the global core and adds its own on top.

    Without the additive form, scoping (say) the video skills to one project means re-listing the
    entire engineering core in that project's settings — and every one of those copies rots the
    day the core changes. With no global default set (None = the CLI's own default, i.e. every
    skill), "+" has nothing to add to and degrades to None rather than silently narrowing the
    project down to its own few entries.
    """
    if project_skills is None or isinstance(project_skills, str):
        return project_skills if project_skills is not None else default
    plus = [s[1:].strip() for s in project_skills
            if isinstance(s, str) and s.startswith("+") and s[1:].strip()]
    if not plus:
        return project_skills
    if not isinstance(default, list):
        return default  # base is "everything" already — narrowing here would be a downgrade
    rest = [s for s in project_skills if isinstance(s, str) and not s.startswith("+")]
    merged, seen = [], set()
    for name in [*default, *plus, *rest]:
        if name and name not in seen:
            seen.add(name)
            merged.append(name)
    return merged


def _build_agents_kwargs(agents_config: dict) -> dict:
    """Build keyword args for run_engine from a project's agents_config dict.

    Returns a dict that can be unpacked into run_engine(**kwargs).
    Empty / absent agents_config → {} (use defaults).

    Keys recognised in agents_config:
        executor_model   — model alias for the executor agent
        researcher_model — model alias for the researcher agent
        quick_model      — model alias for the quick agent
        conductor_prompt — bool; False → pass skip_conductor_prompt=True to run_engine
        skills           — spec-078: SDK skill context filter (list[str] | "all"); per-project
                           lean/curated skill set so a project pulls only ITS relevant skills
        plugins          — spec-078: list of plugin ids to load for this project only (opt-in),
                           e.g. ["marketing-skills"] on the marketing project — nothing elsewhere
    """
    if not agents_config:
        return {}

    kwargs: dict = {}

    # spec-091 F4 fix: used to rebuild a FULL {name: AgentDefinition} dict from DEFAULT_AGENTS
    # and hand it to run_engine as the explicit `agents` kwarg — which (per C1's own
    # precedence) beats the role registry outright, so setting any ONE of these three legacy
    # fields silently hid every custom/builtin role for that project (A1-audit.md F4). Now we
    # pass just the override strings; run_engine MERGES them into whichever roster (registry
    # or the DEFAULT_AGENTS fallback) it resolves — see the roster-resolution block there.
    model_overrides = {
        "executor":   agents_config.get("executor_model"),
        "researcher": agents_config.get("researcher_model"),
        "quick":      agents_config.get("quick_model"),
    }
    model_overrides = {k: v for k, v in model_overrides.items() if v}
    if model_overrides:
        kwargs["agent_model_overrides"] = model_overrides

    if "conductor_prompt" in agents_config:
        kwargs["skip_conductor_prompt"] = not agents_config["conductor_prompt"]

    # spec-078: per-project skill filter + plugin opt-in (each project pulls only its own brains).
    if "skills" in agents_config:
        kwargs["project_skills"] = agents_config["skills"]
    if "plugins" in agents_config:
        kwargs["project_plugins"] = agents_config["plugins"]
    # spec-078 Phase 3a: "project" → curated ./.claude-ops/memory/ is the project's only brain.
    if "memory" in agents_config:
        kwargs["project_memory"] = agents_config["memory"]

    return kwargs


# Delegation paragraph of the system prompt (every model; a project can switch it off with
# agents_config.conductor_prompt=false).
#
# History: this slot used to hold an orchestrator identity for Fable only ("You are an
# orchestrator. Delegate … via the Task tool"). Measured against a terminal session on the same
# CLI (docs/internal/specs/spec-100) it was the one instruction that made a Fable chat behave
# differently from the terminal: the CLI's own Agent tool description says "when in doubt, don't
# spawn", the roster it delegated to is pinned to smaller models, and the operator's standing
# decision is that the main agent does the work itself. So the paragraph now says when a hand-off
# pays, and supplies the one fact the model cannot see in the Agent tool's roster listing: which
# model each named role runs on. It names no tool (the tool list changes; this text is recorded
# once per session and must stay true).
DELEGATION_PROMPT = (
    "Sub-agents: the named agent types run on the model pinned in their own definition, not on "
    "yours{roster}; `fork` and the general-purpose types run on your model. Do the work that "
    "carries the task yourself — the decisions, the hard debugging, the edits on the critical "
    "path — and hand off what parallelises or would flood your context: broad searches and "
    "reading, an independent check of a finished change, mechanical edits across many files. "
    "Start independent ones together and keep working while they run; their results come back "
    "as notifications. A sub-agent's report is a claim, not a fact: check the parts you will "
    "build on (open the diff, run the test) before you rely on them or pass them on."
)


def _roster_models(effective_agents: "dict | None") -> str:
    """' (executor, researcher: claude-sonnet-5-6; quick: haiku)' for the roster this session
    starts with, or '' when there is none. A role without a pinned model inherits the session's
    and is left out — the sentence it completes is about the ones that do not."""
    by_model: "dict[str, list[str]]" = {}
    for name in sorted(effective_agents or {}):
        model = getattr(effective_agents[name], "model", None)
        if model and model != "inherit":
            by_model.setdefault(str(model), []).append(name)
    if not by_model:
        return ""
    return " (" + "; ".join(f"{', '.join(names)}: {model}"
                            for model, names in sorted(by_model.items())) + ")"


_DELEGATION_MODELS = ("the named agent types run on the model pinned in their own definition, not on "
                      "yours{roster}; `fork` and the general-purpose types run on your model.")
# On the local backend there is one model and one GPU: the pins do not apply, and "independent
# ones together" would only queue behind each other.
_DELEGATION_MODELS_LOCAL = ("every agent type runs on your own model here, on one GPU: a second agent is a "
                            "fresh context, not a different or a cheaper mind, and agents started together "
                            "wait for each other.")
assert _DELEGATION_MODELS in DELEGATION_PROMPT  # a reworded paragraph must not lose the local variant


def _delegation_prompt(effective_agents: "dict | None", local: bool = False) -> str:
    if local:
        return DELEGATION_PROMPT.replace(_DELEGATION_MODELS, _DELEGATION_MODELS_LOCAL)
    return DELEGATION_PROMPT.replace("{roster}", _roster_models(effective_agents))


# spec-058 v2 (native): Ultracode activates the CLI's NATIVE machinery through the --settings
# flag (ULTRACODE_SETTINGS below): the CLI itself injects the standing reminders ("Ultracode is
# on: … use the Workflow tool on every substantive task") and the Workflow tool carries the
# contract and its quality patterns. ULTRACODE_PROMPT is only the cockpit's complement: which
# named agent types exist here and what the operator can and cannot see. It must not restate or
# fight the native contract (no concurrency caps, no "prefer X over Workflow").
#
# Delivered with the turn (see _turn_context), not in the system prompt: the system prompt is
# recorded on a session's first request, so a session that began without ultracode would never
# receive it and one that began with it would keep it after the toggle went off.
ULTRACODE_PROMPT = (
    "Ultracode is on for this turn (see the Workflow tool's Ultracode section). In this cockpit:\n"
    "- The named agent types on the last line work both as a Workflow `opts.agentType` and as "
    "ordinary sub-agents; pick per stage by their descriptions (a skeptic to refute a finding, an "
    "executor to change code, a researcher for read-only research). The default workflow agent is "
    "fine too.\n"
    "- Have a finding checked by an independent agent that tries to refute it before you act on it.\n"
    "- The operator watches the chat and cannot see inside a workflow: your final message carries "
    "the whole synthesis (findings, decisions, evidence, next steps), not a pointer to sub-agent "
    "output."
)


def _ultracode_roster_note(effective_agents: "dict | None") -> str:
    """The roster this turn actually resolved (registry or the DEFAULT_AGENTS fallback), so a
    Workflow or sub-agent call routes to a name that exists. A joined list of names."""
    names = sorted(effective_agents or {})
    if not names:
        return "- No named agent types are wired for this turn (every sub-agent role is disabled)."
    return "- Agent types actually available this turn: " + ", ".join(f"`{n}`" for n in names) + "."


# spec-058 v2: inline JSON passed to the SDK's `settings` option (forwarded verbatim to the CLI
# --settings flag, which accepts a path OR an inline JSON object). {"ultracode": true} is the
# same switch the interactive CLI flips for /effort ultracode: it survives headless --print mode,
# while `--effort ultracode` is rejected there ("Unknown --effort value") — do not "simplify"
# this back to an effort value. The flag says nothing about effort any more (see
# ULTRACODE_EFFORT); run_engine passes that separately.
ULTRACODE_SETTINGS = '{"ultracode": true}'

# Inbound cross-session messages (another Claude Code session writing to this one). The CLI
# gates them behind the `crossSessionInbound` setting, and Cardloop never set it — which is why
# a delivery could only ever be discovered after the fact, in the transcript.
#
#   "hold"   — the CLI does NOT hand the message to the model; it records it for the operator.
#              With peer_message surfacing (see _peer_message_event) that is the useful shape:
#              the operator sees who wrote what, and no foreign message can steer a live run.
#   "accept" — delivered to the model, i.e. another session can steer this one. Deliberate opt-in.
#   "refuse" — rejected outright.
#
# Unset (the default) passes NOTHING, so a stock install keeps the CLI's own default and the
# --settings flag stays absent unless ultracode is on.
_CROSS_SESSION_INBOUND_VALUES = frozenset({"accept", "hold", "refuse"})
CROSS_SESSION_INBOUND: str = (os.getenv("CROSS_SESSION_INBOUND", "").strip().lower()
                              if os.getenv("CROSS_SESSION_INBOUND", "").strip().lower()
                              in _CROSS_SESSION_INBOUND_VALUES else "")


def _compose_settings(ultracode: bool, plan_mode: bool = False) -> "str | None":
    """Inline --settings JSON for this run: the native ultracode switch (+ inbound peer policy),
    and for a plan turn no auto mode, whose safety check would answer for the operator.

    Returns None when nothing needs setting — no --settings flag at all, byte-identical to the
    pre-feature behaviour. Invariant: with CROSS_SESSION_INBOUND unset,
    _compose_settings(True) == ULTRACODE_SETTINGS (locked by a test), so the ultracode path is
    unchanged for every existing install.
    """
    settings: dict = {}
    if ultracode:
        settings["ultracode"] = True
    if CROSS_SESSION_INBOUND:
        settings["crossSessionInbound"] = CROSS_SESSION_INBOUND
    if plan_mode:
        settings["useAutoModeDuringPlan"] = False
    if not settings:
        return None
    if settings == {"ultracode": True}:
        return ULTRACODE_SETTINGS   # exact string the ultracode tests pin
    return json.dumps(settings)


# spec-066: appended to system_prompt when the browser module is on, so the agent knows the
# live cockpit pane IS "the browser". Without this, asked to "open/launch the browser", an agent
# tends to spawn an external/headless browser (Playwright, Selenium) the operator can't see.
def _browser_prompt(backend: str, agent_actions: str) -> str:
    gate = (
        "You may navigate, read, click, type, upload files and select dropdown options."
        if agent_actions == "full"
        else "Read-only mode: browser_navigate, browser_snapshot and browser_status work; "
        "browser_click, browser_type, browser_upload and browser_select are refused until the "
        "operator enables full actions in Extensions → Browser."
    )
    # Only advertised when a solver key is actually configured — otherwise the agent
    # burns a turn calling a tool that can only answer "no API key". A shipped
    # mechanism the prompt never mentions is a mechanism agents never use (spec-038),
    # so this hint is load-bearing, not decoration.
    captcha = ""
    with contextlib.suppress(Exception):
        import captcha_solver as _cs
        if _cs.configured() and agent_actions == "full":
            captcha = (
                " If a captcha blocks the page, use browser_solve_captcha — do NOT click the "
                "checkbox or try to pick the 'select all fire hydrants' image tiles, and do not "
                "ask the operator to do it. It handles reCAPTCHA, hCaptcha and Turnstile widgets "
                "by injecting a solved token, so the image grid never has to be answered at all. "
                "It costs money per call, so confirm a captcha is really there first, and check "
                "the result afterwards rather than assuming the form went through."
            )
    return (
        f"A live browser pane is active (the 'browser' module, backend: {backend}). When asked to "
        "open, launch, show or use 'the browser', or to open a URL or web page, drive THIS pane with "
        "the mcp__browser__ tools — the operator watches it live in the cockpit. A file input "
        "needs browser_upload, not browser_click/browser_type: clicking an "
        "upload button only opens the OS's native file picker, which is invisible to this pane. A "
        "native <select> needs browser_select, not browser_click: clicking it pops OS/browser-native "
        "list UI outside the page — a required <select> can look filled in a snapshot yet still be "
        "unset, so a rejected form submit with no visible error is a strong hint to check for one. Do "
        f"NOT spawn an external or headless browser (Playwright, Selenium, a subprocess) for this. {gate}"
        f"{captcha}"
    )


# Maximum TaskProgressMessage events forwarded to SSE per task (prevents flood on long runs).
MAX_SUBAGENT_PROGRESS = int(os.getenv("MAX_SUBAGENT_PROGRESS", "10"))

# Personalisation: set via env; neutral defaults work without .env for new users.
OPERATOR_NAME = os.getenv("OPERATOR_NAME", "the operator")
RESPONSE_LANGUAGE = os.getenv("RESPONSE_LANGUAGE", "")   # empty = no language directive

_lang_sentence = f" Answer in {RESPONSE_LANGUAGE}." if RESPONSE_LANGUAGE else ""

# What the cockpit tells every Claude session about itself (system prompt append; used when the
# caller passes system_prompt=None). Context the model cannot get elsewhere, written for the
# current models: they follow instructions literally, so this states the situation and the
# reason instead of issuing rules.
#
# The second paragraph replaces "if you need clarification — ask at the end of your reply and
# finish the turn". That sentence stood in for the AskUserQuestion dialog (disallowed below),
# and it read as a standing invitation to stop: the CLI's own prompt tells Fable not to stop
# while work is owed, tells Opus/Sonnet/Haiku nothing of the kind, and this text came last.
# The name is historical (spec-040: a transport-neutral nudge); tests and bot.py import it.
DEFAULT_NUDGE = (
    f"You are working in Cardloop, a browser cockpit for coding agents. {OPERATOR_NAME} reads "
    "your replies in a chat pane that renders Markdown. Tool calls show there as collapsed "
    "one-line chips, so anything from a command's output they need to see has to be in your "
    "reply. The project CLAUDE.md and ~/CLAUDE.md are already loaded; the working rules for "
    f"this project are there.{_lang_sentence}\n\n"
    f"There is no dialog for answering a question mid-turn. {OPERATOR_NAME} may be watching or "
    "may be away, and a question in your reply is read only after the turn has ended, so ending "
    "a turn to ask leaves the work waiting. Make the routine judgment calls yourself and say "
    "which assumption you made. When a decision really is theirs, first finish everything that "
    "does not depend on it, then put the question at the end of that same reply. A step you "
    "have decided on is something to run, not to announce. The exception: when they are asking "
    "a question or thinking out loud rather than requesting a change, your assessment is the "
    "deliverable and the fix waits until they ask for it.\n\n"
    "Your final message is often the first thing they read after being away. Open with what "
    "happened or what you found, then what is left and anything you need from them, in full "
    "sentences that do not lean on labels you coined while working. Report outcomes as they "
    "are: a failing test with its output, a skipped step as skipped.\n\n"
    "To offer a small set of mutually exclusive choices (2–6), you may end a message with a "
    "fenced ```options block, one choice per line; the chat renders it as buttons."
)

# Appended only when the project's memory mode is "project" (agents_config.memory): the CLI's
# native auto-memory is off there and ./.claude-ops/memory/ is the project's one brain. In the
# default "auto" mode the CLI's own Memory section governs, and naming a second store next to
# it gave the model two places to write.
MEMORY_PROMPT = (
    "Decisions, pitfalls and rejected approaches worth keeping across sessions go in "
    "`.claude-ops/memory/`, one note per file (the project CLAUDE.md describes the format)."
)

# One contract for every sub-agent, whatever its type — the roster roles, the CLI's built-in
# general-purpose/Explore agents, and agents a sub-agent starts. Delivered by the CLI itself
# (--append-subagent-system-prompt; forks excluded, they share the parent's context), so role
# files hold only what is specific to the role.
#
# It replaces two lines every role prompt used to end with: "FINAL ANSWER = path + at most 5
# lines" and "PROGRESS ON DISK — every ~15 tool calls". The cap made the orchestrator act on
# five lines (and cut the reviewers' VERDICT line it also demanded); the cadence was choreography
# for a problem that has a reason — a run can be cut off — which is what the text now states.
SUBAGENT_CONTRACT = (
    "You were started by another agent, and your final message is the only part of your work it "
    "will see. Make that message complete enough to act on without redoing your work: the "
    "conclusion first, then each finding with the evidence behind it (file:line, the command and "
    "what it printed), what you checked and what you could not, and anything left open. Keep "
    "bulky raw material (long logs, full listings, large diffs) in a file under "
    "/tmp/cardloop-scratch/ and give its path instead of pasting it.\n\n"
    "On a long task, write what you have established to a file under /tmp/cardloop-scratch/ as "
    "you go (create the directory if needed; for a read-only role it is the one place you may "
    "write). A run can be cut off by a turn limit or a restart, and notes already on disk are "
    "what survives; if that happens, name the file."
)

# spec-038: appended to system_prompt when the cockpit media plumbing is active (COPS_MEDIA_DIR
# set — true for cockpit chat + card runs). The whole inline-image mechanism (cockpit-img helper,
# /media route, lightbox) shipped, but the agent was never TOLD it exists — so agents fall back to
# Telegram or paste a raw path/link (neither renders in the chat). This is the missing wire.
IMAGES_PROMPT = (
    f"To show {OPERATOR_NAME} an image, screenshot or video INSIDE the cockpit chat, run the helper "
    "`cockpit-img <path> [caption]` and paste the single `![…](…)` line it prints verbatim into your "
    "reply — the cockpit renders it inline (tap to zoom full-screen). For an image the operator "
    "already uploaded (it appears in the conversation as an `attached file: <path>` line), you may "
    "instead echo that exact `attached file: <path>` line on its own line. Do NOT deliver images via "
    "Telegram or by pasting a bare filesystem path or URL — those do not render here."
)

# Companion to IMAGES_PROMPT (same COPS_MEDIA_DIR gating): surface an arbitrary downloadable
# file (pdf, zip, csv, …) inline in the cockpit chat. cockpit-file copies the file into the
# chat-media dir and prints one "attached file: <url>" line the client renders as a download card.
FILES_PROMPT = (
    f"To send {OPERATOR_NAME} a downloadable FILE of any format (pdf, zip, csv, docx, json, "
    "audio, …) INSIDE the cockpit chat, run the helper `cockpit-file <path>` and paste the single "
    "`attached file: …` line it prints verbatim into your reply — the cockpit renders it as a "
    "download card the operator can save to their computer or phone. Use this for any file you "
    "want to hand over, instead of Telegram or pasting a bare filesystem path."
)

# docs/internal/sdk-feature-audit/02-subagent-output.md: a sub-agent's full final text becomes
# the tool_result of the parent's Agent tool_use, and every later turn in that chat re-sends the
# whole transcript — a long report (detailed findings, multi-file audit, log dump) is paid again
# on every subsequent turn, not just once. Same COPS_MEDIA_DIR gate as FILES_PROMPT above.
# Rides with SUBAGENT_CONTRACT (same channel) when the media plumbing is live.
SUBAGENT_FILES_PROMPT = (
    "To hand your report file to the operator as a download in the cockpit, run "
    "`cockpit-file <path>` on it and put the `attached file: …` line it prints into your final "
    "answer next to the path."
)

# AskUserQuestion = interactive prompt (no reply in TG -> agent hangs or decides on its own).
# EnterPlanMode = the model self-invoking plan mode mid-turn: a turn that did not START in
# plan mode has no can_use_tool wired, so a later ExitPlanMode would hang unanswered. Plan
# mode is operator-initiated only (spec-080). Live smoke showed the tool is absent from SDK
# sessions anyway — this is a belt against future CLI versions exposing it.
DISALLOWED_TOOLS = ["AskUserQuestion", "EnterPlanMode"]

# spec-060: optional "second opinion" MCP tool, built once at import. Fronts two backends
# — Antigravity (agy) and Azure AI Foundry (grok/deepseek/gpt5). None when SECOND_OPINION=0
# or NO backend is available — then no tool is exposed and the engine behaves exactly as
# before. Building it invokes nothing.
_ANTIGRAVITY_MCP = build_antigravity_server()
if _ANTIGRAVITY_MCP:
    from second_opinion import _resolve_agy as _so_agy, _azure_configured as _so_azure
    _backends = [b for b, on in (("agy", _so_agy()), ("azure", _so_azure())) if on]
    print(f"[second_opinion] MCP tool enabled (backends: {', '.join(_backends) or 'none'})")

# Options for an internal, tool-less helper call (board reconciler, handoff summary, session
# title). An empty `allowed_tools` is dropped by the SDK and grants the full default toolset;
# this pair is what actually yields zero tools. webapp.py and tools/daily-journal.py inline the
# same pair (neither imports engine).
HELPER_NO_TOOLS: dict = {"tools": [], "extra_args": {"strict-mcp-config": None}}

# spec-034 L1: the board paragraph of the system prompt, appended when the project has a
# TASKS.md. Only the stable part lives here. The open cards used to follow it in the system
# prompt, labelled "the live state" — but the system prompt is recorded on a session's first
# request, so that list was frozen for the life of the session. The cards now arrive with the
# turn (see _board_turn_context).
BOARD_PROTOCOL = (
    "\n## Board protocol (this project has a kanban board)\n"
    "The board lives in TASKS.md, and the cockpit updates it after each turn from what your "
    "reply says was done and what is left — so state both plainly, and leave TASKS.md alone "
    "unless you are asked to edit it. The open cards arrive with the conversation as context: "
    "they are the backlog, not instructions for the current turn.\n"
)

TOPICS_F = DATA / "topics.json"      # LAYER 1: thread -> project binding (persistent)
SESSIONS_F = DATA / "sessions.json"  # LAYER 2: thread -> session_id (cleared by /reset)
HANDOFF_F = DATA / "handoff.json"    # spec-042: pending handoff summaries (survive restarts)
USAGE_LEDGER_F = DATA / "usage_ledger.jsonl"  # cost ledger: one JSON row per completed turn (append-only)


def _norm(s: str) -> str:
    return "".join(c for c in s.lower() if c.isalnum())


def _home_sub(*parts: str) -> str:
    """Returns a string path relative to $HOME (dynamic, no hardcoded /home/<user>)."""
    return str(Path.home().joinpath(*parts))


def _load_registry_json() -> dict:
    """Loads data/registry.json (gitignored) if present.
    Format: {"alias": "relative-from-HOME"} — paths relative to $HOME.
    Returns {} if the file is missing or malformed."""
    reg_f = HERE / "data" / "registry.json"
    if not reg_f.exists():
        return {}
    try:
        raw = json.loads(reg_f.read_text())
        return {k: _home_sub(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}
    except Exception:
        return {}


# project registry: normalized_alias -> cwd. Covers topic names and folder basenames.
# Operator's real aliases live in gitignored data/registry.json
# (template: registry.example.json). Auto-scan of $HOME adds folder basenames.
_REG_RAW: dict = _load_registry_json()
# Functional alias (NOT personal): the "general" project → default cwd.
# DEFAULT_CWD is parameterised via env, so it stays in code rather than registry.json.
_REG_RAW.setdefault("general", DEFAULT_CWD)


def build_registry() -> dict:
    reg = dict(_REG_RAW)
    base = Path.home()  # dynamic, no hardcoded /home/<user>
    for d in sorted(base.iterdir()):
        if d.is_dir() and ((d / ".git").exists() or (d / "CLAUDE.md").exists()):
            reg.setdefault(_norm(d.name), str(d))
    return reg


REGISTRY = build_registry()


def resolve_project(name: str):
    """name -> (display, cwd) or None. Accepts alias, basename, or absolute path."""
    name = name.strip()
    if name.startswith("/") and Path(name).is_dir():
        return Path(name).name, name
    cwd = REGISTRY.get(_norm(name))
    if cwd and Path(cwd).is_dir():
        return Path(cwd).name, cwd
    return None


# ─────────────────────────── session-key constructor ───────────────────────────
def key_of(cwd: str) -> str:
    """Canonical session-key constructor: project slug derived from cwd.

    Phase 0 (spec-040): all new session keys go through here so the format is defined
    in one place. Designed for future multi-user extension — the signature stays
    ``key_of(cwd)`` and an optional ``user_id`` parameter can be added later to
    produce ``{user_id}:{slug}`` keys without touching every call site.

    Defined early (before state loading) because _migrate_session_keys calls it at
    module load time.
    """
    return Path(cwd.rstrip("/")).name


# ─────────────────────────── state ───────────────────────────
def _read(f, default):
    try:
        return json.loads(f.read_text())
    except Exception:
        return default


def _migrate_session_keys(
    topics_data: dict,
    sessions_data: dict,
) -> "tuple[dict, dict, int]":
    """spec-040 Phase 0: rename legacy ``chat:thread`` keys to slug-based keys.

    Rules:
    - Only keys whose format is ``<digits>:<digits-or-zero>`` (TG chat:thread) are
      migrated; ``free-*`` and ``glasses:*`` keys and any already-slug keys are left
      untouched (idempotent).
    - The slug is derived from the entry's ``cwd`` field via ``key_of(cwd)``.
    - Entries without a ``cwd`` are skipped with a warning (kept under old key).
    - Slug collisions (two TG keys mapping to the same slug) keep the FIRST entry
      encountered; the duplicate is skipped and a warning is printed.
    - Migrated topic entries get a ``"tg_key"`` field added — stores the original
      ``chat:thread`` string so that ``binding_for()`` can still route TG messages
      to the correct project after migration.  Removed in Phase D.
    - sessions_data values (session_id strings) are preserved verbatim so SDK resume
      keeps working.
    - Repeated calls are no-ops (keys no longer match the TG pattern after migration).

    Returns ``(new_topics, new_sessions, migrated_count)``.
    """
    import re as _re
    _tg_key_pat = _re.compile(r"^-?\d+:\d+$")

    new_topics: dict = {}
    new_sessions: dict = {}
    migrated = 0

    # --- topics ---
    for k, v in topics_data.items():
        if not _tg_key_pat.match(k):
            # Already neutral key (slug / free-* / glasses:* / etc.) — keep as-is.
            if k in new_topics:
                print(f"[migrate] WARNING: duplicate neutral key {k!r} in topics — keeping first")
            else:
                new_topics[k] = v
            continue

        cwd = v.get("cwd", "")
        if not cwd:
            print(f"[migrate] WARNING: topics key {k!r} has no cwd — skipping")
            new_topics[k] = v  # keep under old key rather than lose the entry
            continue

        slug = key_of(cwd)
        if slug in new_topics:
            print(f"[migrate] WARNING: slug collision {slug!r} "
                  f"(from {k!r} cwd={cwd!r}) — keeping existing entry, skipping duplicate")
            continue

        # Store original TG key in the value so binding_for() can reverse-lookup after
        # migration.  This field is removed in Phase D when TG is fully deleted.
        entry = dict(v)
        entry["tg_key"] = k
        new_topics[slug] = entry
        migrated += 1

    # --- sessions ---
    # Build a reverse map: old TG key -> slug (from topics migration above).
    old_to_slug: dict[str, str] = {}
    for k, v in topics_data.items():
        if _tg_key_pat.match(k):
            cwd = v.get("cwd", "")
            if cwd:
                old_to_slug[k] = key_of(cwd)

    for k, session_id in sessions_data.items():
        if not _tg_key_pat.match(k):
            new_sessions[k] = session_id
            continue

        slug = old_to_slug.get(k)
        if slug is None:
            # Session key has no matching topic — keep under old key to preserve session_id.
            print(f"[migrate] WARNING: sessions key {k!r} has no matching topic entry — "
                  f"keeping under old key")
            new_sessions[k] = session_id
            continue

        if slug in new_sessions:
            print(f"[migrate] WARNING: slug collision {slug!r} in sessions — keeping existing")
            continue

        new_sessions[slug] = session_id

    return new_topics, new_sessions, migrated


def _run_startup_migration() -> None:
    """spec-040 Phase 0: run session-key migration exactly once at service startup.

    Called from _amain() before building ctx or starting any server.
    Must NOT be called at import time — doing so would mutate data/*.json as a side-effect
    of ``import bot`` in tests, corrupting production data files.

    Mutates the module-level dicts in-place so all importers that hold references
    to the same objects (via ``from engine import topics``) see the updated state.
    """
    new_t, new_s, n = _migrate_session_keys(topics, sessions)
    if n:
        topics.clear()
        topics.update(new_t)
        sessions.clear()
        sessions.update(new_s)
        TOPICS_F.write_text(json.dumps(topics, ensure_ascii=False, indent=2))
        SESSIONS_F.write_text(json.dumps(sessions, ensure_ascii=False, indent=2))
        print(f"[migrate] Phase 0: migrated {n} session key(s) to slug format")


topics = _read(TOPICS_F, {})       # slug -> {project, cwd, model}
sessions = _read(SESSIONS_F, {})   # slug -> session_id
# NOTE: migration of legacy chat:thread keys is NOT done here (import-time side-effect).
# It runs in _run_startup_migration(), called from _amain() before serving requests.
costs = {}                         # session_key -> last cost usd
running = {}                       # session_key -> ClaudeSDKClient (for /stop)
rate_limits = {}                   # rate_limit_type -> {status, resets_at, utilization, ts} (passive)


def _rate_limit_event(info) -> dict:
    """SDK RateLimitInfo → the engine's `rate_limit` event. `windows` is the CLI's
    `unifiedWindows`: every window the plan's inference headers carry ({five_hour, seven_day}
    on Pro/Max, {seven_day} on Ultra), each with its utilization — the plan-agnostic part,
    and it arrives with every turn, so it does not depend on the 429-prone usage endpoint."""
    raw = getattr(info, "raw", None) or {}
    windows = raw.get("unifiedWindows")
    return {
        "type": "rate_limit",
        "rate_limit_type": info.rate_limit_type,
        "status": info.status,
        "resets_at": info.resets_at,
        "utilization": info.utilization,
        "windows": windows if isinstance(windows, dict) else None,
    }


def _note_limit(client, info) -> None:
    """Remember the usage window the CLI last reported. It reports a change only, so a second refusal
    in the same window comes without one."""
    with contextlib.suppress(AttributeError, TypeError):
        client._cardloop_limit = info


def _limit_facts(client, msg, account: str) -> dict:
    """What a result says about the usage limit: nothing, unless the limit is what ended it. Then the
    subscription it is spent on and, if the CLI has said so, which window it is and when it resets."""
    if getattr(msg, "api_error_status", None) != 429:
        return {}
    info = getattr(client, "_cardloop_limit", None)
    window = ({"limit_resets_at": info.resets_at, "limit_type": info.rate_limit_type}
              if getattr(info, "status", None) == "rejected" else {})
    return {"limit_account": account or _accounts.MAIN_ID, **window}


# ── Spec-028 Phase 2: live-client registry ────────────────────────────────────────────────────
# Only populated when PERSISTENT_CLIENT=1; empty (and dormant) otherwise.

@dataclasses.dataclass
class _LiveEntry:
    """Holds a connected ClaudeSDKClient that survives across turns."""
    client: object              # ClaudeSDKClient
    fingerprint: str            # hash of immutable opts fields; mismatch → evict+recreate
    last_used: float            # time.monotonic() timestamp of the last turn start
    idle_task: object           # asyncio.Task for TTL-based eviction; None until scheduled
    session_key: str            # key in running / _live_clients
    # spec-071: asyncio.Task consuming the SDK stream while no engine turn is active.
    # None until started; paused (cancelled) for the duration of each turn.
    drain_task: object = None
    # Set by the drain when the CLI process died between turns; see _live_client_gone.
    gone: str = ""
    # The subscription this CLI was launched on ("" = main). A login from the cockpit
    # evicts the idle clients of that account so the next turn starts on the new tokens.
    account: str = ""
    # The inference backend this CLI talks to ("" = Claude). The between-turns drain needs it
    # for the one thing it decides by backend: whether a thinking block is a progress note.
    backend: str = ""
    # The chat whose turn last ran on this client ("" = not said). A client is one conversation:
    # see _other_conversation.
    chat_id: str = ""
    # The permission mode it was connected in, and with it the approval gate it carries: "plan" or
    # "default" (ask). "" once it is no good for a plan turn (_retire_plan_client).
    gate: str = ""
    # When this CLI was connected (wall clock): a background task older than that ran elsewhere.
    connected_at: float = dataclasses.field(default_factory=time.time)
    # The CLI starts turns of its own: a finished background task or a monitor's event wakes the
    # model. `own_turn` marks one from its request to its result (kept by the between-turns drain,
    # the stream's only reader then), `turn_due` is the deadline for one to begin after a task
    # ended, `last_message` the stream's last sign of life (both monotonic).
    own_turn: bool = False
    turn_due: float = 0.0
    last_message: float = 0.0
    # A task has ended and no request has told the model yet: when this turn is over the CLI starts
    # one on it, however long ago that was.
    unheard: bool = False

    def on_own_turn(self, due: bool = True) -> bool:
        """The CLI is on a turn it started itself or, with `due`, about to start one for a task that
        has just ended. Closing the client now would lose the model's answer."""
        now = time.monotonic()
        if self.own_turn:
            return now - self.last_message < OWN_TURN_SILENT_SEC
        return due and now < self.turn_due

    def expect_turn(self) -> None:
        """Something that wakes the model has just reached the CLI."""
        self.turn_due = time.monotonic() + OWN_TURN_DUE_SEC


# Measured on CLI 2.1.358: ~30 ms after the notification of a finished task come `init` and a
# `requesting` status, the first assistant message only when the model has thought. The silence bound
# frees a client whose turn died without a result; a healthy one is never quiet for longer than a
# single tool call.
OWN_TURN_DUE_SEC = 10.0
OWN_TURN_SILENT_SEC = float(os.getenv("BG_RUN_STALE_SEC", "1800"))


def _note_task_end(entry: "_LiveEntry | None", delta: "dict | None") -> None:
    """A finished task wakes the model, a stopped one does not. A running turn takes it in with its
    next request; without one the CLI starts a turn on it when this one is over, or right now."""
    if entry is not None and delta and delta.get("status") != "stopped":
        entry.unheard = True


def _asks_model(msg) -> bool:
    """The main conversation sends a request: whatever was waiting to be told is in it."""
    return (isinstance(msg, SystemMessage) and getattr(msg, "subtype", None) == "status"
            and isinstance(msg.data, dict) and msg.data.get("status") == "requesting"
            and not _of_subagent(msg))

_live_clients: "dict[str, _LiveEntry]" = {}  # session_key -> _LiveEntry


def _live_client_gone(entry: "_LiveEntry") -> "str | None":
    """Why this entry's CLI can no longer take a turn, or None when it can (or we cannot tell).

    A CLI killed while idle (a sibling agent's `pkill -f` matching its `--resume <id>` argv, an
    OOM kill) stays registered; the next prompt is then written into a dead pipe and the
    operator gets "Cannot write to terminated process (exit code: 143)" with the message lost
    (gov-contracts, 2026-10-20). The exit code is read where the SDK itself reads it before a
    write; anything but an int (SDK internals renamed, a test double) counts as alive."""
    if entry.gone:
        return entry.gone
    try:
        code = entry.client._transport._process.returncode
    except Exception:
        return None
    if isinstance(code, int) and not isinstance(code, bool):
        return f"CLI process exited (code {code})"
    return None


# Spec-021 Phase 4 / spec-042: one-shot handoff summaries pending injection into the next turn after rotation.
# {session_key: summary_text}. Cleared immediately after injection so it fires exactly once.
# spec-042: persisted to HANDOFF_F (data/handoff.json) so summaries survive service restarts.
pending_handoff: "dict[str, str]" = _read(HANDOFF_F, {})
# Context early-warn: tracks session keys that have already received the CONTEXT_WARN_AT alert.
# Cleared on /reset so a fresh session can warn again.
context_warned: "set[str]" = set()


def save_topics():
    TOPICS_F.write_text(json.dumps(topics, ensure_ascii=False, indent=2))


def save_sessions():
    SESSIONS_F.write_text(json.dumps(sessions, ensure_ascii=False, indent=2))


def save_handoff():
    """Persist pending_handoff to disk (spec-042). Called after rotation stores or injection pops an entry."""
    HANDOFF_F.write_text(json.dumps(pending_handoff, ensure_ascii=False, indent=2))


def append_usage_ledger(record: dict) -> None:
    """Append one per-turn usage row to the on-disk cost ledger (JSONL, append-only).

    Turns the per-turn cost/token facts the SDK already gives us (which until now lived only
    in RAM and vanished on restart) into durable history, so "Cardloop vs CLI / ultracode share"
    becomes a query instead of a feeling.  One write() of a <4 KB line under O_APPEND is atomic
    on POSIX, and the async loop is single-threaded, so concurrent turns can't interleave a line.
    Best-effort: any failure is swallowed so the ledger can NEVER break a turn."""
    try:
        with USAGE_LEDGER_F.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as exc:
        print(f"[ledger] append failed (non-blocking): {exc!r}")


def short(cmd: str, limit=90) -> str:
    cmd = " ".join(cmd.split())
    return cmd if len(cmd) <= limit else cmd[:limit] + "…"


def _pick_served_model(model_usage: "dict | None", requested: "str | None") -> "str | None":
    """Which model did THIS turn actually run on, out of a multi-model `model_usage` map?

    Since bundled CLI 2.1.252 one turn bills more than one model: the requested alias plus
    helper traffic (auto-mode tool classification) billed to Haiku — and the helper lands FIRST
    in the map. Reading `next(iter(...))` therefore names Haiku for every turn; that exact bug
    produced a false alias MISMATCH on 2026-08-31. Same rule as
    tools/verify_model_aliases.py::_pick_family_model: prefer the requested family, else the
    heaviest entry, which is the honest answer when the turn genuinely ran something else.

    Returns None when there is nothing to read (older CLI, or a turn that died before any
    model call) — callers fall back to the init-message `served_model`."""
    # isinstance, not truthiness: a non-dict (an older SDK's Any, a test double) is "no data",
    # and max() over it would explode inside the turn.
    if not isinstance(model_usage, dict) or not model_usage:
        return None
    family = (requested or "").replace("claude-", "").split("-")[0]
    if family:
        same_family = [k for k in model_usage if str(k).startswith(f"claude-{family}")]
        if same_family:
            return same_family[0]
    return max(model_usage, key=lambda k: (model_usage.get(k) or {}).get("outputTokens") or 0)


def _abort_reason_for(exc: BaseException, hint: "str | None") -> "tuple[str, str | None, list | None]":
    """Name the abort cause, preferring the CLI's verdict only where the CLI has one.

    Precedence here is mechanical, not stylistic. A buffer overflow is OUR reader giving up on an
    oversized message, so no result frame exists for the CLI to have reported — our hint wins.
    A SIGTERM (handled by its own branch before this is called) is the same story. Everything
    else that surfaces as a ResultError carries the CLI's own `terminal_reason` ("max_turns",
    "api_error", ...), which is strictly more specific than the flat "sdk_error" we used to
    write for the whole catch-all bucket.

    Returns (reason, sdk_subtype, sdk_errors)."""
    if hint:
        return "buffer_overflow", None, None
    if isinstance(exc, ResultError):
        return (getattr(exc, "terminal_reason", None) or "sdk_error",
                getattr(exc, "subtype", None), getattr(exc, "errors", None))
    return "sdk_error", None, None


def _record_turn_abort(session_key: str, reason: str, detail: str = "",
                       sdk_subtype: "str | None" = None,
                       sdk_errors: "list | None" = None) -> None:
    """Root-fix B2: write the TRUE abort cause to the timeline at the moment it happens.

    The CLI stamps an ambiguous "[Request interrupted by user]" into the transcript on
    forced terminations; downstream digest builders used to grep that string and blame the
    operator for infra aborts. Cardloop always knows the real cause — record it. Never raises."""
    try:
        if _timeline_append_cb:
            _row = {"kind": "turn_aborted", "reason": reason, "detail": detail[:300]}
            if sdk_subtype:
                _row["sdk_subtype"] = sdk_subtype
            if sdk_errors:
                _row["sdk_errors"] = sdk_errors[:5]
            _timeline_append_cb(session_key, _row)
    except Exception:
        pass


def _buffer_overflow_hint(exc: BaseException) -> "str | None":
    """Recognize the SDK reader's per-message buffer overflow and name the likely cause.

    Returns an operator-actionable hint string, or None if the error is unrelated.
    The raw SDK message already states the byte limit; this adds the "what to do about it".
    """
    if "exceeded maximum buffer size" in str(exc):
        return (f"SDK message exceeded SDK_MAX_BUFFER_BYTES ({SDK_MAX_BUFFER_BYTES} bytes) — "
                "likely inline media in a tool result; raise SDK_MAX_BUFFER_BYTES or avoid "
                "reading large binary/base64 payloads inline")
    return None


def _rewind_refused_hint(exc: BaseException) -> "str | None":
    """Recognize the SDK's connect-time refusal of a truncating resume and name the cause.

    docs/internal/sdk-feature-audit/04-session-rewind.md §1: `resume_drops_turn` validation
    refuses to load a session whenever the range between `resume_session_at` and the next
    turn contains anything the caller didn't declare (e.g. a queued message or task
    notification the session absorbed mid-turn) — the CLI's own message contains the literal
    substring matched below. Per the SDK docstring this is deterministic: never retry the
    same resume_at/drops_turn pair, only re-resolve the split point (or fall back to a plain
    resume with no truncation).
    """
    if "Resume rejected by --resume-drops-turn:" in str(exc):
        return ("rewind refused — the discarded range was not a clean single turn "
                "(a queued message or background task notification landed in it); "
                "pick a different message to rewind to, or use /reset instead")
    return None


# ─────────────────────────── audit ───────────────────────────
AUDIT_DIR = DATA / "audit"
# STALL_SECONDS / MAX_SECONDS removed (root-fix C): the stall interrupt was deleted in
# spec-039 and the "absolute turn ceiling" never had an enforcement site — an unenforced
# bound with a live settings slider is worse than none. The real bounds are
# LIVE_CLIENT_MAX_PIN_SEC (persistent clients) and the silence limits of _whole_run (cards).

# ── Spec-028: persistent (long-lived) client feature flag ─────────────────────────────────────
# PERSISTENT_CLIENT=0 (default OFF) → behaviour is byte-identical to pre-028; all existing tests pass.
# PERSISTENT_CLIENT=1 → run_engine reuses the same ClaudeSDKClient across turns for non-ephemeral
# sessions (chat / deferred), skipping per-turn connect/disconnect overhead.
PERSISTENT_CLIENT: bool = os.getenv("PERSISTENT_CLIENT", "0") == "1"
# Max idle seconds before an unused live client is evicted (disconnected) automatically.
LIVE_CLIENT_TTL_SEC: int = int(os.getenv("LIVE_CLIENT_TTL_SEC", "600"))
# Max number of concurrent live clients held in the registry; LRU eviction beyond this.
LIVE_CLIENT_MAX: int = int(os.getenv("LIVE_CLIENT_MAX", "10"))
# Memory headroom guard for the same registry. A live client is a whole CLI subprocess
# (~0.4-0.6 GB RSS each, more with sub-agents), so a count-based cap alone does not bound
# memory: on ops the cgroup hit MemoryMax twice (2026-08-26 13:43, 2026-08-27 09:11) with
# the registry legally under LIVE_CLIENT_MAX, the kernel OOM-killed a `claude` child, and
# systemd restarted the whole service mid-turn — which the operator sees as a frozen chat,
# a dead browser pane, or a sent message that never appears. Above this fraction of the
# cgroup's memory.max we LRU-evict idle clients BEFORE connecting another one.
# 0 disables the guard (also inert when the process is not in a memory-limited cgroup).
LIVE_CLIENT_MEM_GUARD: float = float(os.getenv("LIVE_CLIENT_MEM_GUARD", "0.75"))
# Per-message JSON buffer cap for the SDK's stdout reader. The SDK default is 1 MiB
# (subprocess_cli._DEFAULT_MAX_BUFFER_SIZE) — a single inline image or a large tool_result
# routinely exceeds that, and the reader then kills the whole subprocess mid-turn
# ("Fatal error in message reader: JSON message exceeded maximum buffer size").
# The buffer is transient and bounded per in-flight message per client (worst case
# LIVE_CLIENT_MAX × this value), so a generous cap is cheap.
SDK_MAX_BUFFER_BYTES: int = int(os.getenv("SDK_MAX_BUFFER_BYTES", str(32 * 1024 * 1024)))

# spec-085 Phase 3: sub-agent visibility. With the SDK's forward_subagent_text on, a
# sub-agent's finalized TextBlocks arrive as AssistantMessages tagged with the spawning
# Agent tool_use id — we surface them in the cockpit's subagent lane (subtype "text").
# The caps bound a wide fan-out: the lane is a live peek, not a full nested transcript
# (that still comes from the per-agent .jsonl on demand). FORWARD_SUBAGENT_TEXT=0 turns
# both the SDK option and the forwarding off.
FORWARD_SUBAGENT_TEXT: int = int(os.getenv("FORWARD_SUBAGENT_TEXT", "1"))
SUBAGENT_TEXT_MAX_CHARS: int = 2000   # per forwarded block
SUBAGENT_TEXT_MAX_BLOCKS: int = 50    # per sub-agent per turn


# Progress notes. On Opus 5.5, Sonnet 5.5 and Fable a note longer than a sentence or two that the
# model writes between tool calls ("found X, now checking Y") comes back as a `thinking` block,
# not a `text` block. The CLI asks for `thinking.display: "updates"`, under which a thinking
# block with text IS such a note and reasoning blocks stay empty. Reading only TextBlocks made
# the cockpit go quiet for the length of a long turn while the terminal kept narrating: in three
# days of Opus 5.5 transcripts, 233 notes against 246 text blocks. Opus 5.6 (2026-12-21) writes
# them as plain text blocks again, which need nothing from this path.
#
# Surfaced as ordinary `text` events flagged `note: True`, so every consumer that renders text
# shows them and every consumer that collects "the answer" can leave them out. Finalized blocks
# only — a note is a sentence or two, streaming it adds nothing. Not for a non-Claude backend
# (a local model's thinking block is its raw reasoning, not a note). PROGRESS_NOTES=0 turns it off.
PROGRESS_NOTES: bool = os.getenv("PROGRESS_NOTES", "1") not in ("0", "false", "False")


def _progress_note(blk) -> "str | None":
    """The text of a progress-update thinking block, or None for anything else (a text block,
    a tool call, a reasoning block returned empty)."""
    if not isinstance(blk, ThinkingBlock):
        return None
    text = (getattr(blk, "thinking", "") or "").strip()
    return text or None


# The CLI can serve a turn on another model than the one asked for, and says so in a system
# message: `model_fallback` (the primary failed — overloaded, server error, retired, no access)
# and `model_refusal_fallback` (a safety classifier declined and the request was re-run on the
# model the API recommends for that category; `scope: "session"` swaps the session's model from
# then on, `scope: "local"` covers one sub-agent's answer). Both used to end in the "unhandled
# subtype" log line, so a session-wide downgrade showed nowhere — twice in eleven days on one
# host. The init-message check below this in run_engine cannot see them: it compares the model
# a session STARTS on.
_FALLBACK_SUBTYPES = frozenset({"model_fallback", "model_refusal_fallback"})


def _model_fallback_event(msg, requested: "str | None") -> "dict | None":
    """A `model_info` engine event for a CLI model-fallback system message, or None when the
    message is something else or reports a return to the original model (`direction: revert`).
    Field names are the CLI's wire names (snake_case), read from the message's raw data."""
    if getattr(msg, "subtype", None) not in _FALLBACK_SUBTYPES:
        return None
    data = msg.data if isinstance(getattr(msg, "data", None), dict) else {}
    if data.get("direction") == "revert":
        return None
    served = data.get("fallback_model")
    if not served:
        return None
    reason = str(data.get("trigger") or ("refusal" if msg.subtype == "model_refusal_fallback" else "error"))
    if data.get("api_refusal_category"):
        reason += f": {data['api_refusal_category']}"
    scope = data.get("scope") or "session"
    if scope == "local":
        reason += ", one sub-agent answer"
    return {
        "type": "model_info",
        "requested": data.get("original_model") or requested,
        "served": served,
        "fallback": True,
        "reason": reason,
        "scope": scope,
    }


def _count(value) -> "int | None":
    """A token count or a duration off the wire: a non-negative int (bool is not one), else None."""
    return value if type(value) is int and value >= 0 else None


def _compact_event(msg) -> "dict | None":
    """A `compact` engine event for the CLI's `compact_boundary` system message, or None.

    The CLI sends it when it has replaced the conversation with a summary in the SAME session:
    its own auto-compaction (trigger `auto`, at the CLAUDE_CODE_AUTO_COMPACT_WINDOW threshold,
    possibly in the middle of a turn) or a `/compact` (trigger `manual`). Field names are the
    CLI's wire names (`compact_metadata.pre_tokens` / `post_tokens`).

    ⚠️ `post_tokens` here is the CLI's number: the summary without instructions, tools and memory.
    `_ContextState.compaction_done` replaces it with the real size (spec-102 M2)."""
    if getattr(msg, "subtype", None) != "compact_boundary":
        return None
    data = msg.data if isinstance(getattr(msg, "data", None), dict) else {}
    meta = data.get("compact_metadata") if isinstance(data.get("compact_metadata"), dict) else {}
    segment = meta.get("preserved_segment")
    anchor = segment.get("anchor_uuid") if isinstance(segment, dict) else None
    return {
        "type": "compact",
        "trigger": str(meta.get("trigger") or "auto"),
        "pre_tokens": _count(meta.get("pre_tokens")),
        "post_tokens": _count(meta.get("post_tokens")),
        "post_approx": True,
        "duration_ms": _count(meta.get("duration_ms")),
        "item_id": anchor if isinstance(anchor, str) and anchor else None,
    }


# ─────────────────────── spec-102: context size and compaction state ───────────────────────────

# `get_context_usage()` costs no model call and answers in under half a second (measured). The
# message loop waits for it, so it is always bounded and a failure only costs precision.
CONTEXT_USAGE_BOUNDARY_TIMEOUT_SEC: float = 3.0   # right after a compaction
CONTEXT_USAGE_LIMITS_TIMEOUT_SEC: float = 1.5     # once per live client, at its first result
SUBAGENT_CONTEXT_STEP: int = 1000                 # a sub-agent's size is re-sent past this change

_SUBAGENT_DATA_KEYS = ("parent_tool_use_id", "agent_id", "agentId", "subagent_type", "isSidechain")


def _prompt_size(usage: dict) -> int:
    """Size of the request one usage object describes (verified == get_context_usage total)."""
    return ((usage.get("input_tokens") or 0)
            + (usage.get("cache_read_input_tokens") or 0)
            + (usage.get("cache_creation_input_tokens") or 0))


def _of_subagent(msg) -> bool:
    """True for a system message about a sub-agent's own context, not this conversation's."""
    data = getattr(msg, "data", None)
    return isinstance(data, dict) and any(data.get(k) for k in _SUBAGENT_DATA_KEYS)


def _compaction_status(msg) -> "tuple[str | None, str | None]":
    """("compacting", None), ("failed", error) or (None, None) for a `status` system message.
    A successful compaction reports nothing here: its boundary message follows."""
    data = msg.data if isinstance(getattr(msg, "data", None), dict) else {}
    if data.get("status") == "compacting":
        return "compacting", None
    if data.get("compact_result") == "failed":
        return "failed", str(data.get("compact_error") or "") or None
    return None, None


def _env_context_window(env: dict) -> "int | None":
    """The window the service env configures, for a meter the CLI has not answered yet; None when
    nothing says (never a guess). CONTEXT_WINDOW wins; CLAUDE_CODE_AUTO_COMPACT_WINDOW is read the
    way the CLI reads it (k = 1,000, M = 1,000,000, raised to 100K, never past the model's 1M)."""
    def _value(name: str) -> str:
        return env.get(name) or os.environ.get(name) or ""

    explicit = _value("CONTEXT_WINDOW").strip()
    if explicit.isdigit() and int(explicit) > 0:
        return int(explicit)
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kKmM]?)\s*", _value("CLAUDE_CODE_AUTO_COMPACT_WINDOW"))
    if not m:
        return None
    n = int(float(m.group(1)) * {"": 1, "k": 1_000, "m": 1_000_000}[m.group(2).lower()])
    return min(max(n, 100_000), 1_000_000) if n > 0 else None


async def _context_usage(client, timeout: float) -> "dict | None":
    """{tokens, window, compact, fixed} from the CLI's own account of the context, or None when
    the client cannot say, raises, or takes longer than `timeout`."""
    ask = getattr(client, "get_context_usage", None)
    if ask is None:
        return None
    try:
        usage = await asyncio.wait_for(ask(), timeout)
        total = _count(usage.get("totalTokens")) if isinstance(usage, dict) else None
        if not total:
            return None
        messages = next((_count(c.get("tokens")) for c in usage.get("categories") or []
                         if isinstance(c, dict) and c.get("name") == "Messages"), None)
        return {
            "tokens": total,
            "window": _count(usage.get("maxTokens")) or None,
            "compact": (_count(usage.get("autoCompactThreshold")) or None
                        if usage.get("isAutoCompactEnabled", True) else None),
            # what compaction cannot remove: instructions, tools, memory
            "fixed": total - messages if messages is not None and total > messages else None,
        }
    except Exception as exc:
        print(f"[context] get_context_usage gave nothing: {exc!r}")
        return None


class _ContextState:
    """What is known about one Claude session's context. One per turn; it stays on the live client,
    so the between-turns drain and the next turn go on from it."""

    def __init__(self, *, model: "str | None" = None, local: bool = False,
                 window: "int | None" = None):
        self.model = model
        self.local = local
        self.tokens = 0                  # size of the last request; 0 = not measured
        self.approx = False
        # a local model's window is what its server runs it in, never what the CLI assumes
        self.window = window
        self.compact: "int | None" = None
        self.fixed: "int | None" = None
        self.limits_asked = False
        self.session_id: "str | None" = None
        self.compacting: "dict | None" = None   # the open compact_start, until its end is emitted
        self.stop_flag: list = [False]          # see _watch_interrupt

    def take_limits(self, facts: "dict | None") -> None:
        """Adopt the window, compaction point and fixed part that `facts` knows."""
        if not facts:
            return
        if not self.local:
            if facts.get("window"):
                self.window, self.compact = facts["window"], facts.get("compact")
        elif self.window and facts.get("compact") and facts["compact"] <= self.window:
            self.compact = facts["compact"]
        if facts.get("fixed") is not None:
            self.fixed = facts["fixed"]

    def fields(self) -> dict:
        """The ContextReading (spec-102 §4.1): 0 = no session yet, None = not measured."""
        tokens = self.tokens or (None if self.session_id else 0)
        return _context_meter.reading(
            "claude", tokens, self.window, compact=self.compact, local=self.local,
            fixed=self.fixed, approx=bool(self.approx and self.tokens))

    def event(self) -> dict:
        return {"type": "context", **self.fields()}

    def measured(self, tokens: "int | None") -> bool:
        """Take the size of a model request; True when the meter has to move."""
        if not tokens or (tokens == self.tokens and not self.approx):
            return False
        self.tokens, self.approx = tokens, False
        return True

    def compaction_started(self, trigger: str) -> "dict | None":
        if self.compacting is not None:
            return None
        self.stop_flag[0] = False
        self.compacting = {"trigger": trigger, "pre_tokens": self.tokens or None,
                           "started_at": time.time()}
        return {"type": "compact_start", **self.compacting}

    def compaction_failed(self, error: "str | None", cancelled: bool = False) -> "dict | None":
        """The `compact_failed` that closes an open compaction, or None when none is open."""
        if self.compacting is None:
            return None
        trigger, self.compacting = self.compacting["trigger"], None
        low = (error or "").lower()
        cancelled = bool(cancelled or self.stop_flag[0]
                         or any(word in low for word in ("abort", "cancel", "interrupt")))
        return {"type": "compact_failed", "trigger": trigger, "error": error,
                "cancelled": cancelled}

    def compaction_done(self, event: dict, usage: "dict | None") -> dict:
        """Finish a `_compact_event` with the real size: the CLI's own context account, else its
        `post_tokens` plus the fixed part last seen, marked as an estimate."""
        self.compacting = None
        self.take_limits(usage)
        if usage:
            self.tokens, self.approx = usage["tokens"], False
        else:
            post = event.get("post_tokens")
            self.tokens = post + (self.fixed or 0) if post is not None else 0
            self.approx = True
        return {**event, "post_tokens": self.tokens or None, "post_approx": self.approx}


def _load_context(data_dir, cwd: str, session_id: "str | None", model: "str | None",
                  local: bool) -> "tuple[int, bool, dict | None]":
    """(size, is an estimate, stored limits) known before a turn. Blocking IO.

    The size is the one a compaction starts from and a turn that measures nothing reports: the
    stored reading of the resumed session, else its transcript. A reading older than what the
    transcript last recorded (the session went on somewhere that stored nothing) does not count."""
    facts = _context_meter.limits_for(data_dir, "claude", session_id, model, local)
    if not session_id:
        return 0, False, facts
    record = _context_meter.recall(data_dir, "claude", session_id)
    stats = _transcript_stats.stats(_turn_marks.transcript_path(cwd, session_id))
    tokens, approx = stats["context_tokens"], stats["compacted_since_reply"]
    if record and record.get("tokens"):
        last_ms = (_transcript_stats._ts_ms(stats["compactions"][-1]["ts"])
                   if approx and stats["compactions"] else stats["last_turn_at_ms"])
        if not tokens or record["ts"] * 1000 >= (last_ms or 0):
            return record["tokens"], bool(record.get("approx")), facts
    if tokens and approx:
        tokens += (facts or {}).get("fixed") or 0
    return tokens, approx, facts


def _remember_compaction(data_dir, meter: "_ContextState", event: dict) -> None:
    """Store the size right after a compaction: no file of the CLI holds it, and early compaction
    counts the growth from it (`after_compact`). Only measured values are stored as limits; an
    estimate keeps the ones already known. Blocking IO, never raises."""
    measured = not event["post_approx"]
    _context_meter.remember(
        data_dir, "claude", meter.session_id, tokens=meter.tokens,
        window=meter.window if measured else None,
        compact=meter.compact if measured else None,
        fixed=meter.fixed if measured else None,
        approx=meter.approx, model=meter.model, local=meter.local,
        after_compact=meter.tokens if measured else None)


def _client_context(client) -> "_ContextState | None":
    state = getattr(client, "_cardloop_context", None)
    return state if isinstance(state, _ContextState) else None


def _watch_interrupt(client) -> list:
    """A one-item flag that turns True when somebody calls `client.interrupt()`: the Stop button
    calls it on the client itself, past the engine."""
    flag = getattr(client, "_cardloop_stop", None)
    if isinstance(flag, list):
        return flag
    flag = [False]
    original = getattr(client, "interrupt", None)
    if not inspect.ismethod(original):   # only the client's own method: nothing else is replaced
        return flag

    async def _interrupt(*args, **kwargs):
        flag[0] = True
        client._cardloop_interrupt = asked = asyncio.ensure_future(original(*args, **kwargs))
        return await asked

    with contextlib.suppress(AttributeError, TypeError):
        client.interrupt = _interrupt
        client._cardloop_stop = flag
    return flag


def _note_compaction(ctx: "dict | None", session_key: str, event: dict) -> None:
    """Tell the server a compaction finished (timeline row, warning re-arm). Never raises."""
    note = (ctx or {}).get("note_compaction")
    if note is None:
        return
    try:
        note(session_key, "claude", dict(event))
    except Exception as exc:
        print(f"[compact] {session_key}: note_compaction failed: {exc!r}")


def _subagent_text_events(msg, tool_to_task: dict, counts: dict,
                          notes: bool = True) -> "list[dict]":
    """spec-085 Phase 3: map a sub-agent AssistantMessage to subagent/text engine events.

    `tool_to_task` maps a spawning Agent tool_use id → task_id (filled from
    TaskStartedMessage.tool_use_id); text from an unmapped parent id is dropped (no row
    to attach it to). `counts` tracks forwarded blocks per task for the per-turn cap.
    Finalized blocks only, never stream deltas: text blocks and progress notes (see
    PROGRESS_NOTES) — a sub-agent's notes are the best live account of what it is doing.
    `notes=False` is for a non-Claude backend, as in the main lane. Notes are counted apart
    from text, so a chatty agent's notes cannot use up the cap its report needs."""
    if not FORWARD_SUBAGENT_TEXT or not isinstance(msg, AssistantMessage):
        return []
    task_id = tool_to_task.get(getattr(msg, "parent_tool_use_id", None))
    if not task_id:
        return []
    out: "list[dict]" = []
    for blk in msg.content:
        if isinstance(blk, TextBlock) and blk.text.strip():
            text, counter = blk.text.strip(), task_id
        else:
            text = _progress_note(blk) if (notes and PROGRESS_NOTES) else None
            counter = ("note", task_id)
        if not text:
            continue
        n = counts.get(counter, 0)
        if n >= SUBAGENT_TEXT_MAX_BLOCKS:
            continue
        counts[counter] = n + 1
        out.append({
            "type": "subagent", "subtype": "text", "task_id": task_id,
            "description": None, "status": None, "summary": None,
            "last_tool_name": None,
            "text": text[:SUBAGENT_TEXT_MAX_CHARS],
        })
    return out

# ─────────────── cross-session (peer/channel) message surfacing ───────────────
#
# Another Claude Code session — or an in-process peer — can write to THIS session, and the CLI
# replays that delivery as a user turn carrying `origin` (a TypedDict: kind, from, name,
# fromSession, body, …). Tool-result echoes never carry origin, so this cannot fire on ordinary
# traffic.
#
# Until now the message loop ignored UserMessage entirely: an incoming peer message was
# invisible while the turn ran and only surfaced AFTER the fact, when the history feed matched
# the raw envelope with a regex (webapp._CROSS_AGENT_MSG_RE). origin["body"] is the CLI's own
# decoded body, byte-exact with what the model saw — the SDK explicitly says to render that
# instead of re-parsing the envelope.
#
# The filter is a DENYLIST, not an allowlist: the SDK documents that newer CLIs may emit kinds
# it does not list yet and that anything unrecognized should be treated as "not human".
_PEER_ORIGIN_SKIP_KINDS = frozenset({
    "human",                # the operator's own turn
    "auto-continuation",    # the CLI continuing itself
    "task-notification",    # background-task notifications: already their own lane
    "observer-activity",    # activity pings, not a message
})
PEER_MESSAGE_MAX_CHARS: int = 8000


def _peer_message_event(msg) -> "dict | None":
    """Map a UserMessage carrying a non-human `origin` to a peer_message engine event."""
    origin = getattr(msg, "origin", None)
    if not isinstance(origin, dict):
        return None
    kind = origin.get("kind")
    if not kind or kind in _PEER_ORIGIN_SKIP_KINDS:
        return None
    text = (origin.get("body") or "").strip()
    if not text:
        content = getattr(msg, "content", None)
        if isinstance(content, str):
            text = content.strip()
        elif isinstance(content, list):
            text = "\n".join(b.text for b in content
                              if isinstance(b, TextBlock) and getattr(b, "text", "")).strip()
    if not text:
        return None
    return {
        "type": "peer_message",
        "kind": kind,
        # Sender-asserted per the SDK — fine for display and reply routing, never identity proof.
        "sender": (origin.get("name") or origin.get("from") or origin.get("server")
                   or "another session"),
        "from_session": origin.get("fromSession"),
        "text": text[:PEER_MESSAGE_MAX_CHARS],
    }

# A run that has the client to itself (a board card, or a chat without PERSISTENT_CLIENT) goes on
# until its background work is over (_whole_run). These bound the SILENCE it sits through: a
# sub-agent or workflow gets as long as a turn does, a background command or a monitor only this
# much, because a dev server somebody forgot to stop never ends.
CARD_LINGER_MAX_SEC: int = int(os.getenv("CARD_LINGER_MAX_SEC", "300"))
DEFERRING_TASK_TYPES = frozenset({"local_agent", "local_workflow"})
# Root-fix C: observability for the SDK's silent drops. Unknown SystemMessage subtypes are
# logged once per subtype per process (see _process_messages); SDK_DEBUG_UNKNOWN_MESSAGES=1
# additionally surfaces the SDK's own logger.debug line for messages parse_message drops
# entirely (e.g. Agent-Teams teammate/cross-session messages have no dataclass and return
# None) — the current blind zone for teammate traffic.
_UNKNOWN_SUBTYPES_SEEN: "set[str]" = set()
if os.getenv("SDK_DEBUG_UNKNOWN_MESSAGES", "0") == "1":
    import logging as _logging
    _logging.getLogger("claude_agent_sdk").setLevel(_logging.DEBUG)
# spec-073: SDK file checkpointing — lets the cockpit rewind files to any user-message
# checkpoint (POST /api/projects/{id}/rewind). Cheap (CLI shadows edited files only).
FILE_CHECKPOINTS: bool = os.getenv("FILE_CHECKPOINTS", "1") not in ("0", "false", "False")
_DESTRUCTIVE = ("git push", "push origin", "reset --hard", "rebase", "git clean", "--force",
                "rm -rf", "rm -r ", "rm -f", "drop table", "drop database", "delete from",
                "truncate", "coolify", "docker rm", "docker stop", "compose down",
                "systemctl restart", "systemctl stop")


def _is_destructive(cmd: str) -> bool:
    low = cmd.lower()
    return any(p in low for p in _DESTRUCTIVE)


# spec-098: every writer of the audit log and the forget purge (which rewrites a month file via
# tmp + rename) take this lock, so an append can never land on the inode a rewrite is replacing.
# All writers live in the cockpit process; a threading lock covers the loop and executor threads.
AUDIT_LOCK = threading.Lock()


# spec-098 run-id stamping: the run currently (or last) executing per session_key. A module dict, not
# a contextvar: hook callbacks of a persistent client and post-run_end sub-agent output run outside the
# run's task. Set at run start at every run site; never cleared at run end.
_CURRENT_RUN: dict[str, str] = {}


def set_current_run(session_key, run_id) -> None:
    """Remember `run_id` as the current run of `session_key` (until the next run start)."""
    if session_key and run_id:
        _CURRENT_RUN[str(session_key)] = str(run_id)


def clear_current_run(session_key) -> None:
    """Forget the current run id of `session_key` (spec-098: after its runs were forgotten)."""
    if session_key:
        _CURRENT_RUN.pop(str(session_key), None)


def current_run(session_key) -> "str | None":
    """The run id last set for `session_key`, or None when unknown."""
    if not session_key:
        return None
    return _CURRENT_RUN.get(str(session_key))


# Both audit line forms: `ts [Project] KIND: text` and `ts [Project] KIND run=<id>: text`.
AUDIT_LINE_RE = re.compile(r"^(\S+) \[(.*?)\] ([A-Z_]+)(?: run=(\S+))?: (.*)$")


def parse_audit_line(line: str):
    """-> (ts, project, kind, run_id|None, text) or None when the line is not an audit line."""
    m = AUDIT_LINE_RE.match(line.rstrip("\n"))
    return m.groups() if m else None


def audit(project: str, kind: str, text: str, session_key=None):
    """Appends to data/audit/audit-YYYY-MM.log — permanent trail of full-auto bot actions on prod.
    With a session_key whose run id is known the line carries `run=<id>` (spec-098)."""
    try:
        AUDIT_DIR.mkdir(exist_ok=True)
        ts = time.strftime("%Y-%m-%dT%H:%M:%S")
        rid = current_run(session_key)
        run_tok = f" run={rid}" if rid else ""
        with AUDIT_LOCK, open(AUDIT_DIR / f"audit-{time.strftime('%Y-%m')}.log", "a", encoding="utf-8") as f:
            f.write(f"{ts} [{project}] {kind}{run_tok}: {text}\n")
    except Exception:
        pass


# ─────────────────────────── webapp callback registry ─────────────────────────────────────────
# Injected at startup via _register_webapp_callbacks() to avoid circular import.
# None until webapp is initialised (tests / import-time calls are safe no-ops).
_timeline_append_cb = None
_bus_publish_cb = None
_monitor_update_cb = None
# spec-069 f9d60d: webapp predicate — True if a background Agent sub-agent for a session_key
# is still running. Eviction guards consult it so a live client is never SIGTERMed while its
# sub-agents work (RC#1 protected only the main turn; background sub-agents outlive it).
_has_live_subagents_cb = None
# spec-063 Stage 2a: webapp callback surfacing autonomous CLI turns (drain-observed) as
# first-class background runs. Signature: (session_key, phase: 'start'|'text'|'end', text?).
_bg_run_cb = None
# spec-089 §6: webapp snapshot — {monitor id: started ts} of this session's running stream-fed
# agent rows, so the between-turns drain can diff them against the CLI's own live task list.
_running_stream_agents_cb = None
_client_replaced_cb = None   # webapp: (session_key, chat left, chat asking) after such an eviction


def _register_webapp_callbacks(timeline_append, bus_publish, monitor_update=None,
                               has_live_subagents=None, bg_run_event=None,
                               create_pending_plan=None, resolve_plan=None,
                               pending_plan_id=None, create_pending_tool=None,
                               running_stream_agents=None, client_replaced=None):
    """Inject webapp callbacks so engine.py can publish events without importing webapp."""
    global _timeline_append_cb, _bus_publish_cb, _monitor_update_cb, _has_live_subagents_cb, \
        _bg_run_cb, _create_pending_plan_cb, _resolve_plan_cb, _pending_plan_id_cb, \
        _create_pending_tool_cb, _running_stream_agents_cb, _client_replaced_cb
    _timeline_append_cb = timeline_append
    _bus_publish_cb = bus_publish
    _monitor_update_cb = monitor_update
    _has_live_subagents_cb = has_live_subagents
    _bg_run_cb = bg_run_event
    _running_stream_agents_cb = running_stream_agents
    _client_replaced_cb = client_replaced
    _create_pending_plan_cb = create_pending_plan
    _resolve_plan_cb = resolve_plan
    _pending_plan_id_cb = pending_plan_id
    _create_pending_tool_cb = create_pending_tool


# ─────────────────────────── spec-080: cockpit plan mode ──────────────────────────────────────
# The plan-approval gate. A plan-mode turn connects with permission_mode="plan" (the CLI injects
# its native 5-phase plan workflow) and wires can_use_tool. ExitPlanMode arrives as a can_use_tool
# request; the webapp parks it as a pending plan card (Approve/Reject in the cockpit) and this
# side awaits the decision Future.
#
# ⚠️ permission_mode="plan" does not make a turn read-only (GitHub #40). The CLI runs what it knows
# to be harmless and asks can_use_tool about the rest, so an Allow there IS the write. And some
# calls reach nobody:
#   • Auto mode's safety check answers for the operator in plan mode by default, shell commands
#     above all. It judges safety, not "does this change anything": with a project file asking for
#     them it let `touch`, `cp` and `echo >>` through. _compose_settings turns it off for a plan turn.
#   • The CLI never asks about EnterWorktree, CronCreate, SendMessage, a note in the agent's
#     memory. _make_gate_hook sees every call, sub-agents' included.
# Hence: until the operator approves, a call runs only when it is known to change nothing. What is
# left are commands the operator's own Claude Code settings allow (permissions.allow).
#
# Post-approval there is NO permission-mode flip: set_permission_mode("bypassPermissions") is
# illegal unless the CLI was launched with --dangerously-skip-permissions, and launching plan
# WITH that flag disables plan-blocking entirely (both verified live, spec-080 Wave 0). After
# an Approve the gate callback simply rubber-stamps every subsequent tool call of the turn
# (verified working live). The NEXT turn reconnects into real bypassPermissions naturally via
# the fingerprint mismatch — one cold start per approved plan, accepted.
_create_pending_plan_cb = None   # webapp.create_pending_plan(ctx, sk, chat_id, text, path)
_resolve_plan_cb = None          # webapp.resolve_plan(ctx, plan_id, decision, feedback)
_pending_plan_id_cb = None       # webapp: session_key -> plan_id | None
# Dispatcher state (NOT captured in closures — a reused live client services later turns with
# the FIRST turn's closure, so per-turn data must be read from here at call time):
_plan_turn_chat: "dict[str, str | None]" = {}   # session_key -> chat_id of the current plan turn
_plan_gate_approved: "dict[str, bool]" = {}     # session_key -> True after Approve (turn-scoped)
_plan_write_paths: "dict[str, str]" = {}        # session_key -> last observed ~/.claude/plans Write


def _retire_plan_client(ctx: "dict | None", session_key: str) -> None:
    """The next plan turn connects a client of its own (the fingerprint of this one no longer matches).
    After a yes to ExitPlanMode the CLI is out of plan mode for good: there would be no plan and nothing
    to approve. And a normal message can run on a plan's client, held by its agents: what it starts there
    must not lose its rights halfway."""
    entry = (ctx or {}).get("live_clients", _live_clients).get(session_key)
    if entry is not None and entry.gate == "plan":
        entry.fingerprint += ":plan-over"
        entry.gate = ""


def _make_plan_gate_cb(session_key: str, ctx: "dict | None"):
    """can_use_tool callback for plan-mode turns. Reads all per-turn state from module dicts
    at CALL time (dispatcher pattern) so a stale closure on a reused client stays correct."""

    def _yes() -> PermissionResultAllow:
        _retire_plan_client(ctx, session_key)
        return PermissionResultAllow()

    async def _plan_gate_cb(tool_name, tool_input, tp_ctx):
        try:
            if tool_name != "ExitPlanMode":
                if not _plan_gate_open(session_key) and await _plan_refuses(
                        ctx, session_key, tool_name, tool_input, asked=True):
                    print(f"[plan-gate] {session_key}: {tool_name} refused, the plan is not approved")
                    return PermissionResultDeny(message=_plan_refusal(tool_name))
                return PermissionResultAllow()
            if _plan_gate_open(session_key):
                return _yes()
            _input = tool_input or {}
            plan_text = _input.get("plan") or ""
            plan_file = _input.get("planFilePath") or _plan_write_paths.get(session_key)
            if not plan_text and plan_file:
                try:
                    plan_text = Path(plan_file).read_text()[:200_000]
                except Exception:
                    pass
            if _create_pending_plan_cb is None:
                # No cockpit wired (unit tests / standalone) — approve so the engine stays usable.
                _plan_gate_approved[session_key] = True
                return _yes()
            plan_id, fut = _create_pending_plan_cb(
                ctx, session_key, _plan_turn_chat.get(session_key), plan_text, plan_file)
            print(f"[plan-gate] {session_key}: plan {plan_id} awaiting operator decision")
            try:
                decision = await fut
            except asyncio.CancelledError:
                # /stop or client teardown while awaiting — mark the record, re-raise.
                try:
                    if _resolve_plan_cb is not None:
                        _resolve_plan_cb(None, plan_id, "cancelled",
                                         "turn was interrupted while awaiting approval")
                finally:
                    raise
            if (decision or {}).get("decision") == "approve":
                _plan_gate_approved[session_key] = True
                print(f"[plan-gate] {session_key}: plan {plan_id} APPROVED — executing in-turn")
                return _yes()
            feedback = (decision or {}).get("feedback") or ""
            print(f"[plan-gate] {session_key}: plan {plan_id} REJECTED — model will revise")
            return PermissionResultDeny(
                message=feedback or "Plan needs revision — reconsider and call ExitPlanMode again.")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The gate must never wedge a turn on an internal error — deny with the reason so
            # the model can surface it instead of hanging.
            print(f"[plan-gate] {session_key}: gate error {exc!r} — denying ExitPlanMode")
            return PermissionResultDeny(message=f"plan gate internal error: {exc}")

    return _plan_gate_cb


# ─────────────────────────── spec-082 A: ask mode (per-tool approval) ─────────────────────────
# A third turn mode next to normal / plan. The turn connects with permission_mode="default"
# and a can_use_tool gate: every non-read-only tool call parks a decision in the cockpit and
# the turn waits for the operator's Allow / Always-allow / Deny — answerable from a phone.
#
# ⚠️ "default", NOT "bypassPermissions": under bypass the SDK SHADOWS can_use_tool entirely
# (it emits CanUseToolShadowedWarning) and every tool would run ungated with no error at all.
# permission_mode is part of the live-client fingerprint, so flipping the toggle reconnects
# the client with the gate correctly bound — the same path plan mode uses.
#
# Verified live against the real SDK/CLI (not just unit tests):
#   • Write under "default" → the gate IS consulted, even with the operator's own
#     ~/.claude/settings.json setting {"permissions":{"defaultMode":"bypassPermissions"}} —
#     the --permission-mode flag outranks the settings file, no inline --settings needed.
#   • Bash `echo …` under "default" → the gate is NOT consulted: the CLI auto-approves
#     commands it classifies as harmless BEFORE can_use_tool. So ask mode gates mutations,
#     not literally every tool call — do not "fix" that by claiming full coverage in the UI.
# Other residual surface: whole-tool `allow` rules in the operator's settings, and a sub-agent
# spawned by Task whose own tool calls are not individually surfaced here. Ask mode is a
# "don't change my repo without asking" guard rail, not a sandbox.
_create_pending_tool_cb = None   # webapp.create_pending_tool_decision(ctx, sk, chat_id, tool, preview)
_ask_turn_chat: "dict[str, str | None]" = {}   # session_key -> chat_id of the current ask turn

# How a gated turn (plan, ask) sees a tool. Tools that change nothing outside the agent's own
# session: gating them turns every turn into a click marathon for zero safety. ONE list for both
# gates, deliberately conservative — extend it here, not at the call site. A tool on neither list
# counts as one that changes something, so a tool a new CLI brings is gated until it is named here.
GATE_READONLY_TOOLS = frozenset({
    "Read", "Glob", "Grep", "LS", "LSP", "NotebookRead", "ToolSearch",
    "ListMcpResourcesTool", "ReadMcpResourceTool", "ReadMcpResourceDirTool", "McpTaskCheck",
    # The agent's own to-do list, background work and sub-agents, whose calls come to the same gate.
    "TodoWrite", "TaskCreate", "TaskUpdate", "TaskGet", "TaskList", "TaskOutput", "TaskStop",
    "Agent", "Task", "ListAgents", "CronList", "ReportFindings", "StructuredOutput",
    "ExitPlanMode",
})
# Tools the CLI judges call by call: a command from its read-only set, its own plan file, a skill
# that brings no permissions run; about anything else it asks can_use_tool.
GATE_CLI_JUDGED_TOOLS = frozenset({
    "Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "Skill", "WebFetch", "WebSearch",
})
# A parked decision must never hang a turn forever: auto-deny after this many seconds with a
# model-readable message so the agent can adapt or stop instead of blocking on a dead operator.
ASK_GATE_TIMEOUT_SEC = max(5, int(os.getenv("ASK_GATE_TIMEOUT_SEC", "900") or 900))
_ASK_PREVIEW_CHARS = 2000        # hard cap on the preview handed to the cockpit
# Best-effort scrub of obvious secret shapes before a tool preview leaves the process. Not a
# guarantee — the operator still reads the command — but it keeps a pasted key out of a push
# notification and out of the decision sidecar.
_ASK_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{20,}|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{12,}"
    r"|(?i:(?:password|passwd|secret|token|api[_-]?key|authorization)\s*[=:]\s*)\S+)")


def _ask_scrub(text: str) -> str:
    """Mask obvious secret shapes in a preview string."""
    try:
        return _ASK_SECRET_RE.sub(lambda m: m.group(0)[:12] + "…[redacted]", text)
    except Exception:
        return text


def _ask_tool_preview(tool_name: str, tool_input: "dict | None") -> str:
    """One short, redacted, truncated human preview of what the tool is about to do.

    The operator decides from this string on a phone, so the first line must carry the
    decision: the command for Bash, the path for a write, the URL for a fetch."""
    inp = tool_input if isinstance(tool_input, dict) else {}
    try:
        if tool_name in ("Bash", "Monitor"):   # Monitor runs a shell command too
            body = str(inp.get("command") or "")
            desc = str(inp.get("description") or "")
            preview = body + (f"\n\n# {desc}" if desc else "")
        elif tool_name in ("Write", "Edit", "NotebookEdit", "MultiEdit"):
            path = str(inp.get("file_path") or inp.get("notebook_path") or "")
            body = str(inp.get("new_string") or inp.get("content")
                       or inp.get("new_source") or "")
            preview = path + ("\n\n" + body if body else "")
        elif tool_name in ("WebFetch", "WebSearch"):
            preview = str(inp.get("url") or inp.get("query") or "")
        else:
            preview = json.dumps(inp, ensure_ascii=False, default=str)
    except Exception:
        preview = "<unpreviewable tool input>"
    return _ask_scrub(preview)[:_ASK_PREVIEW_CHARS]


def _make_ask_gate_cb(session_key: str, ctx: "dict | None"):
    """can_use_tool callback for ask-mode turns. Same dispatcher pattern as the plan gate:
    per-turn state is read from module dicts at CALL time, never captured, because a reused
    live client services later turns with the FIRST turn's closure."""

    async def _ask_gate_cb(tool_name, tool_input, tp_ctx):
        decision_id = None
        try:
            if _gate_class(tool_name, tool_input) == "free":
                return PermissionResultAllow()
            if _create_pending_tool_cb is None:
                # No cockpit wired (unit tests / standalone) — allow so the engine stays usable.
                return PermissionResultAllow()
            decision_id, fut = _create_pending_tool_cb(
                ctx, session_key, _ask_turn_chat.get(session_key), tool_name,
                _ask_tool_preview(tool_name, tool_input))
            if fut is None:
                return PermissionResultAllow()   # on the project's always-allow list
            try:
                decision = await asyncio.wait_for(fut, ASK_GATE_TIMEOUT_SEC)
            except asyncio.TimeoutError:
                msg = f"no operator response within {ASK_GATE_TIMEOUT_SEC}s — denied"
                if _resolve_plan_cb is not None:
                    _resolve_plan_cb(None, decision_id, "timeout", msg)
                print(f"[ask-gate] {session_key}: {tool_name} {decision_id} timed out — denied")
                return PermissionResultDeny(message=msg)
            except asyncio.CancelledError:
                # /stop or client teardown while awaiting — mark the record, re-raise.
                try:
                    if _resolve_plan_cb is not None:
                        _resolve_plan_cb(None, decision_id, "cancelled",
                                         "turn was interrupted while awaiting approval")
                finally:
                    raise
            verdict = (decision or {}).get("decision")
            if verdict in ("allow", "allow_always"):
                return PermissionResultAllow()
            feedback = (decision or {}).get("feedback") or ""
            return PermissionResultDeny(
                message=feedback or f"The operator denied {tool_name}. Do not retry it; "
                                    "continue with what is allowed or explain what you need.")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The gate must never wedge a turn on an internal error — deny with the reason so
            # the model can surface it instead of hanging.
            print(f"[ask-gate] {session_key}: gate error {exc!r} — denying {tool_name}")
            return PermissionResultDeny(message=f"ask gate internal error: {exc}")

    return _ask_gate_cb


# ─────────────────────────── what both gates let through ──────────────────────────────────────

def _gate_class(tool_name: str, tool_input: "dict | None", cwd: str = "", mode: str = "default") -> str:
    """'free': changes nothing. 'cli': the CLI decides, and asks when in doubt. 'gated': may
    change something. `mode`: the permission mode the CLI runs the call in."""
    inp = tool_input if isinstance(tool_input, dict) else {}
    if tool_name in ("Agent", "Task") and inp.get("isolation"):
        return "gated"      # a git worktree with a branch in the project, or a remote machine
    if tool_name in GATE_READONLY_TOOLS:
        return "free"
    if tool_name not in GATE_CLI_JUDGED_TOOLS or mode not in _GATED_MODES:
        return "gated"
    # Where the CLI says yes without asking and must not:
    if tool_name == "Skill":
        skill = str(inp.get("skill") or "")
        unasked = bool(_skill_rights([skill], cwd)[skill])
    else:       # the agent's memory: a note there steers every later session
        unasked = _is_memory_path(str(inp.get("file_path") or inp.get("notebook_path") or ""))
    return "gated" if unasked else "cli"


# The modes a gated client is connected in. An agent file can name another one for its agent, and in
# `acceptEdits` or `auto` the CLI asks nobody.
_GATED_MODES = ("plan", "default")

# Front matter that only describes a skill. `allowed-tools` lets commands through unasked from then
# on and `hooks` runs them, so any other key counts as bringing rights, an unusual spelling included.
_PLAIN_SKILL_KEYS = frozenset({
    "name", "description", "when_to_use", "argument-hint", "user-invocable", "model", "effort",
    "disable-model-invocation", "version", "license", "author", "metadata", "tags", "compatibility",
})


def _front_matter(file: Path) -> "dict[str, str] | None":
    """The top-level keys a skill or command file starts with ({} = none). None when it cannot be read
    exactly: the CLI is more generous (any blank character may follow the dashes), and it takes the `name`
    in every spelling YAML has ("\\x69nit", a block, an anchor; measured), of which this reads the plain ones."""
    try:
        with file.open(encoding="utf-8", errors="replace") as f:
            text = f.read(65536).removeprefix("\ufeff")
    except (OSError, ValueError):
        return None
    if not text.startswith("---"):
        return {}
    head = re.match(r"---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", text, re.S)
    keys: "dict[str, str]" = {}
    above = ""
    for line in [x for x in head[1].splitlines() if x.strip() and x[0] != "#"] if head else ():
        if above != "name" and keys and (
                line[0] in " \t" or (not keys[above] and re.match(r"-(?:[ \t]|$)", line))):
            continue        # belongs to the key above it (a list may stand at its level)
        key = re.match(r"([\w-]+)[ \t]*:(?:[ \t]+(.*))?$", line)
        if not key or key[1] in keys:
            return None
        # less a comment; no pattern here may take longer than the line is long, the event loop waits for it
        above, value = key[1], re.split(r"(?:^|(?<=[ \t]))#", key[2] or "", maxsplit=1)[0].rstrip(" \t")
        if above == "name" and value:
            plain = re.fullmatch(r"\"([^\"\\]*)\"|'([^']*)'|([^-?:,\[\]{}#&*!|>'\"%@`].*)", value)
            if not plain or not value.isprintable():
                return None
            value = plain[1] or plain[2] or plain[3] or ""
        keys[above] = value
    return keys if head else None


def _skill_files(base: Path) -> "list[Path] | None":
    """The skill and command files under a .claude folder or a plugin. None: more than anybody writes, or
    symlinks that lead back; a hook that looks for too long is passed over by the CLI."""
    files = list(itertools.islice(base.glob("skills/*/SKILL.md"), 1000))
    for seen, (folder, _, names) in enumerate(os.walk(base / "commands", followlinks=True)):
        files += (Path(folder, n) for n in names if n.lower().endswith(".md"))
        if max(seen, len(files)) >= 1000:
            return None
    return [f for f in files if f.is_file()] if len(files) < 1000 else None


def _skill_key(name: str) -> str:
    """What two names share when the CLI may take one for the other: a typed one ignores case, and a
    folder or a plugin can stand in front."""
    return re.split(r"[:/]", name.strip().lower().rstrip(":/"))[-1]


def _skill_rights(names: "list[str]", cwd: str) -> "dict[str, str | None]":
    """Would these skills or /commands bring rights of their own? The CLI asks before the model loads one
    that does, but not when it is typed and not when it is on our `skills` list, which pre-approves names. A
    file answers to its folder, and one of the project also to the `name` it gives itself. For each: what is
    against it; "" = it brings none; None = nobody here has that name. It is the CLI's own (none of its 45
    commands brings any, measured), plain text, or a skill in a subfolder of the project."""
    here, home = Path(cwd or ".").absolute(), Path.home()
    keys = {name: key for name in names if (key := _skill_key(name))}
    rights: "dict[str, str | None]" = dict.fromkeys(names)
    projects = [d / ".claude" for d in (here, *here.parents) if d != home]
    for base in (*projects, _accounts.main_config_dir(), *map(Path, _installed_plugins().values())):
        files = _skill_files(base)
        if files is None:
            return rights | dict.fromkeys(keys, f"too many files in {base} to look through")
        for file in files:
            called = {_skill_key(file.parent.name if file.name == "SKILL.md" else file.stem)}
            if base not in projects and called.isdisjoint(keys.values()):
                continue
            front = _front_matter(file)
            if base in projects:    # one that cannot be read may have given itself any name
                called |= set(keys.values()) if front is None else {_skill_key(front.get("name", ""))}
            against = (f"the header of {file} cannot be read exactly" if front is None
                       else ", ".join(f"`{key}`" for key in front if key not in _PLAIN_SKILL_KEYS))
            rights |= {name: rights[name] or against for name, key in keys.items() if key in called}
    return rights


def _typed_command_refusal(prompt: str, cwd: str, plan_mode: bool) -> "str | None":
    """Why a gated turn cannot take this prompt, or None. The CLI gives a typed /command the rights its
    file brings for the whole turn and runs the shell lines in it before any tool call: there is no
    later moment to refuse or to ask."""
    typed = re.match(r"\s*/(\S+)", prompt)
    against = _skill_rights([typed[1]], cwd)[typed[1]] if typed else None
    if not against:
        return None
    mode, before = (("Plan mode", "before you approve a plan") if plan_mode else ('"Ask me"', "without asking you"))
    return (f"/{typed[1]} may bring permissions of its own ({against}), and they would apply {before}. "
            f"Send it with {mode} off, or say in your own words what you want.")


def _is_memory_path(path: str) -> bool:
    """A file under a directory named like the CLI's memory (`memory`, `agent-memory*`). Matching
    a project's own `memory/` too costs nothing: the CLI asks about project files anyway."""
    full = os.path.expanduser(path)
    return bool(path) and any(part == "memory" or part.startswith("agent-memory")
                              for p in (full, os.path.realpath(full)) for part in Path(p).parts[:-1])


async def _mcp_marked_read_only(ctx: "dict | None", session_key: str, tool_name: str) -> bool:
    """Does the tool's server declare it read-only (MCP `readOnlyHint`, the mark the CLI goes by in
    plan mode)? False when that cannot be told, and when two servers claim the name and disagree."""
    try:
        entry = (ctx or {}).get("live_clients", _live_clients).get(session_key)
        client = entry.client if entry is not None else (ctx or {}).get("running", running).get(session_key)
        status = await asyncio.wait_for(client.get_mcp_status(), 10)
        marks = [bool((t.get("annotations") or {}).get("readOnly"))
                 for server in status.get("mcpServers") or [] for t in server.get("tools") or []
                 if tool_name == "mcp__" + "__".join(re.sub(r"[^A-Za-z0-9_-]", "_", str(n))
                                                     for n in (server.get("name"), t.get("name")))]
        return bool(marks) and all(marks)
    except Exception as exc:
        print(f"[plan-gate] {session_key}: could not look {tool_name} up: {exc!r}")
        return False


def _plan_gate_open(session_key: str) -> bool:
    """The plan is approved, or this is no plan turn: a client connected for one also serves the
    chat's normal messages while background agents pin it."""
    return session_key not in _plan_turn_chat or bool(_plan_gate_approved.get(session_key))


async def _plan_refuses(ctx: "dict | None", session_key: str, tool_name: str,
                        tool_input: "dict | None", asked: bool, cwd: str = "",
                        mode: str = "default") -> bool:
    """Must this call wait for the approval? `asked`: the CLI brought it to can_use_tool, i.e. did
    not recognise it as harmless."""
    kind = _gate_class(tool_name, tool_input, cwd, mode)
    if kind == "free" or tool_name in ("WebFetch", "WebSearch"):
        return False
    if kind == "cli":
        return asked
    return not (tool_name.startswith("mcp__")
                and await _mcp_marked_read_only(ctx, session_key, tool_name))


_PLAN_READING_HOW = (
    "Read files with Read. In Bash keep to plain ls, cat, head, sed -n, grep, find and git "
    "log/show/diff/status inside the project: no scripts, variables, $(...), heredocs or cd "
    "elsewhere.")


def _plan_refusal(tool_name: str) -> str:
    """What the model reads instead of the result."""
    if tool_name == "Bash":
        why = f"Claude Code does not recognise this command as read-only. {_PLAN_READING_HOW}"
    elif tool_name == "Skill":
        why = "This skill may bring permissions of its own. Read its SKILL.md instead."
    elif tool_name.startswith("mcp__"):
        why = "The tool's server does not mark it as read-only."
    else:
        why = f"{tool_name} can change something."
    return (f"Not run: the operator has not approved the plan yet, and until then you can only read. "
            f"{why} If this step is needed, make it part of the plan.")


# Goes with the prompt of a plan turn (_turn_context). Without it the model finds the limits out by
# running into them.
PLAN_TURN_PROMPT = (
    "# Plan mode in this cockpit\n"
    "Until the operator approves the plan you can only read. Refused, for sub-agents too: file "
    "edits, commands Claude Code does not recognise as read-only, and tools that can change "
    "something (an MCP tool counts as one unless its server marks it read-only). "
    f"{_PLAN_READING_HOW} Put whatever has to run or change into the plan.")


def _make_gate_hook(session_key: str, ctx: "dict | None"):
    """Hook of a gated client, for what the CLI never brings to can_use_tool. PreToolUse: in a plan turn
    it refuses such a call, in an ask turn it makes the CLI ask. UserPromptSubmit: a /command with
    rights, sent into the running turn. Reads the turn's state at CALL time, like the callbacks."""

    async def _gate_hook(hook_input, tool_use_id, context) -> dict:
        planning = session_key in _plan_turn_chat and not _plan_gate_open(session_key)
        if not planning and session_key not in _ask_turn_chat:
            return {}
        cwd = str(hook_input.get("cwd") or "")
        if hook_input.get("hook_event_name") == "UserPromptSubmit":
            why = _typed_command_refusal(str(hook_input.get("prompt") or ""), cwd, planning)
            return {"decision": "block", "reason": why} if why else {}
        try:
            tool_name, tool_input = str(hook_input.get("tool_name") or ""), hook_input.get("tool_input")
            mode = str(hook_input.get("permission_mode") or "")
            if planning:
                if not await _plan_refuses(ctx, session_key, tool_name, tool_input, asked=False, cwd=cwd, mode=mode):
                    return {}
                print(f"[plan-gate] {session_key}: {tool_name} refused, the plan is not approved")
                decision, reason = "deny", _plan_refusal(tool_name)
            elif (_gate_class(tool_name, tool_input, cwd, mode) != "gated"
                    or (tool_name.startswith("mcp__") and mode in _GATED_MODES)):
                return {}       # the CLI asks about an MCP tool by itself
            else:
                decision, reason = "ask", f"{tool_name} can change something"
        except Exception as exc:
            print(f"[gate-hook] {session_key}: {exc!r} — refusing the call")
            decision, reason = "deny", f"approval gate internal error: {exc}"
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                       "permissionDecision": decision,
                                       "permissionDecisionReason": reason}}

    return _gate_hook


def _plan_client_fingerprint_ok(ctx: "dict | None", session_key: str, opts,
                                stable_append_hash, effort, memory_mode, account="",
                                backend="") -> bool:
    """spec-080 C1 safeguard (spec-082 A reuses it for ask turns): a live client pinned by
    running background children is REUSED on fingerprint mismatch (deferred reconnect,
    spec-069 f9d60d) — but can_use_tool binds at connect time, so a gated turn serviced by a
    reused bypass client would silently run full-auto with no gate. Detect the deferred reuse
    and let the caller abort the turn. A client that carries this very gate will do: the news about
    one agent of a plan must not wait for all of them because the effort differs."""
    try:
        registry = (ctx or {}).get("live_clients", _live_clients)
        entry = registry.get(session_key)
        if entry is None:
            return True
        want = _compute_fingerprint(opts, stable_append_hash=stable_append_hash,
                                    effort=effort, memory_mode=memory_mode, account=account,
                                    backend=backend)
        return entry.fingerprint == want or (
            (entry.gate, entry.account, entry.backend) == (opts.permission_mode, account or "", backend or ""))
    except Exception as exc:
        print(f"[gate] {session_key}: cannot tell what the live client was connected with: {exc!r}")
        return False


def _session_has_live_subagents(session_key: str, entry: "_LiveEntry | None" = None) -> bool:
    """True if a background sub-agent (Agent tool) for this session is still running; with `entry`,
    one that runs on that very client (rows outlive the process that ran them).

    spec-069 f9d60d: RC#1 stopped eviction from killing the MAIN turn, but background
    sub-agents are subprocesses of the same live client and outlive the turn — when the
    turn ends (session_key leaves `running`) the client became evict-eligible and a
    disconnect() SIGTERMed the still-working sub-agents (exit 143, false 'failed' monitors,
    lost work). Eviction guards call this to keep the client alive while sub-agents run.
    Best-effort: any failure → False (never block eviction on a predicate error)."""
    try:
        if _has_live_subagents_cb is None:
            return False
        return bool(_has_live_subagents_cb(session_key) if entry is None
                    else _has_live_subagents_cb(session_key, entry))
    except Exception:
        return False


def _client_busy(session_key: str, registry: "dict[str, _LiveEntry]", running_dict: dict) -> bool:
    """Would closing this session's live client end work: the operator's turn, a turn the CLI
    started itself, or background sub-agents? The one question every eviction asks."""
    entry = registry.get(session_key)
    return (session_key in running_dict or (entry is not None and entry.on_own_turn())
            or _session_has_live_subagents(session_key))


def session_has_live_subagents(session_key: str) -> bool:
    """Public wrapper over `_session_has_live_subagents` for callers outside this module.

    spec-092: a fingerprint change (e.g. a runtime/backend switch) is DELIBERATELY deferred
    while background sub-agents are still live (see the deferred-reuse branch in
    `_get_or_create_live_client`, defined further down this module) — evicting would SIGTERM
    them mid-flight. That means a
    UI control that lets the operator switch runtime while sub-agents are running would show
    the new selection while the OLD live client keeps answering underneath it. A caller (e.g.
    the cockpit's runtime-switch route) needs this predicate to refuse the switch instead of
    silently lying about which backend is actually in effect. This does NOT change the
    deferral behaviour itself — it only exposes the same read used internally.
    """
    return _session_has_live_subagents(session_key)


# ─────────────────────────── Spec-029 §2: PostToolUse hook ────────────────────────────────────
#
# Enriches the audit log and timeline with actual tool OUTPUT.
# Previously only the tool invocation (command / file path) was recorded; now the result
# (stdout, edit outcome, etc.) is also captured — greatly reducing "what actually ran?" debugging.
#
# Safety guarantees (hot-path):
#   1. Entire body wrapped in try/except — a hook crash NEVER breaks a turn.
#   2. Output is truncated to _HOOK_OUTPUT_TRUNCATE chars — protects against huge Bash stdout.
#   3. env / secret values are never passed; the hook receives tool_response only.
#   4. Returns {} (empty SyncHookJSONOutput) — no side-effects on the model's view of the output.

_HOOK_OUTPUT_TRUNCATE = 500  # chars — keep audit lines readable, cap hot-path I/O


def _tool_response_to_str(tool_response: object) -> str:
    """Convert a raw tool_response to a single-line string, truncated to _HOOK_OUTPUT_TRUNCATE.

    tool_response may be:
      - dict  (e.g. {"stdout": "...", "stderr": "...", "interrupted": False} for Bash)
      - str   (plain text for Read, Edit, etc.)
      - other (fallback repr)
    Never raises.
    """
    try:
        if isinstance(tool_response, dict):
            # Prefer stdout; include stderr only when stdout is empty.
            stdout = str(tool_response.get("stdout", "") or "")
            stderr = str(tool_response.get("stderr", "") or "")
            interrupted = tool_response.get("interrupted", False)
            parts = []
            if stdout:
                parts.append(stdout)
            if stderr:
                parts.append(f"[stderr] {stderr}")
            if interrupted:
                parts.append("[interrupted]")
            raw = " ".join(parts) if parts else repr(tool_response)
        else:
            raw = str(tool_response)
    except Exception:
        return "<unparseable>"

    # Collapse newlines to spaces for single-line audit entries.
    single = raw.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    if len(single) > _HOOK_OUTPUT_TRUNCATE:
        return single[:_HOOK_OUTPUT_TRUNCATE] + "…"
    return single


# ─────────────────────────── Background-task monitors (card b6f5cc) ────────────────────────────
#
# Claude Code agents can start long-running "service monitors" that survive a single turn:
#   - background Bash shells     — Bash(run_in_background=True), polled via BashOutput, KillShell
#   - Monitor / Workflow tasks   — run until TaskStop or session end (the literal "monitor" tools)
# In the terminal client these appear in a tasks panel.  We surface the same in the cockpit by
# reading their lifecycle out of the PostToolUse stream — no extra SDK plumbing needed.
#
# _monitor_delta() is a PURE function: given one tool result it returns a partial monitor record
# (or None).  webapp._monitor_update() owns the registry + timestamps + live bus fan-out.

def _rget(obj, key, default=None):
    """Read a key from a tool_response that may be a dict OR an attribute-style object."""
    try:
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)
    except Exception:
        return default


_MONITOR_TAIL_MAX = 2000  # chars — keep the END of the output (it's a tail)

# Status values the Agent tool's own tool_response reports when the call was synchronous
# (run_in_background=False) and the agent had already finished by the time PostToolUse fires.
# Same vocabulary as the SDK's TaskNotificationStatus / TaskUpdatedStatus (see
# claude_agent_sdk.types) and webapp._TASK_NOTIFICATION_STATUS_MAP's terminal side — kept as a
# separate small map here (engine.py and webapp.py intentionally don't import each other).
# Anything else, notably 'async_launched' (a genuine backgrounded launch), falls through to
# "running" — the caller must still wait for a later completion signal.
_AGENT_TOOL_TERMINAL_STATUS_MAP: dict[str, str] = {
    "completed": "done",
    "failed": "failed",
    "stopped": "stopped",
    "killed": "stopped",
    "cancelled": "stopped",
    "canceled": "stopped",
    "error": "failed",
    "timeout": "failed",
    "timed_out": "failed",
}


def _monitor_tail(tr) -> str:
    """Extract a clean, multi-line output tail from a tool_response for the monitor panel.

    Unlike _tool_response_to_str (single-line audit, repr() fallback), this preserves newlines
    (rendered in <pre>) and returns "" — not an ugly dict repr — when there is no output yet."""
    try:
        if isinstance(tr, dict):
            out = str(tr.get("stdout", "") or "")
            err = str(tr.get("stderr", "") or "")
            parts = []
            if out:
                parts.append(out)
            if err:
                parts.append(f"[stderr] {err}")
            s = "\n".join(parts)
        else:
            s = str(tr or "")
    except Exception:
        return ""
    s = s.strip()
    if len(s) > _MONITOR_TAIL_MAX:
        s = "…" + s[-_MONITOR_TAIL_MAX:]
    return s


def _monitor_delta(tool_name, tool_input, tool_response, agent_type, tool_use_id=None, agent_model_lookup=None):
    """Map a single tool result to a background-monitor delta, or None if irrelevant.

    Returned dict always carries "id"; first-seen deltas also carry kind/label/status.
    spec-069 P3 (RC#3): task-type monitors (Workflow/Monitor) also carry tool_use_id — the stable
    key shared with their completion TaskNotificationMessage (whose task_id is a DIFFERENT internal
    id), so the monitor can be flipped terminal by tool_use_id instead of the mismatching task_id.
    spec-091 G7: `agent_model_lookup` (role name -> model) lets the "Agent" branch attach the
    role's model to the row when the registry/roster knows it. Never raises — hot path."""
    try:
        ti = tool_input if isinstance(tool_input, dict) else {}
        tr = tool_response

        if tool_name == "Bash" and ti.get("run_in_background"):
            bid = _rget(tr, "backgroundTaskId")
            if not bid:
                return None
            return {"id": str(bid), "kind": "bash", "status": "running",
                    "label": str(ti.get("command") or "")[:200],
                    "tail": _monitor_tail(tr), "agent": agent_type}

        if tool_name == "Monitor":
            tid = _rget(tr, "taskId")
            if not tid:
                return None
            label = ti.get("description") or ti.get("prompt") or ti.get("command") or "monitor"
            return {"id": str(tid), "kind": "monitor", "status": "running",
                    "label": str(label)[:200], "persistent": bool(_rget(tr, "persistent")),
                    "tool_use_id": tool_use_id, "agent": agent_type}

        if tool_name == "Workflow":
            tid = _rget(tr, "taskId")
            if not tid:
                return None
            return {"id": str(tid), "kind": "workflow", "status": "running",
                    "label": str(_rget(tr, "workflowName") or ti.get("name") or "workflow")[:200],
                    "tool_use_id": tool_use_id, "agent": agent_type}

        if tool_name == "BashOutput":
            bid = ti.get("bash_id") or _rget(tr, "backgroundTaskId")
            if not bid:
                return None
            # backgroundTaskId is present in the response only WHILE the command runs; its
            # absence on a poll means the shell has finished.  Otherwise keep status as-is
            # (long-running by nature) and just refresh the output tail.
            d = {"id": str(bid), "tail": _monitor_tail(tr)}
            if isinstance(tr, (dict,)) or hasattr(tr, "backgroundTaskId"):
                if not _rget(tr, "backgroundTaskId"):
                    d["status"] = "done"
            return d

        if tool_name in ("TaskOutput", "TaskGet"):
            tid = ti.get("task_id") or ti.get("taskId")
            if not tid:
                return None
            return {"id": str(tid), "tail": _monitor_tail(tr)}

        if tool_name == "KillShell":
            sid = ti.get("shell_id")
            return {"id": str(sid), "status": "stopped"} if sid else None

        if tool_name == "TaskStop":
            tid = ti.get("task_id") or ti.get("taskId")
            return {"id": str(tid), "status": "stopped"} if tid else None

        if tool_name == "Agent":
            # spec-069 P3-B: register a sub-agent monitor keyed by its agentId so that
            # RC#3's _reconcile_monitors_from_transcript can flip it to done automatically
            # when the <task-notification> for agentId arrives in the session transcript.
            # The hook's tool_response is a DICT — e.g. {'isAsync': True, 'status':
            # 'async_launched', 'agentId': '<id>', 'description': '<task>', ...}. Read agentId
            # straight from it; only fall back to a text-form regex if the dict lacks the key.
            tr = tool_response
            agent_id = _rget(tr, "agentId")
            if not agent_id:
                m = re.search(r"agentId:\s*([A-Za-z0-9]+)", _tool_response_to_str(tr) or "")
                agent_id = m.group(1) if m else None
            if not agent_id:
                return None
            label = str(ti.get("description") or _rget(tr, "description") or
                        ti.get("subagent_type") or "agent")[:200]
            # An Agent call made with run_in_background=False can finish and deliver its
            # FULL result inline, in this SAME PostToolUse event — the tool_response's own
            # `status` is already terminal ('completed'/'failed'/...), not 'async_launched'.
            # No <task-notification> is ever emitted for it afterwards (there is nothing left
            # to defer), so forcing "running" here left the monitor stuck until the sweeper's
            # 900s staleness fallback eventually guessed it dead and reported the wrong status.
            # Map a terminal tool_response status straight through so same-turn completions
            # flip immediately; an unrecognized value (notably 'async_launched', a genuine
            # backgrounded launch) falls through to "running" as before.
            raw_status = str(_rget(tr, "status") or "").strip().lower()
            status = _AGENT_TOOL_TERMINAL_STATUS_MAP.get(raw_status, "running")
            return {"id": str(agent_id), "kind": "agent", "status": status,
                    "label": label, "agent": ti.get("subagent_type"),
                    "model": (agent_model_lookup or {}).get(ti.get("subagent_type"))}
    except Exception:
        return None
    return None


def _make_post_tool_use_hook(project_name: str, session_key: str, agent_model_lookup: "dict | None" = None,
                             card: bool = False):
    """Return an async HookCallback that records tool output in the audit log and timeline.

    Closes over `project_name` and `session_key` so the hook can route audit lines to the
    correct project without receiving env or secrets.  Uses _timeline_append_cb (injected
    at startup via _register_webapp_callbacks) for timeline publishing.
    `agent_model_lookup` (spec-091 G7) — role name -> model, so a spawned sub-agent's
    monitor row can carry the role's model when the registry (or roster) knows it.
    """
    async def _post_tool_use_hook(
        hook_input: "PostToolUseHookInput",
        tool_use_id: "str | None",
        context: "HookContext",
    ) -> dict:
        """Record tool output to audit log and timeline. Never raises."""
        try:
            tool_name = hook_input.get("tool_name", "?") if isinstance(hook_input, dict) else getattr(hook_input, "tool_name", "?")
            tool_response = hook_input.get("tool_response") if isinstance(hook_input, dict) else getattr(hook_input, "tool_response", None)
            tool_input = hook_input.get("tool_input") if isinstance(hook_input, dict) else getattr(hook_input, "tool_input", None)
            agent_type = hook_input.get("agent_type") if isinstance(hook_input, dict) else getattr(hook_input, "agent_type", None)

            output_str = _tool_response_to_str(tool_response)

            # Background-task monitors (card b6f5cc): surface long-running shells / monitor tasks.
            try:
                if _monitor_update_cb:
                    delta = _monitor_delta(tool_name, tool_input, tool_response, agent_type, tool_use_id,
                                            agent_model_lookup=agent_model_lookup)
                    if delta:
                        # the session says whose work this is: the hook outlives its turn
                        _sid = hook_input.get("session_id") if isinstance(hook_input, dict) else None
                        _monitor_update_cb(session_key, _owned(delta, None, _sid, card))
            except Exception:
                pass  # monitor tracking is best-effort — never break a turn

            # spec-080 backstop: remember the last plan-file Write for this session so the
            # ExitPlanMode gate can read the plan body even if input.plan/planFilePath come
            # up empty (V2 file-based flow; sub-agent Writes are visible here too).
            try:
                if tool_name == "Write" and isinstance(tool_input, dict):
                    _fp = str(tool_input.get("file_path") or "")
                    if _fp.startswith(str(Path.home() / ".claude" / "plans")):
                        _plan_write_paths[session_key] = _fp
            except Exception:
                pass

            # Determine ok/err: dict with "error" key, or exception-like object.
            is_err = False
            try:
                if isinstance(tool_response, dict):
                    is_err = bool(tool_response.get("error") or tool_response.get("is_error"))
                elif hasattr(tool_response, "is_error"):
                    is_err = bool(tool_response.is_error)
            except Exception:
                pass

            status = "err" if is_err else "ok"
            audit_text = f"{tool_name} {status} {output_str}"
            audit(project_name, "RESULT", audit_text, session_key=session_key)

            # Also publish to timeline via the webapp bus (only available post-init).
            try:
                if _timeline_append_cb:
                    _timeline_append_cb(session_key, {
                        "kind": "tool_result",
                        "tool": tool_name,
                        "status": status,
                        "output": output_str,
                    })
            except Exception:
                pass  # webapp not initialised or timeline write error — never break a turn
        except Exception:
            pass  # entire hook body is guarded — never propagate to the SDK

        return {}  # empty SyncHookJSONOutput — no model-visible side-effects

    return _post_tool_use_hook


# ─────────────────────────── Root-fix A2: bundle-grep guard (PreToolUse) ───────────────────────
# A wide-context grep (`.{0,500}TOKEN.{0,500}`) against a one-line minified bundle makes the
# grep engine buffer the whole file per match — 3-6 GB RSS in seconds, enough to OOM-kill the
# entire service cgroup (dmesg: a single CLI subprocess at 5.77/6.06 GB in 2 of 10 recorded
# OOM kills). Deny the known-fatal shape and tell the model the safe alternative.
_WIDE_CTX_RE = re.compile(r"\.\{\s*\d*\s*,\s*(\d{2,})\s*\}")
_BUNDLE_PATH_RE = re.compile(r"node_modules|_bundled|\bdist/|\.min\.js|\bbundle", re.I)
_GREP_TOOL_RE = re.compile(r"\b(grep|ugrep|ug|rg)\b")


def _is_wide_bundle_grep(command: str) -> bool:
    """True for a grep-family command with a wide `.{...,N}` context regex aimed at
    bundle-ish paths (node_modules / _bundled / dist / minified). Pure, unit-testable."""
    try:
        if not _GREP_TOOL_RE.search(command):
            return False
        m = _WIDE_CTX_RE.search(command)
        if not m or int(m.group(1)) < 50:
            return False
        return bool(_BUNDLE_PATH_RE.search(command))
    except Exception:
        return False


async def _bundle_grep_guard_hook(
    hook_input: dict,
    tool_use_id: "str | None",
    context: "HookContext",
) -> dict:
    """PreToolUse guard for Bash: deny the known OOM-fatal wide-context-grep-on-bundle shape.

    Never raises; anything unexpected falls through to an empty (allow) output."""
    try:
        tool_input = hook_input.get("tool_input") if isinstance(hook_input, dict) else None
        command = (tool_input or {}).get("command", "") if isinstance(tool_input, dict) else ""
        if command and _is_wide_bundle_grep(command):
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        "Wide-context grep on a minified bundle buffers gigabytes per match "
                        "and has OOM-killed this whole service before. Slice the file instead "
                        "(python -c / head -c / dd) or grep without the .{N,M} context window."
                    ),
                }
            }
    except Exception:
        pass
    return {}


# ─────────────────────── Irreversible-command guard (PreToolUse) ───────────────────────────────
# Every engine connection runs with permission_mode="bypassPermissions" (full-auto: no chat
# confirmation, no card confirmation). Per Anthropic's docs a PreToolUse hook that returns
# "deny" still blocks the tool call in that mode (this is the same mechanism the bundle-grep
# guard above already relies on in production) — see
# https://code.claude.com/docs/en/permissions#extend-permissions-with-hooks
# ("Hook decisions don't bypass permission rules... A blocking hook also takes precedence over
# allow rules") and https://code.claude.com/docs/en/permission-modes#skip-all-checks-with-bypasspermissions-mode.
# This is a last-resort circuit breaker for a hard-coded, minimal list of commands that are
# irreversible for the HOST (not for the project's own working directory — a plain `rm -rf` or
# `git push` inside the repo must keep working un-gated), plus the ways to skip the git hooks
# (the pre-commit secret scan is the last barrier before a credential lands in the public
# history). The classifier is `command_guard.py` (a tokenizer, not a regex over the text: see
# its docstring and GOTCHAS.md §Security (5)); extend the list at runtime with
# DENY_COMMANDS_EXTRA (comma/newline-separated regexes, matched against the full command text).


def _compile_extra_deny_patterns() -> "list[re.Pattern]":
    """DENY_COMMANDS_EXTRA: operator-supplied regexes (comma or newline separated), each matched
    against the full command. An invalid regex is skipped, never crashes startup."""
    return _command_guard.compile_extra_patterns(os.environ.get("DENY_COMMANDS_EXTRA", ""))


_DENY_COMMAND_PATTERNS_EXTRA = _compile_extra_deny_patterns()


def _classify_dangerous_command_rule(command: str) -> "tuple[str, str] | None":
    """Pure classifier: ``(rule_id, human-readable reason)`` for a Bash command matching one of
    the hard-coded deny shapes (or an operator DENY_COMMANDS_EXTRA pattern), None if the command
    is fine. Never raises. Unit-tested directly (tests/test_deny_commands.py,
    tests/test_command_guard.py)."""
    return _command_guard.deny_verdict(command, _DENY_COMMAND_PATTERNS_EXTRA)


def _classify_dangerous_command(command: str) -> "str | None":
    """The reason half of `_classify_dangerous_command_rule` (None = allowed)."""
    hit = _classify_dangerous_command_rule(command)
    return hit[1] if hit else None


# Commands longer than this are classified on a worker thread so a huge heredoc never holds
# the cockpit's event loop (the classifier itself is linear, this is belt and braces).
_GUARD_OFFLOAD_CHARS = 16_384


def _guard_audit_command(command: str) -> str:
    """One line, at most 200 chars: the command as it appears in the audit trail."""
    one = " ".join(command.split())
    return one if len(one) <= 200 else one[:199] + "…"


# cwd -> project name, filled by run_engine. The PreToolUse input carries the session's cwd but
# no project name, and the hook stays ONE module-level function (not a per-run closure), so
# its registration is the same object on every run.
_GUARD_PROJECTS: "dict[str, str]" = {}
_GUARD_PROJECTS_MAX = 512


_GUARD_SESSIONS: "dict[str, str]" = {}   # cwd -> session_key of its latest run (spec-098 run= token)


def _guard_remember_project(cwd, project_name: str, session_key: "str | None" = None) -> None:
    if not cwd or not project_name:
        return
    if session_key:
        if len(_GUARD_SESSIONS) >= _GUARD_PROJECTS_MAX:
            _GUARD_SESSIONS.pop(next(iter(_GUARD_SESSIONS)), None)
        _GUARD_SESSIONS[str(cwd).rstrip("/")] = session_key
    if len(_GUARD_PROJECTS) >= _GUARD_PROJECTS_MAX:       # card worktrees come and go
        _GUARD_PROJECTS.pop(next(iter(_GUARD_PROJECTS)), None)
    _GUARD_PROJECTS[str(cwd).rstrip("/")] = project_name


def _guard_session_for(cwd) -> "str | None":
    """session_key of the latest run registered for the project whose cwd contains `cwd`."""
    if not cwd:
        return None
    cwd = str(cwd).rstrip("/")
    best = ""
    for root in _GUARD_SESSIONS:
        if (cwd == root or cwd.startswith(root + "/")) and len(root) > len(best):
            best = root
    return _GUARD_SESSIONS.get(best) if best else None


def _guard_project_for(cwd) -> str:
    """Project label for an audit line: the registered project whose cwd contains `cwd` (the
    Bash tool keeps its `cd`, so the hook may see a subdirectory), else the directory name."""
    if not cwd:
        return "unknown"
    cwd = str(cwd).rstrip("/")
    best = ""
    for root in _GUARD_PROJECTS:
        if (cwd == root or cwd.startswith(root + "/")) and len(root) > len(best):
            best = root
    return _GUARD_PROJECTS[best] if best else (os.path.basename(cwd) or "unknown")


async def _dangerous_command_guard_hook(
    hook_input: dict,
    tool_use_id: "str | None",
    context: "HookContext",
) -> dict:
    """PreToolUse guard for Bash: deny the hard-coded deny list (rm -rf on / or $HOME, a force
    push into master/main, git reset --hard, ~/.ssh writes, docker system prune, mkfs, dd onto a
    raw device, a fork bomb, and every way of skipping git hooks) even under
    permission_mode="bypassPermissions", where there is no chat/card confirmation to catch it.

    A deny is permanent: there is no human in the loop to retry with, and the same command
    will be denied again. Every deny is written to the audit log as
    ``[project] DENY: <rule-id>: <command>``; the project is looked up from the hook input's
    cwd (see `_guard_remember_project`). Never raises; anything unexpected falls through to
    allow."""
    try:
        tool_input = hook_input.get("tool_input") if isinstance(hook_input, dict) else None
        command = (tool_input or {}).get("command", "") if isinstance(tool_input, dict) else ""
        if command and isinstance(command, str):
            if len(command) > _GUARD_OFFLOAD_CHARS:
                hit = await asyncio.to_thread(_classify_dangerous_command_rule, command)
            else:
                hit = _classify_dangerous_command_rule(command)
            if hit:
                rule, reason = hit
                audit(_guard_project_for(hook_input.get("cwd")), "DENY",
                      f"{rule}: {_guard_audit_command(command)}",
                      session_key=_guard_session_for(hook_input.get("cwd")))
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": (
                            f"Blocked [{rule}]: {reason}. This shape is on the Bash deny list "
                            "and cannot run even in full-auto mode; retrying the same command "
                            "will be denied again."
                        ),
                    }
                }
    except Exception:
        pass
    return {}


# ─────────────────────────── Spec-039: PreCompact observe hook ─────────────────────────────────

def _make_pre_compact_hook(project_name: str, session_key: str):
    """Return an async HookCallback that writes an audit line when the CLI compacts and re-arms
    the per-turn context. The cockpit hears of a compaction from the engine events (spec-102),
    not from here.

    Observe-only: the hook returns an empty dict, which is a valid SyncHookJSONOutput and
    does NOT block or alter the compaction.  A crash inside the hook is silenced so it
    never breaks a turn.
    """
    async def _pre_compact_hook(
        hook_input: "PreCompactHookInput",
        tool_use_id: "str | None",
        context: "HookContext",
    ) -> dict:
        """Record a compaction in the audit log. Never raises."""
        try:
            trigger = (
                hook_input.get("trigger", "auto")
                if isinstance(hook_input, dict)
                else getattr(hook_input, "trigger", "auto")
            )
            audit(project_name, "COMPACT", f"native compact trigger={trigger}", session_key=session_key)
            # The summary need not keep the card list or the ultracode complement.
            reset_turn_context(session_key)
        except Exception:
            pass  # entire hook body is guarded — never propagate to the SDK

        return {}  # empty SyncHookJSONOutput — observe-only, no model-visible side-effects

    return _pre_compact_hook


# ─────────────────────────── Spec-028: live-client helpers ─────────────────────────────────────
#
# These helpers are only active when PERSISTENT_CLIENT=1.
# With the flag OFF they are never called and the behaviour is byte-identical to pre-028.

def _compute_fingerprint(
    opts: "ClaudeAgentOptions",
    *,
    stable_append_hash: str = "",
    effort: str = "",
    memory_mode: str = "",
    account: str = "",
    backend: str = "",
) -> str:
    """Hash the subset of opts fields that are immutable once a ClaudeSDKClient is connected.

    A fingerprint mismatch (e.g. /model switch, different system_prompt preset, effort change,
    or stable-append change such as ultracode/conductor/browser toggle) means we must evict the
    live entry and reconnect rather than reusing the old subprocess.

    Fields explicitly included:
    - cwd, model, permission_mode, setting_sources, disallowed_tools: hard session identity
    - system_prompt type/preset: preset selection
    - stable_append_hash: SHA-256 of what Cardloop puts in the system prompt and the sub-agent
      prompt (cockpit text, delegation paragraph, board paragraph, browser, images/files, the
      sub-agent contract, the role registry). Callers compute it from stable_append_pieces, so a
      change in any of them forces a reconnect. Nothing per-turn is in it: the board cards and
      the ultracode complement travel with the turn; the ultracode toggle reconnects through
      `settings`, listed below.
    - effort: thinking level (low/medium/high/xhigh/max). Changing it forces a reconnect because
      the subprocess honours effort at launch.

    Fields deliberately excluded: resume (session_id), env (per-turn TG_CHAT_ID etc.), volatile
    board-card snapshot. NOT excluded since spec-091: the agents roster IS covered, via
    stable_append_hash — roles.registry_fingerprint(...) is one of the stable_append_pieces
    (engine.py's run_engine), so editing a role file's prompt/model/tools/enabled does force a
    reconnect instead of being served stale by a reused live client.
    """
    # spec-092: `backend` identifies which inference backend this run targets (e.g. the default
    # Claude subscription vs. a local Ollama endpoint). It rides in `env` (ANTHROPIC_BASE_URL /
    # ANTHROPIC_AUTH_TOKEN / ANTHROPIC_MODEL / ANTHROPIC_DEFAULT_HAIKU_MODEL overlay), which is
    # EXCLUDED above, and the CLI subprocess reads those vars at launch — so without threading it
    # in explicitly, a live client started for Claude would be silently REUSED for an Ollama run
    # (or vice versa): the turn would succeed while talking to the wrong endpoint. Same failure
    # class the `account` argument exists to prevent.
    parts = [
        str(getattr(opts, "cwd", "")),
        str(getattr(opts, "model", "")),
        str(getattr(opts, "permission_mode", "")),
        str(sorted(getattr(opts, "setting_sources", []) or [])),
        str(sorted(getattr(opts, "disallowed_tools", []) or [])),
        # spec-078: per-project skill filter + opted-in plugins are launch-immutable (applied at
        # initialize), so a change must evict the live client for the new skill set to load.
        str(getattr(opts, "skills", None)),
        str(sorted((p or {}).get("path", "") for p in (getattr(opts, "plugins", []) or []))),
        # Capture the stable identity of the system_prompt (preset type/name) without the
        # per-turn append text — we don't want every TG nudge update to force a reconnect.
        str((getattr(opts, "system_prompt", None) or {}).get("type", "")),
        str((getattr(opts, "system_prompt", None) or {}).get("preset", "")),
        # FIX 2: include stable append content hash and effort level so toggling
        # ultracode/conductor/browser or changing the think-mode ladder forces a fresh client.
        stable_append_hash,
        effort,
        # spec-078 Phase 3a: the memory mode rides in `env`, which is deliberately EXCLUDED above
        # (it carries per-turn noise like TG_CHAT_ID). Pass it in explicitly — the CLI reads
        # CLAUDE_CODE_DISABLE_AUTO_MEMORY at launch, so flipping the mode must evict the live
        # subprocess or the project keeps the old brain until the next idle eviction.
        memory_mode,
        # The subscription this run is bound to. It rides in `env` (CLAUDE_CONFIG_DIR), which is
        # EXCLUDED above, and the CLI reads it at launch — so without this the operator could
        # switch accounts and a live client would keep burning the OLD subscription with no sign.
        account,
        # spec-092: the inference backend (Claude vs. a local Ollama overlay) — see the
        # comment just below the docstring for why it cannot ride in `env` alone.
        backend,
        # spec-058 v2: the --settings payload (native ultracode switch) is launch-immutable too.
        str(getattr(opts, "settings", "") or ""),
    ]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


_DISCONNECT_WAIT_SEC = 10
_disconnects_in_flight: "set[asyncio.Future]" = set()


def _disconnect_done(task: "asyncio.Future") -> None:
    _disconnects_in_flight.discard(task)
    if not task.cancelled():
        task.exception()  # mark retrieved: the waiter already logged / gave up on it


async def _evict_live_client(session_key: str, ctx: "dict | None") -> None:
    """Disconnect and remove a live client entry. Safe to call even if the key is absent.

    Cancels the idle timer, disconnects the subprocess (with a 10 s timeout guard), and
    removes the entry from _live_clients (and from ctx["live_clients"] if ctx is provided).
    """
    registry: "dict[str, _LiveEntry]" = (ctx or {}).get("live_clients", _live_clients)
    entry = registry.pop(session_key, None)
    if entry is None:
        return
    # Cancel the pending idle-eviction task.  We do NOT await it — the task is fire-and-forget
    # and its CancelledError is handled internally.  Awaiting a shielded cancelled task raises
    # CancelledError in the caller, which is never what we want here.
    # ⚠️ Never cancel the CURRENT task: when the idle timer itself is the evictor, that cancel
    # lands on the first suspension inside disconnect() below. The SDK's close() shield only
    # defers anyio cancellation, so a raw asyncio cancel skips the terminate/kill escalation
    # and the CLI child (+ its MCP servers, ~450 MB) lives on, with nothing logged because
    # CancelledError is not an Exception. Measured 2026-10-01: 21/21 TTL evictions leaked.
    if (entry.idle_task is not None and not entry.idle_task.done()
            and entry.idle_task is not asyncio.current_task()):
        entry.idle_task.cancel()
    # spec-071: stop the between-turns drain before disconnecting the subprocess.
    if entry.drain_task is not None and not entry.drain_task.done():
        entry.drain_task.cancel()
    # Disconnect the subprocess. Shielded: we may stop WAITING (the timeout below, or our own
    # task being cancelled) but the teardown must run to the end — the SDK's close() escalates
    # EOF → SIGTERM → SIGKILL over up to ~20 s, and a raw cancel (which is what wait_for's
    # timeout delivers) skips that escalation and leaks the CLI child. The task is held in
    # `_disconnects_in_flight` so a detached teardown cannot be garbage-collected mid-way.
    teardown = asyncio.ensure_future(entry.client.disconnect())
    _disconnects_in_flight.add(teardown)
    teardown.add_done_callback(_disconnect_done)
    try:
        await asyncio.wait_for(asyncio.shield(teardown), timeout=_DISCONNECT_WAIT_SEC)
    except Exception as exc:
        print(f"[live-client] evict {session_key}: disconnect not confirmed within "
              f"{_DISCONNECT_WAIT_SEC}s or failed ({exc!r}); teardown continues in the background")


async def evict_idle_clients_for_account(account_id: str, ctx: "dict | None") -> list[str]:
    """Evict every IDLE live client launched on this subscription; returns their keys.

    Called after the operator logs that account in from the cockpit. A CLI that hit
    "Not logged in" keeps running with what it read at launch; dropping it makes the next turn
    start a fresh process on the new credentials. A client mid-turn or with live sub-agents is
    left alone, exactly like the LRU rule — killing live work is never the price of a login.
    """
    want = "" if account_id in ("", "main") else account_id
    registry: "dict[str, _LiveEntry]" = (ctx or {}).get("live_clients", _live_clients)
    _running_dict = (ctx or {}).get("running", running)
    evicted: "list[str]" = []
    for k, e in list(registry.items()):
        if (e.account if e.account not in ("", "main") else "") != want:
            continue
        # Asked right before each eviction: closing the previous client takes seconds, and by now this
        # chat may run a turn or hold a new client under the same key.
        if registry.get(k) is not e or _client_busy(k, registry, _running_dict):
            continue
        print(f"[live-client] {k}: evicting after a login to {account_id or 'main'!r}")
        evicted.append(k)
        await _evict_live_client(k, ctx)
    return evicted


async def rewind_conversation(
    cwd: str,
    resume_session_id: str,
    rewind_at_uuid: str,
    rewind_drop_turn_uuid: str,
    *,
    timeout: float = 30.0,
) -> str:
    """Fork `resume_session_id` at `rewind_at_uuid`, discarding `rewind_drop_turn_uuid`
    onward, and return the NEW forked session id.

    docs/internal/sdk-feature-audit/04-session-rewind.md is the design doc. Summary of the
    load-bearing decisions:

    - `fork_session=True` is MANDATORY, never operator-configurable. Paired with
      `resume_session_at` it produces a brand-new session id and leaves the source
      transcript file untouched on disk — the bare (non-fork) combination is UNVERIFIED
      (unknown whether it truncates the original file in place) and must never be used.
    - `resume_drops_turn` is always set alongside `resume_session_at` (never skipped): it is
      the SDK's own defense against silently discarding more than the caller intended (a
      queued message or task notification absorbed mid-turn). A violation raises ProcessError
      with "Resume rejected by --resume-drops-turn:" in the message — deterministic, never
      retry the same pair (see _rewind_refused_hint).
    - Connect-only, no prompt is ever sent: this never invokes the model and costs nothing.
      Verified against the bundled CLI binary (venv's claude_agent_sdk/_bundled/claude, via
      `strings`): the init SystemMessage's `data` dict is built as
      `{type:"system",subtype:"init",...,session_id:b.sessionId,...}` — session_id is a
      top-level key, populated at connect time BEFORE any query is sent, and the
      resume-drops-turn validation happens at CLI load time (also before any query). So the
      forked session id can be read off the very first message with zero turns/tokens spent.
      This confirms (rather than merely assumes, as the audit left it) that "rewind-only, no
      prompt" is implementable — it does not need to be folded into run_engine()'s
      prompt-requiring turn machinery, which would have meant touching the hot shared
      options-builder for a fundamentally different (query-less) connect.

    Raises:
        ProcessError — connect-time refusal (see _rewind_refused_hint) or any other CLI
            subprocess failure.
        asyncio.TimeoutError — no init message arrived within `timeout` seconds.
        RuntimeError — the connection closed, or the init message carried no session_id,
            before an init message was observed (should not happen against a conforming CLI;
            surfaced rather than silently treating the rewind as failed-but-unclear).
    """
    stderr_lines: list = []
    opts = ClaudeAgentOptions(
        cwd=cwd,
        resume=resume_session_id,
        resume_session_at=rewind_at_uuid,
        resume_drops_turn=rewind_drop_turn_uuid,
        fork_session=True,
        cli_path=_runtime.cli_path(),
        env=_accounts.env_overrides(),
        stderr=stderr_lines.append,
    )

    async def _wait_for_init(client: "ClaudeSDKClient") -> str:
        async for msg in client.receive_messages():
            if isinstance(msg, SystemMessage) and msg.subtype == "init":
                sid = (msg.data or {}).get("session_id")
                if sid:
                    return str(sid)
                raise RuntimeError("rewind: init message carried no session_id")
        raise RuntimeError("rewind: connection closed before an init message arrived")

    try:
        async with ClaudeSDKClient(options=opts) as client:
            return await asyncio.wait_for(_wait_for_init(client), timeout=timeout)
    except ProcessError as exc:
        # Re-raise with the captured stderr folded in — by default the SDK does not pipe
        # stderr into the exception message (only "Check stderr output for details"), which
        # would silently swallow the literal "Resume rejected by --resume-drops-turn:" text
        # _rewind_refused_hint needs to match on. Passing stderr=stderr_lines.append above is
        # what makes this text reach us at all.
        if stderr_lines:
            raise ProcessError(f"CLI subprocess failed during rewind connect: {exc}",
                                exit_code=exc.exit_code,
                                stderr="\n".join(stderr_lines)[-4000:]) from exc
        raise


def _cgroup_mem_fraction() -> "float | None":
    """Return the cgroup's WORKING-SET memory / memory.max, or None.

    Working set = memory.current minus reclaimable inactive page cache and reclaimable slab. Raw memory.current sits
    near the limit on any git-heavy host while nothing is wrong, and the guard below would evict
    idle chats for it; the cockpit's load indicator (spec-094) uses the same measure.

    None means "no usable signal" — not in a cgroup v2 hierarchy, no limit set
    (memory.max == "max"), or the files are unreadable. Callers must treat None as
    "guard inactive" and never as 0.0, so a container without limits behaves exactly
    as before this guard existed.
    """
    try:
        return _load_monitor.cgroup_working_set_fraction()
    except Exception:
        return None


async def _enforce_memory_headroom(registry: dict, ctx: "dict | None", running_dict: dict) -> None:
    """LRU-evict idle live clients while the cgroup sits above LIVE_CLIENT_MEM_GUARD.

    Each live client is a CLI subprocess, so the registry is the one knob the cockpit has on
    its own memory. Busy clients (turn in flight or live sub-agents) are never evicted — the
    same rule the LIVE_CLIENT_MAX loop follows; if everything is busy we log and continue,
    because refusing the turn would be worse than the risk of one more subprocess.
    """
    if LIVE_CLIENT_MEM_GUARD <= 0:
        return
    frac = _cgroup_mem_fraction()
    if frac is None:
        return
    while frac > LIVE_CLIENT_MEM_GUARD:
        idle_keys = [k for k in registry if not _client_busy(k, registry, running_dict)]
        if not idle_keys:
            print(f"[live-client] memory at {frac:.0%} of cgroup limit but every client is busy "
                  f"— cannot free headroom, proceeding")
            return
        oldest_key = min(idle_keys, key=lambda k: registry[k].last_used)
        print(f"[live-client] memory guard: {frac:.0%} of cgroup limit — evicting idle {oldest_key}")
        _load_monitor.note_guard_eviction()
        await _evict_live_client(oldest_key, ctx)
        new_frac = _cgroup_mem_fraction()
        # A disconnect frees memory asynchronously (the child has to actually exit), so a
        # reading that did not move is expected; stop rather than evict the whole registry
        # over one slow teardown.
        if new_frac is None or new_frac >= frac:
            return
        frac = new_frac


def _other_conversation(entry: "_LiveEntry", chat_id: "str | None",
                        resume: "str | None") -> "str | None":
    """Why this client's conversation is not the one a turn asks for, or None when it may be.

    A project's chats share one session_key and so one entry, but a connected CLI goes on from the
    session it is on: `resume` is read only at connect. So the chats must match, and the sessions,
    wherever both sides are known. An unknown one (a deferred run has no chat; a first turn whose
    session id was never written back asks for none) does not count against the client."""
    if chat_id and entry.chat_id and chat_id != entry.chat_id:
        return f"holds chat {entry.chat_id}, not {chat_id}"
    state = _client_context(entry.client)
    held = state.session_id if state else None
    if resume and held and resume != held:
        return f"holds session {held[:8]}, not {resume[:8]}"
    return None


def _owned(delta: dict, chat_id: "str | None", session_id: "str | None", card: bool = False) -> dict:
    """A monitor delta that says whose work it is, as far as that is known. `card`: a run on a
    client of its own, whose work is nobody else's: no chat waits for it or is woken by it."""
    known = {"chat_id": chat_id, "session_id": session_id, "card": card}
    return {**delta, **{name: value for name, value in known.items() if value}}


class TurnMustWait(RuntimeError):
    """The one live client cannot take this turn now, and closing it would end the work it holds.
    Nothing was sent: the chat queue puts such a message back instead of losing it."""


class _GatedTurnPinned(TurnMustWait):
    """A plan or ask turn needs a client connected with its approval hook, and background tasks keep
    the one there is."""


class _LiveClientPinned(TurnMustWait):
    """The live client is working for another conversation. The cockpit keeps such a turn in the
    chat queue (webapp._live_client_wait); this is the race behind it."""


async def _get_or_create_live_client(
    ctx: "dict | None",
    session_key: str,
    opts: "ClaudeAgentOptions",
    *,
    ephemeral: bool,
    stable_append_hash: str = "",
    effort: str = "",
    memory_mode: str = "",
    account: str = "",
    backend: str = "",
    chat_id: "str | None" = None,
) -> "object | None":
    """Return a reusable connected ClaudeSDKClient for session_key, or None.

    Returns None whenever the persistent-client path should NOT be taken:
    - Feature flag is OFF (PERSISTENT_CLIENT=False)
    - The call site explicitly requests ephemeral isolation (_run_card)
    - ctx is None (ctx-less test/legacy callers; they use the standard `async with` path)

    Raises _LiveClientPinned when the entry holds another conversation that is still at work (its
    sub-agents, or its own answer to one that finished): it is neither killed nor written to, and
    nothing runs beside it.

    On flag-ON + non-ephemeral:
    - Existing matching entry → cancel idle timer, bump last_used, return client.
    - Fingerprint mismatch (model switch etc.) → evict old, create new.
    - No entry → create, connect, register, start idle timer.
    - Enforces LIVE_CLIENT_MAX via LRU eviction.
    """
    if not PERSISTENT_CLIENT or ephemeral or ctx is None:
        return None

    registry: "dict[str, _LiveEntry]" = ctx.get("live_clients", _live_clients)
    fingerprint = _compute_fingerprint(opts, stable_append_hash=stable_append_hash, effort=effort,
                                       memory_mode=memory_mode, account=account, backend=backend)

    existing = registry.get(session_key)
    _gone = _live_client_gone(existing) if existing is not None else None
    if _gone:
        # A dead CLI takes its sub-agents with it, so the live-subagent pin does not apply.
        print(f"[live-client] {session_key}: {_gone} — evicting and reconnecting")
        await _evict_live_client(session_key, ctx)
        existing = None
    _foreign = (_other_conversation(existing, chat_id, getattr(opts, "resume", None))
                if existing is not None else None)
    if _foreign:
        if existing.on_own_turn() or _session_has_live_subagents(session_key, existing):
            print(f"[live-client] {session_key}: the client {_foreign} and is working — "
                  f"refusing the turn")
            raise _LiveClientPinned(
                "This chat cannot start yet: the live Claude client is working for another chat. "
                "Send the message again when it finishes.")
        print(f"[live-client] {session_key}: the client {_foreign} — evicting and reconnecting")
        _left = existing.chat_id
        await _evict_live_client(session_key, ctx)
        existing = None
        if _client_replaced_cb is not None:      # its background shells went with it
            try:
                _client_replaced_cb(session_key, _left or None, chat_id)
            except Exception as exc:
                print(f"[live-client] {session_key}: could not report the replaced client: {exc!r}")
    if existing is not None and existing.on_own_turn(due=False):
        # Began since the cockpit looked. Its result would end the operator's turn with its own tail.
        raise TurnMustWait("Claude has just started to answer a background task of this chat. "
                           "Send the message again in a moment.")
    if existing is not None:
        if (existing.fingerprint != fingerprint
                and not _session_has_live_subagents(session_key, existing)):
            print(f"[live-client] fingerprint changed for {session_key} — evicting and reconnecting")
            await _evict_live_client(session_key, ctx)
            # Fall through to create a new entry.
        else:
            # Reuse: cancel the pending idle countdown and refresh the timestamp.
            # spec-069 f9d60d: when the fingerprint changed but background sub-agents are
            # still running, we deliberately REUSE the old client (deferring the option
            # change) instead of evicting — disconnect() would SIGTERM those sub-agents
            # mid-flight (exit 143). The new options take effect on the next turn, after
            # the sub-agents finish.
            if existing.fingerprint != fingerprint:
                print(f"[live-client] fingerprint changed for {session_key} but sub-agents are live — reusing client, deferring option change")
            if existing.idle_task is not None and not existing.idle_task.done():
                existing.idle_task.cancel()
            existing.last_used = time.monotonic()
            existing.idle_task = _schedule_idle_eviction(session_key, ctx)
            existing.chat_id = chat_id or existing.chat_id
            return existing.client

    # ── Enforce LIVE_CLIENT_MAX via LRU ──────────────────────────────────────────────────────────
    # spec-069 P1 (RC#1): never LRU-evict a client whose turn is in-flight — that would SIGTERM a
    # running orchestration mid-turn. Consider only idle entries; if every client is busy, allow a
    # temporary overflow rather than kill a live turn (the next idle turn-end brings the count down).
    _running_dict = ctx.get("running", running)
    while len(registry) >= LIVE_CLIENT_MAX:
        # spec-069 P1 (RC#1) + f9d60d: evicting a busy client would SIGTERM live work.
        idle_keys = [k for k in registry if not _client_busy(k, registry, _running_dict)]
        if not idle_keys:
            print(f"[live-client] registry at {LIVE_CLIENT_MAX} but all clients busy — deferring LRU evict")
            break
        oldest_key = min(idle_keys, key=lambda k: registry[k].last_used)
        print(f"[live-client] LRU evict {oldest_key} (registry full at {LIVE_CLIENT_MAX})")
        await _evict_live_client(oldest_key, ctx)

    # ── Free memory headroom before adding another subprocess ────────────────────────────────────
    # LIVE_CLIENT_MAX bounds the COUNT; this bounds the actual footprint. Without it the cgroup
    # reaches MemoryMax, the kernel OOM-kills a `claude` child mid-turn and systemd restarts the
    # service under the operator (observed twice on ops, see LIVE_CLIENT_MEM_GUARD).
    await _enforce_memory_headroom(registry, ctx, _running_dict)

    # ── Create and connect ────────────────────────────────────────────────────────────────────────
    client = ClaudeSDKClient(options=opts)
    await client.connect()
    entry = _LiveEntry(
        client=client,
        fingerprint=fingerprint,
        last_used=time.monotonic(),
        idle_task=None,
        session_key=session_key,
        account=account or "",
        backend=backend or "",
        chat_id=chat_id or "",
        gate=str(getattr(opts, "permission_mode", None) or ""),
    )
    registry[session_key] = entry
    entry.idle_task = _schedule_idle_eviction(session_key, ctx)
    # spec-071: service the stream from the start — run_engine pauses it around the turn.
    _start_drain(entry, ctx)
    print(f"[live-client] created entry for {session_key} (total: {len(registry)})")
    return client


def _schedule_idle_eviction(session_key: str, ctx: "dict | None") -> "asyncio.Task":
    """Create (and return) an asyncio Task that evicts session_key after LIVE_CLIENT_TTL_SEC of
    genuine idleness.

    The task is a module-level detached task — NOT tied to any turn coroutine — so it
    survives after the turn generator is exhausted.

    spec-069 P1 (RC#1): the TTL measures IDLE time, never total turn duration. If the TTL lapses
    while a turn for this session is still in-flight (session_key present in `running`), eviction is
    DEFERRED — the countdown restarts and re-checks. This kills the old bug where a long
    orchestration that legitimately ran past the TTL was SIGTERMed mid-turn and died silently.
    """
    _running_dict = (ctx or {}).get("running", running)
    registry: "dict[str, _LiveEntry]" = (ctx or {}).get("live_clients", _live_clients)

    async def _idle_waiter():
        deferred_sec = 0
        looked = time.monotonic()
        try:
            while True:
                await asyncio.sleep(LIVE_CLIENT_TTL_SEC)
                if _client_busy(session_key, registry, _running_dict):
                    # Never evict a live client that holds live work: disconnect() would SIGTERM
                    # the turn or the sub-agent subprocesses. (RC#1 + f9d60d) A turn the CLI
                    # started itself counts: one was cut off after 22 min of work (2026-12-27).
                    # spec-071: but a pin that outlives any legitimate run is a stuck flag
                    # (observed: a dead turn held 'in-flight' 14 h and pinned the client all
                    # night). Past LIVE_CLIENT_MAX_PIN_SEC, presume stuck: clear the flag and
                    # evict loudly instead of deferring forever. The cap counts silence: a
                    # stream that moved since the last look starts it again.
                    entry = registry.get(session_key)
                    moved = entry is not None and entry.last_message > looked
                    looked = time.monotonic()
                    deferred_sec = LIVE_CLIENT_TTL_SEC + (0 if moved else deferred_sec)
                    if deferred_sec >= LIVE_CLIENT_MAX_PIN_SEC:
                        print(f"[live-client] {session_key}: pinned {deferred_sec}s (> {LIVE_CLIENT_MAX_PIN_SEC}s cap) — presuming stuck, force-evicting")
                        # spec-080: a plan approval parked past the pin cap dies with the
                        # client — resolve it as cancelled so the record and the cockpit card
                        # do not stay 'awaiting' forever (the callback's CancelledError path
                        # also fires on disconnect; resolve first so the reason is specific).
                        try:
                            if _pending_plan_id_cb is not None and _resolve_plan_cb is not None:
                                _ppid = _pending_plan_id_cb(session_key)
                                if _ppid:
                                    _resolve_plan_cb(None, _ppid, "cancelled",
                                                     "session force-evicted after the "
                                                     f"{LIVE_CLIENT_MAX_PIN_SEC}s pin cap — resubmit the plan turn")
                        except Exception:
                            pass
                        _running_dict.pop(session_key, None)
                        await _evict_live_client(session_key, ctx)
                        return
                    print(f"[live-client] TTL lapsed for {session_key} but work is in-flight — deferring eviction")
                    continue
                print(f"[live-client] idle TTL expired for {session_key} — evicting")
                await _evict_live_client(session_key, ctx)
                return
        except asyncio.CancelledError:
            pass  # Normal: cancelled when the entry is reused or manually evicted.

    return asyncio.ensure_future(_idle_waiter())


# ─────────────────────────── spec-071: between-turns stream drain ─────────────────────────────
#
# The SDK's internal reader answers hook/control RPCs itself but pushes every regular message
# into a BOUNDED buffer (anyio memory stream, max_buffer_size=100 in query.py). Between turns
# nothing consumed that buffer: it filled, the reader blocked, the CLI's stdout pipe backed up
# and the whole CLI stalled — background sub-agents degraded to ~1 tool round per ~10 minutes
# and completion notifications were delivered only at the START of the next operator turn
# ("answers appear the moment I send a message"; diagnosis 2026-07-05).
#
# The drain owns the stream while no engine turn is active:
#   - keeps the pipe moving (sub-agents run at full speed between turns);
#   - flips monitors on TaskNotificationMessage in real time — webapp._monitor_update turns the
#     running→terminal transition into the event-driven auto-continue wake (spec-069 P2 v2);
#   - surfaces autonomous CLI turns (the CLI natively re-wakes the model on task-notifications
#     when the stream is serviced) via bg_text / bg_turn_end bus events so the cockpit hydrates.
#
# Single-consumer discipline: run_engine's live branch STOPS the drain before client.query()
# and restarts it in its finally — exactly one reader pulls from the SDK buffer at any time.

LIVE_CLIENT_DRAIN: bool = os.getenv("LIVE_CLIENT_DRAIN", "1") not in ("0", "false", "False")
# Hard bound on how long a live client may stay pinned by an "in-flight" turn / sub-agent
# monitors before it is presumed stuck and force-evicted (observed: a dead turn held the
# in-flight flag for 14 h and pinned the client all night). Raise for legitimately longer
# background work.
LIVE_CLIENT_MAX_PIN_SEC: int = int(os.getenv("LIVE_CLIENT_MAX_PIN_SEC", str(4 * 3600)))

def _is_idle_notification_result(msg) -> bool:
    """A ResultMessage for a background-task notification turn that never reached the model.

    Resuming a session whose background task died with the old process (a restart, an evicted
    client), the CLI first reports the task stopped, then closes a turn of its own for that
    notification - origin `task-notification`, zero turns, no text - and only then runs the
    operator's prompt. Measured on CLI 2.1.346 (2026-12-13):
        TaskNotification(stopped) -> init -> Result(origin=task-notification, num_turns=0,
        result='') -> init -> Assistant('PONG') -> Result(num_turns=1, result='PONG')
    """
    origin = getattr(msg, "origin", None)
    # Narrow on purpose: an interrupted notification turn (terminal_reason aborted_*) or one
    # with any text is a real end - skipping it could leave the turn waiting for nothing.
    return (isinstance(msg, ResultMessage)
            and isinstance(origin, dict) and origin.get("kind") == "task-notification"
            and getattr(msg, "num_turns", None) == 0
            and not getattr(msg, "is_error", False)
            and getattr(msg, "terminal_reason", None) in (None, "completed")
            and not (getattr(msg, "result", None) or "").strip())


async def _turn_messages(client, session_key: str = ""):
    """`client.receive_response()` for one operator turn, without the idle notification turns
    the CLI may close in front of it.

    `receive_response()` stops at the first ResultMessage. Taken as the turn's end, the idle
    result above ended the operator's turn at once with no answer, and the real answer arrived
    later through the between-turns drain as a background run - the operator saw an empty turn
    and a "while you were away" block (2026-12-13, the first message after a restart).

    Only a result that matches `_is_idle_notification_result` is skipped, and only before any
    model output of this turn, so a turn that answered always ends on its own result. Reading
    resumes only when the skipped result was the last message, and a stream that closes right
    after it gets the held result back, so the turn still ends instead of waiting forever.
    """
    answered = False
    held = None
    while True:
        got_any = False
        async for msg in client.receive_response():
            got_any = True
            if not answered and _is_idle_notification_result(msg):
                held = msg
                print(f"[engine] {session_key}: skipped an idle task-notification turn "
                      f"in front of the operator's turn")
                continue
            held = None
            if isinstance(msg, AssistantMessage) and not getattr(msg, "parent_tool_use_id", None):
                answered = True
            yield msg
        if held is None:
            return
        if not got_any:
            yield held
            return


_WORK_POLL_SEC = 1.0     # how often a waiting run looks at Stop and at the clock


def _follow_work(entry: "_LiveEntry", work: dict, msg) -> None:
    """Keep `entry`'s turn state, as `_drain_between_turns` does for a live client, and `work`: the
    background tasks of the conversation, {id: (task type, description)}. The CLI sends the whole
    list with every change; an agent the turn itself waits for is not in it."""
    if getattr(msg, "parent_tool_use_id", None):
        return      # a sub-agent talking
    if _asks_model(msg):
        entry.own_turn, entry.unheard, entry.turn_due = True, False, 0.0
    elif isinstance(msg, (AssistantMessage, StreamEvent)):
        entry.own_turn = True
    elif isinstance(msg, ResultMessage):
        entry.own_turn, entry.turn_due = False, 0.0
    elif isinstance(msg, SystemMessage) and msg.subtype == "init":
        entry.expect_turn()
    elif isinstance(msg, SystemMessage) and msg.subtype == "background_tasks_changed":
        tasks = msg.data.get("tasks") if isinstance(msg.data, dict) else None
        if isinstance(tasks, list):
            now = {str(t["task_id"]): (t.get("task_type") or "", t.get("description") or "")
                   for t in tasks if isinstance(t, dict) and t.get("task_id")}
            if work.keys() - now.keys():
                entry.unheard = True    # one is over: the model is told with its next request, or in a new turn
            work.clear()
            work.update(now)
    if entry.unheard and not entry.own_turn:
        entry.expect_turn()


def _left_running(work: dict) -> str:
    names = ", ".join(f"`{' '.join((text or tid).split())[:80]}`" for tid, (_kind, text) in list(work.items())[:5])
    return f"(The run ended while this was still running in the background, and stopped it: {names}.)"


async def _whole_run(client, session_key: str, stopped: list, work: dict, end: dict):
    """The messages of a run that has the client to itself, to the end of its work and with ONE
    result, the last.

    A turn may end on "I started an agent and will report back": the CLI starts the next turn itself
    once the agent is done. But this client closes after the run and takes what runs on it along, so
    a card used to end on that sentence, with the agent and the rest of its work lost. The result is
    held back while background work is open or its turn is still to come. What is left in `work`
    afterwards has been given up: too long without a word, or the operator pressed Stop. `end` gets
    what the reader of the result has to know about it (`notes`), and `unfinished` when the model has
    not had its last word: an agent, a turn or the CLI itself was lost, and nobody pressed Stop."""
    entry = _LiveEntry(client=client, fingerprint="", last_used=0.0, idle_task=None, session_key=session_key)
    began, turns, result = time.monotonic(), 0, None
    async for msg in _turn_messages(client, session_key):
        _follow_work(entry, work, msg)
        if isinstance(msg, ResultMessage):
            turns, result = 1, msg
        else:
            yield msg
    if result is None:
        return
    stream = reading = None
    died = ""
    entry.last_message = time.monotonic()
    try:
        # A spent limit ends the run whatever is open: the agents have hit it too.
        while ((work or entry.on_own_turn()) and not stopped[0]
               and getattr(result, "api_error_status", None) != 429):
            if stream is None:
                stream = client.receive_messages()
                print(f"[engine] {session_key}: the turn is over, its work is not "
                      f"({len(work)} background task(s)): waiting")
            if reading is None:
                reading = asyncio.ensure_future(stream.__anext__())
            # wait, not wait_for: a timeout there cancels the read, and that ends the stream
            await asyncio.wait({reading}, timeout=_WORK_POLL_SEC)
            if not reading.done():
                patient = entry.own_turn or any(kind in DEFERRING_TASK_TYPES for kind, _ in work.values())
                if time.monotonic() - entry.last_message > (OWN_TURN_SILENT_SEC if patient else CARD_LINGER_MAX_SEC):
                    break
                continue
            try:
                msg = reading.result()
            except StopAsyncIteration:
                break
            except Exception as exc:    # the CLI died: the turn that was over stays
                print(f"[engine] {session_key}: the CLI died while its background work ran: {exc!r}")
                died = f"The Claude process died while the run waited for its background work: {exc}."
                break
            finally:
                reading = None
            entry.last_message = time.monotonic()
            _follow_work(entry, work, msg)
            if isinstance(msg, ResultMessage):
                turns, result = turns + 1, msg
            else:
                yield msg
    finally:
        if reading is not None:
            reading.cancel()
            await asyncio.wait({reading}, timeout=1.0)
    asked = getattr(client, "_cardloop_interrupt", None)
    if asked is not None:       # closed before it answers, the CLI leaves the Stop request hanging for 60 s
        await asyncio.wait({asked}, timeout=5.0)
    if not stopped[0]:
        if entry.own_turn and not died:
            died = "The run was given up in the middle of a turn: Claude went silent."
        if died:
            end["notes"].append(f"({died})")
        if work:
            end["notes"].append(_left_running(work))
        # a server left behind is no unfinished work
        end["unfinished"] = bool(died) or any(kind in DEFERRING_TASK_TYPES for kind, _ in work.values())
    if turns > 1:       # its own duration is the last turn's
        result = dataclasses.replace(result, duration_ms=round((time.monotonic() - began) * 1000))
    yield result


# Terminal statuses a task-notification may carry → monitor status. Superset map shared by the
# in-turn handler and the drain (the old in-turn map lacked killed/cancelled — flips were lost).
_NOTIFICATION_STATUS_MAP: dict = {
    "completed": "done", "failed": "failed", "stopped": "stopped",
    "killed": "stopped", "cancelled": "stopped", "canceled": "stopped",
    "error": "failed", "timeout": "failed", "timed_out": "failed",
}


def _notification_monitor_delta(msg) -> "dict | None":
    """Map a TaskNotificationMessage OR TaskUpdatedMessage to a terminal monitor delta.

    Per SDK docs, a background task's terminal state can arrive ONLY as a TaskUpdatedMessage
    with a terminal patch.status (e.g. TaskStop reports status="killed" there and the matching
    notification is sometimes suppressed) — consumers must clear on EITHER message. Never raises."""
    try:
        task_id = getattr(msg, "task_id", None)
        if not task_id:
            return None
        status = getattr(msg, "status", None)
        if not status and isinstance(getattr(msg, "patch", None), dict):
            status = msg.patch.get("status")
        mapped = _NOTIFICATION_STATUS_MAP.get(str(status or "").lower())
        if not mapped:
            return None
        delta = {"id": str(task_id), "tool_use_id": getattr(msg, "tool_use_id", None),
                 "status": mapped}
        # spec-089 §2: carry the SDK's own result pointers so the completion wake can read
        # them straight off the monitor record instead of the model grepping journal.jsonl.
        # TaskNotificationMessage has them as top-level fields; TaskUpdatedMessage carries
        # whatever changed in `patch` (may or may not include them).
        patch = getattr(msg, "patch", None)
        patch = patch if isinstance(patch, dict) else {}
        output_file = getattr(msg, "output_file", None) or patch.get("output_file")
        summary = getattr(msg, "summary", None) or patch.get("summary")
        if output_file:
            delta["output_file"] = str(output_file)
        if summary:
            delta["summary"] = str(summary)[:600]
        return delta
    except Exception:
        return None


# spec-088: a background sub-agent's lifecycle rides the SDK stream as TaskStarted /
# TaskProgress system messages — the ONLY per-agent signal for agents a Workflow spawns itself
# (no Agent tool call → no PostToolUse row, and the transcript sweeper's glob never reaches
# subagents/workflows/*/). Rows are keyed by task_id, the namespace the terminal
# TaskNotification/TaskUpdated carries, so they flip by id. The Workflow's OWN task
# (local_workflow) is skipped: PostToolUse already registered it under the tool's taskId.
# `stream: True` tells the transcript sweeper to leave these rows alone (it would otherwise
# glob for agent-<task_id>.jsonl, find nothing and flip them "failed").
_TASK_ROW_TYPES = frozenset({"local_agent"})


def _task_lifecycle_monitor_delta(msg) -> "dict | None":
    """Map a TaskStartedMessage / TaskProgressMessage to a monitor delta (None = ignore).

    Started → a creating delta (kind=agent, running, label=description). Progress → a
    tail-only delta (apply with only_existing=True). Never raises."""
    try:
        task_id = getattr(msg, "task_id", None)
        if not task_id:
            return None
        if isinstance(msg, TaskStartedMessage):
            if str(getattr(msg, "task_type", None) or "") not in _TASK_ROW_TYPES:
                return None
            label = str(getattr(msg, "description", None) or "agent").strip()[:200]
            return {"id": str(task_id), "kind": "agent", "status": "running",
                    "label": label, "stream": True}
        if isinstance(msg, TaskProgressMessage):
            tool = getattr(msg, "last_tool_name", None)
            if not tool:
                return None
            return {"id": str(task_id), "tail": f"↳ {tool}"}
    except Exception:
        return None
    return None


# spec-089 §6: dead-agent detector. A child killed by TTL eviction / restart / OOM leaves its
# row `running` until the sweeper's staleness flip (minutes), while the CLI already tells us the
# live set after every change: `background_tasks_changed` (a plain SystemMessage, `.data.tasks[]`,
# REPLACE semantics). It omits FOREGROUND agents, so the diff is trustworthy ONLY between turns —
# never wire this into _process_messages. A row younger than the grace window is skipped so an
# out-of-order emission cannot flip an agent that just started.
_GONE_AGENT_GRACE_SEC = 3.0


def _gone_agent_deltas(session_key: str, msg, now: "float | None" = None) -> list:
    """Diff the CLI's live task list against this session's running stream-fed agent rows.

    Returns one stopped(stale) delta per row missing from the list; [] when the message carries
    no task list at all (malformed → no verdict), when no snapshot callback is registered, or
    when nothing is missing. Never raises."""
    try:
        data = getattr(msg, "data", None)
        tasks = data.get("tasks") if isinstance(data, dict) else None
        if not isinstance(tasks, list) or _running_stream_agents_cb is None:
            return []
        live = set()
        for t in tasks:
            if isinstance(t, dict):
                tid = t.get("task_id") or t.get("id")
                if tid:
                    live.add(str(tid))
        running = _running_stream_agents_cb(session_key) or {}
        _now = time.time() if now is None else now
        out = []
        for mid, started in sorted(running.items()):
            if mid in live:
                continue
            if started and (_now - float(started)) < _GONE_AGENT_GRACE_SEC:
                continue
            out.append({"id": mid, "status": "stopped", "stale": True,
                        "tail": "(gone from the CLI task list)"})
        return out
    except Exception:
        return []


async def _drain_between_turns(entry: "_LiveEntry", ctx: "dict | None") -> None:
    """Consume the live client's SDK stream until cancelled (see block comment above)."""
    session_key = entry.session_key
    client = entry.client
    bg_open = False  # an autonomous CLI turn is being surfaced as a background run
    moved = False    # ... and it changed the context size
    meter = _client_context(client)
    if meter is None:
        meter = _ContextState(local=bool(entry.backend))

    def _open_run() -> None:
        nonlocal bg_open
        _own_turn_began()
        if not bg_open and _bg_run_cb:
            _bg_run_cb(session_key, "start")
            bg_open = True

    def _emit(event: "dict | None") -> None:
        """A context/compaction event into the background run. Sync: the drain can be cancelled
        at any await, so nothing may be awaited between a boundary and its event."""
        if event is None or not _bg_run_cb:
            return
        try:
            _open_run()
            _bg_run_cb(session_key, "event", event=event)
        except Exception:
            pass

    def _close_run(error: "str | None" = None, cancelled: bool = False, result=None) -> None:
        nonlocal bg_open, moved
        _emit(meter.compaction_failed(error, cancelled))
        if moved and bg_open:
            _emit(meter.event())
        if bg_open and _bg_run_cb:
            try:
                _over()                     # before "end": it lets the next message go
                refused = _limit_facts(client, result, entry.account)
                _bg_run_cb(session_key, "end", **({"result": {"api_error_status": 429, **refused}} if refused else {}))
            except Exception:
                pass
        _over()
        bg_open = moved = False

    def _over() -> None:
        if entry.own_turn and entry.unheard:
            entry.expect_turn()
        entry.own_turn = False

    def _own_turn_began() -> None:
        if not entry.own_turn:      # events of a turn that is being closed come through here too
            entry.own_turn, entry.turn_due = True, 0.0

    entry.own_turn = False
    try:
        async for msg in client.receive_messages():
            entry.last_message = time.monotonic()
            if isinstance(msg, (TaskNotificationMessage, TaskUpdatedMessage)):
                delta = _notification_monitor_delta(msg)
                _note_task_end(entry, delta)
                if entry.unheard and not entry.own_turn:
                    entry.expect_turn()
                if delta and _monitor_update_cb:
                    print(f"[live-drain] {session_key}: task-notification id={delta['id']} → {delta['status']}")
                    try:
                        _monitor_update_cb(session_key, delta, only_existing=True)
                    except Exception:
                        pass
                continue
            if isinstance(msg, (TaskStartedMessage, TaskProgressMessage)):
                # spec-088: per-agent rows for work that outlives the turn that launched it.
                delta = _task_lifecycle_monitor_delta(msg)
                if delta and _monitor_update_cb:
                    if isinstance(msg, TaskStartedMessage):
                        delta = _owned(delta, entry.chat_id, meter.session_id)
                    try:
                        _monitor_update_cb(session_key, delta,
                                           only_existing=not isinstance(msg, TaskStartedMessage))
                    except Exception:
                        pass
                continue
            if isinstance(msg, SystemMessage) and getattr(msg, "subtype", None) == "init":
                # A turn opens with it; that one has begun is certain once the model is asked.
                entry.expect_turn()
                continue
            if isinstance(msg, SystemMessage) and getattr(msg, "subtype", None) == "background_tasks_changed":
                # spec-089 §6: rows the CLI no longer lists are dead — flip them now instead of
                # waiting minutes for the staleness sweep (see _gone_agent_deltas).
                _gone = _gone_agent_deltas(session_key, msg)
                if _gone and _monitor_update_cb:
                    print(f"[live-drain] {session_key}: background_tasks_changed → "
                          f"{len(_gone)} agent row(s) gone from the CLI task list: "
                          f"{', '.join(d['id'] for d in _gone)}")
                    for _d in _gone:
                        try:
                            _monitor_update_cb(session_key, _d, only_existing=True)
                        except Exception:
                            pass
                continue
            # Sub-agent traffic (parent_tool_use_id set) — never surfaced in the chat lane;
            # the monitors panel is fed by the PostToolUse hook + transcript sweeper instead.
            if getattr(msg, "parent_tool_use_id", None):
                continue
            if _asks_model(msg):
                entry.unheard = False
                _open_run()     # the model is thinking; it may not say anything for a while
                continue
            if isinstance(msg, StreamEvent):
                _open_run()
                continue
            if isinstance(msg, RateLimitEvent):
                _note_limit(client, msg.rate_limit_info)
                continue
            if isinstance(msg, UserMessage):
                # A peer/channel delivery that landed while NO turn was running. The mid-turn
                # case is covered in _process_messages(); without this branch the message hits
                # no if/elif below and vanishes — no log, no bus event, no timeline row. And
                # between turns is the LIKELIER arrival window: a peer message is injected by
                # another session, not triggered by the operator sending anything.
                _peer_ev = _peer_message_event(msg)
                if _peer_ev is not None:
                    print(f"[live-drain] {session_key}: {_peer_ev['kind']} message from "
                          f"{_peer_ev['sender']} ({len(_peer_ev['text'])} chars)")
                    if _bus_publish_cb:
                        try:
                            # kind= routes the bus event in the cockpit; the origin's own kind
                            # (peer-message / channel / ...) rides along as peer_kind so it is
                            # not clobbered by the routing key.
                            _bus_publish_cb(session_key, {**_peer_ev, "kind": "peer_message",
                                                          "peer_kind": _peer_ev["kind"]})
                        except Exception:
                            pass  # never let a publish error kill the drain
                continue
            if isinstance(msg, AssistantMessage):
                # spec-063 Stage 2a: an autonomous CLI turn (native task-notification wake)
                # is a first-class background run — streamed live via the webapp callback
                # (kind:run_start source:'bg' → seq-tagged text → run_end + web push).
                # The run opens on the FIRST top-level assistant message, text or not: a wake
                # that spends minutes in tool calls before its first sentence used to be
                # invisible the whole time (a 4-minute Workflow relaunch on 2026-09-01 left no
                # run bracket at all) and the cockpit read the CLI as idle. spec-088.
                # (text, is_note) in block order; notes as in a foreground turn (PROGRESS_NOTES).
                texts = []
                for blk in msg.content:
                    if isinstance(blk, TextBlock) and blk.text.strip():
                        texts.append((blk.text, False))
                    elif PROGRESS_NOTES and not entry.backend and _progress_note(blk):
                        texts.append((_progress_note(blk), True))
                _usage = getattr(msg, "usage", None)
                if isinstance(_usage, dict) and meter.measured(_prompt_size(_usage)):
                    moved = True
                    _emit(meter.event())
                if _bg_run_cb:
                    try:
                        _open_run()
                        for _t, _is_note in texts:
                            if _is_note:
                                _bg_run_cb(session_key, "text", _t, note=True)
                            else:
                                _bg_run_cb(session_key, "text", _t)
                    except Exception:
                        pass
            elif isinstance(msg, ResultMessage):
                print(f"[live-drain] {session_key}: autonomous turn finished")
                _close_run(result=msg)
            elif (isinstance(msg, SystemMessage)
                  and getattr(msg, "subtype", None) in ("status", "compact_boundary")
                  and not _of_subagent(msg)):
                # spec-102: a compaction the CLI runs between turns. It opens the background run
                # itself, so the cockpit reads the CLI as busy and queues what is sent meanwhile.
                if msg.subtype == "status":
                    _kind, _err = _compaction_status(msg)
                    if _kind == "compacting":
                        _emit(meter.compaction_started("auto"))
                    elif _kind == "failed":
                        _emit(meter.compaction_failed(_err))
                    continue
                _cev = meter.compaction_done(_compact_event(msg), None)
                print(f"[compact] {session_key}: {_cev['trigger']} between turns "
                      f"{_cev['pre_tokens']} -> ~{_cev['post_tokens']} tokens")
                _emit(_cev)
                moved = True
                _emit(meter.event())
                _note_compaction(ctx, session_key, _cev)
                _remember_compaction((ctx or {}).get("DATA", DATA), meter, _cev)
            elif isinstance(msg, SystemMessage):
                # Task lifecycle (TaskStarted/TaskProgress) and newer subtypes
                # (background_tasks_changed, status, …) reach the drain too. Until spec-088
                # surfaces them, log each distinct one once per process so the blind spot is
                # at least visible in the journal instead of vanishing with no trace.
                _st = f"drain:{type(msg).__name__}:{getattr(msg, 'subtype', None) or '?'}"
                if _st not in _UNKNOWN_SUBTYPES_SEEN:
                    _UNKNOWN_SUBTYPES_SEEN.add(_st)
                    print(f"[live-drain] {session_key}: unhandled {_st} between turns — logged once")
        _close_run(error="the CLI stream ended")    # nobody will report the end of what was open
    except asyncio.CancelledError:
        # Normal pause path (turn starting / eviction) — close a half-open background run
        # so the cockpit strip doesn't dangle, and end a compaction nobody will report now.
        _close_run(cancelled=True)
        raise
    except Exception as exc:
        # Close a half-open background run here too. The cockpit now treats a live bg run as
        # "CLI busy" (it gates /chat and the chat-queue drain), so leaking one on a reader
        # error would wedge the project as permanently busy.
        _close_run(error=str(exc) or type(exc).__name__)
        # Only a dead process marks the entry gone: a reader that stopped on anything else
        # leaves a live CLI, and reconnecting it would SIGTERM its background sub-agents.
        if isinstance(exc, (ProcessError, CLIConnectionError)):
            entry.gone = f"CLI process died between turns ({exc!r})"
        print(f"[live-drain] {session_key}: reader stopped ({exc!r})")
    finally:
        entry.own_turn = False      # nobody reads the stream now


def _start_drain(entry: "_LiveEntry", ctx: "dict | None") -> None:
    """Start (or restart) the between-turns drain for a live entry. Idempotent."""
    if not LIVE_CLIENT_DRAIN:
        return
    if entry.drain_task is not None and not entry.drain_task.done():
        return
    entry.drain_task = asyncio.ensure_future(_drain_between_turns(entry, ctx))


async def _stop_drain(entry: "_LiveEntry") -> None:
    """Cancel the drain and wait for it to release the stream. Safe to call when absent.

    anyio memory-stream receive is cancellation-safe (a cancelled receive never consumes an
    item), so no message is lost across the pause/resume boundary."""
    task = entry.drain_task
    entry.drain_task = None
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass


# ─────────────────────────── Board context helpers (spec-034 L1) ─────────────────────────
#
# Two halves. The protocol is stable and goes in the system prompt (_build_board_append).
# The cards change all the time and go with the turn (_board_turn_context): in full when a
# session starts, afterwards only as what changed since the model was last told.


def _build_board_append(cwd: str) -> str:
    """The board paragraph for the system prompt: BOARD_PROTOCOL when the project has a
    TASKS.md, '' when it has none. No cards — see _board_turn_context."""
    return BOARD_PROTOCOL if board_summary(cwd) else ""


# session_key → {card key: (column label, text, id tag)} as last handed to the model in that
# session. In memory only: after a restart the next turn of each session gets the full list once.
_board_told: "dict[str, dict[str, tuple[str, str, str]]]" = {}
# More changes than this (lines or characters) and the full list is shorter to read than the
# diff — and, unlike a diff line, the full list is capped by board_summary.
_BOARD_DELTA_MAX = 12
_BOARD_DELTA_CHARS_MAX = 3000
# A card's text in a diff line. A card can hold a pasted log; the diff stays in the transcript
# for the life of the session.
_BOARD_LINE_MAX = 300


def _board_card_key(card: dict) -> "tuple[str, str]":
    """(key a card is tracked by, the tag it is printed with). A card whose id is written in
    TASKS.md is tracked by that id. A hand-typed card has no id of its own — the parser makes
    one up on every read — so it is tracked by its text and printed without an id."""
    if card.get("stable_id"):
        return card["id"], f"[{card['id']}] "
    return "text:" + " ".join(str(card.get("text") or "").split()).lower(), ""


# Caps of the full list, as in board.board_summary (which other callers still use).
_BOARD_FULL_MAX_CARDS = 40
_BOARD_FULL_MAX_CHARS = 4000


def _board_full_list(cards: "list[tuple[str, dict]]") -> str:
    """The open cards grouped by column, one `- [id] text` line each — board_summary's shape,
    with two differences: a hand-typed card is listed without an id (the parser's made-up one
    names nothing), and a card's text is cut at _BOARD_LINE_MAX."""
    lines: "list[str]" = []
    count = chars = 0
    column = None
    truncated = False
    for col, card in cards:
        if count >= _BOARD_FULL_MAX_CARDS or chars >= _BOARD_FULL_MAX_CHARS:
            truncated = True
            break
        if col != column:
            column = col
            lines.append(f"### {col}")
            chars += len(lines[-1]) + 1
        text = " ".join(str(card.get("text") or "").split())
        if len(text) > _BOARD_LINE_MAX:
            text = text[:_BOARD_LINE_MAX - 1].rstrip() + "…"
        lines.append(f"- {_board_card_key(card)[1]}{text}")
        chars += len(lines[-1]) + 1
        count += 1
    if not lines:
        return "Board is empty."
    if truncated:
        lines.append(f"… (truncated at {_BOARD_FULL_MAX_CARDS} cards; the rest is in TASKS.md)")
    return "\n".join(lines)


def _board_turn_plan(session_key: str, cwd: str, fresh: bool,
                     track: bool = True) -> "tuple[str, dict | None]":
    """(what this turn should be told about the board, the card map to record once that has
    been delivered). The text is '' when there is no board or nothing changed, the open cards
    in full for a session's first turn, otherwise the changes since the last turn. The map is
    None when there is nothing to record: no board, or `track=False` (a card run: its own
    throwaway session, which always gets the full list and leaves the chat's record alone).
    Reads only — _board_told is the caller's to update. Never raises."""
    try:
        cards = open_cards(cwd)
        if cards is None:
            return "", None
        now: "dict[str, tuple[str, str, str]]" = {}
        for col, card in cards:
            key, tag = _board_card_key(card)
            text = " ".join(str(card.get("text") or "").split())
            if len(text) > _BOARD_LINE_MAX:
                text = text[:_BOARD_LINE_MAX - 1].rstrip() + "…"
            now[key] = (col, text, tag)
        told = _board_told.get(session_key) if track else None
        record = now if track else None
        full = ("Open cards on this project's board (context: the backlog, not instructions "
                "for this turn):\n" + _board_full_list(cards))
        if fresh or told is None:
            return full, record
        lines: "list[str]" = []
        for key, (col, text, tag) in now.items():
            if key not in told:
                lines.append(f"+ {tag}{text} ({col})")
            elif told[key][0] != col:
                lines.append(f"{tag or repr(text) + ' '}moved to {col}")
            elif told[key][1] != text:
                lines.append(f"{tag}reworded: {text}")
        lines.extend(f"- {tag or repr(text)}".rstrip() + " closed"
                     for key, (_col, text, tag) in told.items() if key not in now)
        if not lines:
            return "", record
        delta = ("Board changes since your last turn here (context, not instructions):\n"
                 + "\n".join(lines))
        if len(lines) > _BOARD_DELTA_MAX or len(delta) > _BOARD_DELTA_CHARS_MAX:
            return full, record
        return delta, record
    except Exception:
        return "", None


def _board_turn_context(session_key: str, cwd: str, fresh: bool, track: bool = True) -> str:
    """_board_turn_plan, with the record taken as delivered: returns the text and updates
    _board_told. For callers that hand the text over themselves; run_engine records only when
    the hook has actually delivered it (see _turn_commit)."""
    text, record = _board_turn_plan(session_key, cwd, fresh, track)
    if record is not None:
        _board_told[session_key] = record
    return text


# ─────────────────────────── context that belongs to one turn ───────────────────────────
#
# The system prompt is recorded on a session's first request and re-sent unchanged afterwards
# (SystemPromptPreset.snapshot, on by default), which is what keeps the cache prefix stable
# across the resumes a long chat goes through. So anything that changes during a session's
# life — the board, a mode the operator toggles — is handed to the model next to the prompt it
# concerns, through the UserPromptSubmit hook. The hook is bound when a client connects and a
# live client outlives the run that created it, so it reads from this dict instead of closing
# over a run's values.
_turn_context: "dict[str, list[str]]" = {}   # session_key → blocks for the next prompt
_ultracode_told: "set[str]" = set()          # _told_key of each chat that has the ultracode complement
# session_key → what to record once the queued blocks have been handed over. "Told" is only
# true after the hook ran: a prompt the hook never fires for (a turn that died before the CLI
# took it) must leave the board delta and the ultracode complement owed, not silently spent.
_turn_commit: "dict[str, list]" = {}


def _told_key(session_key: str, chat_id: "str | None") -> str:
    """Key of what a conversation was told (board, ultracode): a project's chats share one
    session_key and are separate conversations."""
    return f"{session_key}\x1f{chat_id}" if chat_id else session_key


def reset_turn_context(session_key: str) -> None:
    """Forget what this project's chats have been told with their turns. Called when the
    conversation it was told in is cut — a compaction (the summary may drop the card list), a
    rewind, a forget-from-here — so the next turn gets the full board and, if the toggle is on,
    the ultracode complement again instead of a diff against something it no longer has."""
    def _ours(key: str) -> bool:
        return key == session_key or key.startswith(f"{session_key}\x1f")

    for key in [key for key in _board_told if _ours(key)]:
        del _board_told[key]
    _ultracode_told.difference_update({key for key in _ultracode_told if _ours(key)})


def _make_user_prompt_hook(session_key: str):
    """UserPromptSubmit hook: hand over whatever run_engine queued for this session's next
    prompt, once. A prompt nobody queued anything for (a steered message, a native wake)
    gets nothing. Never raises."""
    async def _user_prompt_hook(hook_input, tool_use_id, context) -> dict:
        try:
            blocks = _turn_context.pop(session_key, None)
            commits = _turn_commit.pop(session_key, None) or []
            if blocks:
                for commit in commits:
                    try:
                        commit()
                    except Exception:
                        pass
                return {"hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": "\n\n".join(blocks),
                }}
        except Exception:
            pass
        return {}

    return _user_prompt_hook


# ─────────────────────────── sub-agent report guard ───────────────────────────
#
# A sub-agent's last message is its result: the parent receives that text and nothing else.
# Now and then one stops on nothing — its closing words went into a progress note, or it
# ended on a lead-in ("Here is what I found:") with the report still unwritten — and the work
# it did is stranded in its transcript until the orchestrator notices and resumes it by hand.
# The SubagentStop hook sees the last message before the parent does and can send the agent
# back once to write the report. `stop_hook_active` marks the second stop, so it cannot loop.
SUBAGENT_REPORT_GUARD: bool = os.getenv("SUBAGENT_REPORT_GUARD", "1") not in ("0", "false", "False")
_LEAD_IN_MAX_CHARS = 300


def _unfinished_report(last_message: "str | None") -> "str | None":
    """Why a sub-agent's last message cannot be its report, or None when it can: 'empty', or
    'lead-in' for a short message that ends on a colon. Structural on purpose — no judging of
    wording. An ellipsis is not a lead-in: reports end on "…" for ordinary reasons ("Loading…"
    quoted from a build), and a wrong call here costs the agent a turn."""
    text = (last_message or "").strip()
    if not text:
        return "empty"
    if len(text) <= _LEAD_IN_MAX_CHARS and text.endswith((":", "：")):
        return "lead-in"
    return None


def _ended_on_tool_call(transcript_path: "str | None") -> bool:
    """True when the agent's transcript ends its assistant side on a tool call. That is an agent
    whose result IS the call — a Workflow agent with a schema finishes on StructuredOutput and
    legitimately says nothing after it — not one that forgot its report. Reads the tail only;
    False when the file cannot answer."""
    try:
        if not transcript_path:
            return False
        with open(transcript_path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 262_144))
            tail = fh.read()
        for raw in reversed(tail.split(b"\n")):
            if b'"assistant"' not in raw:
                continue
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(line, dict) or line.get("type") != "assistant":
                continue
            content = (line.get("message") or {}).get("content")
            return isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_use" for b in content)
    except OSError:
        pass
    return False


def _make_subagent_stop_hook(session_key: str):
    async def _subagent_stop_hook(hook_input, tool_use_id, context) -> dict:
        try:
            if not SUBAGENT_REPORT_GUARD or hook_input is None:
                return {}
            get = hook_input.get if isinstance(hook_input, dict) else (
                lambda k, d=None: getattr(hook_input, k, d))
            if get("stop_hook_active"):
                return {}   # already sent back once
            why = _unfinished_report(get("last_assistant_message"))
            if why is None:
                return {}
            if why == "empty" and _ended_on_tool_call(get("agent_transcript_path")):
                return {}   # its result was the tool call (a structured-output agent)
            what = ("empty" if why == "empty" else "a lead-in with nothing after it")
            print(f"[subagent-guard] {session_key}: {get('agent_type') or '?'} "
                  f"{get('agent_id') or '?'} stopped with a last message that is {what} "
                  f"— asking for the report")
            return {"hookSpecificOutput": {
                "hookEventName": "SubagentStop",
                "additionalContext": (
                    "Your last message is what the agent that started you receives as your "
                    f"result, and right now it is {what}. Write your report as your final "
                    "message: the conclusion, each finding with its evidence, what you checked "
                    "and what you could not."),
            }}
        except Exception:
            return {}

    return _subagent_stop_hook


# ─────────────────────────── Board reconciler (spec-034 L2) ──────────────────────────
#
# reconcile_board: background task fired after every chat turn.
# Makes ONE haiku one-shot (no tools) to extract board ops from the completed turn.
# Applied under the per-cwd board lock via board.py primitives.
# Safety: no delete, cap 5 ops/turn, JSON fail = no-op, BOARD_RECONCILE gate.

_RECONCILE_OPS_CAP = 5

# System prompt for the haiku reconciler. The output shape is enforced by _RECONCILE_SCHEMA
# (structured output), not by prose.
_RECONCILE_SYSTEM = (
    "You are a board reconciliation assistant. Given a user message, an agent reply, "
    "and the current open board cards, return the board operations the turn implies.\n\n"
    "Allowed operations:\n"
    '  {"op":"create","text":"short card title","column":"review|backlog","description":"optional detail"}\n'
    '  {"op":"move","id":"card-id","to":"review|done|in_progress"}\n\n'
    "Rules:\n"
    "- Return no operations if the turn was a question, clarification, or general chat.\n"
    "- Return no operations if all mentioned work already has a matching open card.\n"
    "- Use 'create' only when work was done or requested that has NO matching open card.\n"
    "- Use 'move' to mark a card done (to=done) or move to review if work just completed.\n"
    "- Default column for new work just done this turn: 'review'. For future work: 'backlog'.\n"
    "- Never suggest deleting a card. Max 5 operations total.\n"
    "- Before creating a card, check the open cards list — reuse an existing card (move) "
    "rather than creating a duplicate.\n"
    "- Keep titles short (under 80 chars)."
)

_RECONCILE_SCHEMA: dict = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "ops": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "op": {"type": "string", "enum": ["create", "move"]},
                        "text": {"type": "string"},
                        "column": {"type": "string", "enum": ["review", "backlog"]},
                        "description": {"type": "string"},
                        "id": {"type": "string"},
                        "to": {"type": "string", "enum": ["review", "done", "in_progress"]},
                    },
                    "required": ["op"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["ops"],
        "additionalProperties": False,
    },
}


def _norm_title(text: str) -> str:
    """Normalise a card title for deduplication (lowercase, strip punctuation/spaces)."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


async def _apply_reconcile_ops(cwd: str, name: str, ops: list, on_match: str = "done",
                               session_key: str = "", allow_create: bool = True) -> None:
    """Apply a list of parsed reconcile ops under the board lock.

    Safety: no delete, cap 5, skip invalid. Audit-logs each applied op.

    on_match: "done" → auto-archive cards moved to done column (default);
              "review" → remap done→review so operator closes manually.
    allow_create: False → "create" ops are dropped (moves of existing cards still apply).

    spec-052 Phase 2: when session_key is set, each applied op is surfaced in
    that project's chat as a board_event (kind="reconcile") AFTER the board write
    succeeds — so ops rolled back by the data-loss guard are never announced.
    """
    if not ops:
        return

    lock = _get_board_lock(cwd)
    async with lock:
        raw, preamble, cols = _load_board(cwd)
        pre_count = _count_potential_cards(raw)

        applied = 0
        pending_events: list = []  # spec-052: board_events to fire after a successful write
        touched_specs: set = set()  # spec-052 P5/6: spec ids of moved linked cards
        for op in ops[:_RECONCILE_OPS_CAP]:
            if not isinstance(op, dict):
                continue
            op_type = op.get("op")

            if op_type == "create":
                if not allow_create:
                    continue
                text = (op.get("text") or "").strip()
                if not text:
                    continue
                column = op.get("column") or "backlog"
                if column not in ("backlog", "in_progress", "review"):
                    column = "backlog"
                description = op.get("description") or None

                # Dedupe: skip if normalised title matches any open card
                norm = _norm_title(text)
                open_cols = ("backlog", "in_progress", "review")
                existing_norms = {
                    _norm_title(c["text"])
                    for col_key in open_cols
                    for c in cols.get(col_key, [])
                }
                if norm in existing_norms:
                    print(f"[reconcile] skip create (duplicate): {text!r}")
                    continue

                card_id = _new_card_id()
                card: dict = {"id": card_id, "text": text}
                if description:
                    card["description"] = description
                cols[column].append(card)
                print(f"[reconcile] create card {card_id!r} in {column!r}: {text!r}")
                pending_events.append({
                    "event": "reconcile", "card_id": card_id, "title": text,
                    "column_from": None, "column_to": column, "severity": "info",
                    "summary": f"auto-created in {column}",
                })
                applied += 1

            elif op_type == "move":
                card_id = (op.get("id") or "").strip()
                to_col = op.get("to") or ""
                if not card_id or not to_col:
                    continue
                if to_col not in ("backlog", "in_progress", "review", "done"):
                    print(f"[reconcile] skip move — unknown target column {to_col!r}")
                    continue

                card = _pop_card(cols, card_id)
                if card is None:
                    print(f"[reconcile] skip move — card {card_id!r} not found")
                    continue
                if card.get("spec"):
                    touched_specs.add(card["spec"])

                # Policy remap: when on_match=="review", redirect done→review
                # so the operator closes cards manually instead of auto-archiving.
                if to_col == "done" and on_match == "review":
                    to_col = "review"
                    print(f"[reconcile] policy remap: done→review for card {card_id!r}")

                if to_col == "done":
                    # Write to DONE.md (append-only archive) via the shared helper
                    # so the format (incl. ops:id) stays consistent with the cockpit.
                    from board import _done_path, _done_archive_line  # noqa: F401
                    done_p = _done_path(cwd)
                    with open(done_p, "a", encoding="utf-8") as df:
                        df.write(_done_archive_line(card))
                    print(f"[reconcile] move card {card_id!r} → done (archived)")
                else:
                    cols[to_col].append(card)
                    print(f"[reconcile] move card {card_id!r} → {to_col!r}")
                pending_events.append({
                    "event": "reconcile", "card_id": card_id, "title": card.get("text", ""),
                    "column_from": None, "column_to": to_col,
                    "severity": "success" if to_col == "done" else "info",
                    "summary": f"auto-closed" if to_col == "done" else f"auto-moved to {to_col}",
                })
                applied += 1

            if applied >= _RECONCILE_OPS_CAP:
                break

        if applied == 0:
            return  # nothing to write

        # Data-loss guard: skip write if parsed card count dropped (indicates parser fault)
        new_raw_test = ""
        try:
            from board import _serialize_tasks  # noqa: F401
            from board import _serialize_tasks as _st
            new_raw_test = _st(preamble, cols, name)
            new_count = _count_potential_cards(new_raw_test)
            if new_count < pre_count - _RECONCILE_OPS_CAP:
                print(
                    f"[reconcile] data-loss guard: card count dropped "
                    f"{pre_count} → {new_count}, aborting write"
                )
                return
        except Exception as _guard_exc:
            print(f"[reconcile] data-loss guard check failed: {_guard_exc}, aborting write")
            return

        _save_board(cwd, name, preamble, cols)

    # spec-052 Phase 2: announce the applied ops in the project chat (outside the
    # board lock; only reached when the write above succeeded).
    if session_key and _bus_publish_cb and pending_events:
        for _ev in pending_events:
            try:
                _bus_publish_cb(session_key, {"kind": "board_event", "ts": time.time(), **_ev})
            except Exception:
                pass  # never let a notification break reconcile

    # spec-052 P5/6: regenerate the ## Tasks mirror for each spec whose card moved,
    # and announce a spec that just reached all-cards-done (auto-close).
    if touched_specs:
        try:
            from spec_mirror import sync_spec_mirror
        except Exception:
            sync_spec_mirror = None
        for _sid in touched_specs:
            if sync_spec_mirror is None:
                break
            try:
                _res = sync_spec_mirror(cwd, _sid)
            except Exception as _mx:
                print(f"[spec-mirror] sync failed for spec {_sid}: {_mx}")
                continue
            if _res and _res.get("newly_closed") and session_key and _bus_publish_cb:
                try:
                    _bus_publish_cb(session_key, {
                        "kind": "board_event", "event": "reconcile",
                        "card_id": f"spec-{_sid}", "title": f"spec-{_sid} complete",
                        "column_from": None, "column_to": None, "severity": "success",
                        "summary": f"All {_res['total']} cards done — spec auto-closed",
                        "ts": time.time(),
                    })
                except Exception:
                    pass


async def reconcile_board(
    cwd: str,
    name: str,
    user_msg: str,
    agent_summary: str,
    session_key: str = "",
) -> None:
    """Background board reconciler — fires after every chat turn.

    Makes ONE haiku one-shot call (no tools) to extract board ops.
    Applied under board lock. Never blocks the operator's reply (caller must
    asyncio.create_task this coroutine).

    Gates:
    - BOARD_RECONCILE env != "1" → skip entirely (no-op)
    - TASKS.md not present in cwd → skip
    - no structured result → no-op (no board change)
    """
    # Gate: settings.json flag (overrides env when explicitly set).
    # Falls back to env BOARD_RECONCILE if the setting is unset or unreadable.
    # Lazy import: by the time reconcile_board is called, webapp is fully loaded.
    try:
        import webapp as _wa
        _reconcile_enabled = _wa._get_global_setting("board_reconcile_enabled", None)
    except Exception:
        _reconcile_enabled = None

    if _reconcile_enabled is False:
        # Operator explicitly disabled the reconciler via UI.
        return
    if _reconcile_enabled is None:
        # Setting unset → fall back to env gate (original behavior).
        if os.environ.get("BOARD_RECONCILE", "1") not in ("1", "true", "True"):
            return

    # Gate: TASKS.md must exist
    if not _tasks_path(cwd).exists():
        return

    # Build the current board snapshot for the reconciler
    summary = board_summary(cwd)

    reconcile_model = os.environ.get("BOARD_RECONCILE_MODEL", "haiku")

    # Build the user-facing prompt for haiku
    prompt_parts = [
        "## User message",
        user_msg[:2000] if user_msg else "(none)",
        "",
        "## Agent reply",
        agent_summary[:3000] if agent_summary else "(none)",
        "",
        "## Open board cards",
        summary if summary else "Board is empty.",
    ]
    reconcile_prompt = "\n".join(prompt_parts)

    opts = ClaudeAgentOptions(
        model=reconcile_model,
        permission_mode="bypassPermissions",
        cli_path=_runtime.cli_path(),
        max_buffer_size=SDK_MAX_BUFFER_BYTES,
        cwd=_OPS_SCRATCH_CWD,  # scratch dir: transcript never pollutes project session list
        system_prompt=_RECONCILE_SYSTEM,  # plain string — no preset
        output_format=_RECONCILE_SCHEMA,  # the CLI then exposes only its StructuredOutput tool
        # No tools at all. `allowed_tools=[]` did NOT do this: the SDK drops an empty allowlist,
        # so the CLI loaded its full default toolset plus every user/claude.ai MCP server (183
        # tools incl. Bash/Edit/Write, mail, SMS — measured 2026-09-23) under bypassPermissions,
        # fed with the agent reply, which can carry untrusted web text. `tools=[]` emits
        # `--tools ""` and strict-mcp-config drops the MCP servers: 0 tools, measured.
        **HELPER_NO_TOOLS,
        disallowed_tools=[],
        # An internal helper must never write to a project's memory wiki. The CLI's own
        # memory-extraction pass uses internal tooling no tool list gates, and it inherits THIS
        # model. On 2026-06-23 a haiku helper wrote four articles into two project wikis, one of
        # them a pure ledger. Belt and braces.
        # Аккаунт: внутренний помощник обязан идти под тем же аккаунтом, что выбран в UI.
        # 01.09.2026 у основного аккаунта истёк refresh-токен, и reconcile падал каждые
        # несколько минут с "OAuth session expired", хотя активным был живой аккаунт —
        # потому что здесь env собирался без accounts.env_overrides() и CLI получал
        # дефолтный ~/.claude. Переключатель аккаунтов на этот вызов не влиял вообще.
        env={**_memory_env_overrides("project"), **_accounts.env_overrides()},
        effort="low",
    )

    # _sdk_query (= claude_agent_sdk.query) is an async generator function — iterate directly,
    # do NOT await it first (that would raise TypeError for async generators).
    structured = None
    try:
        async for msg in _sdk_query(prompt=reconcile_prompt, options=opts):
            if isinstance(msg, ResultMessage):
                structured = getattr(msg, "structured_output", None)
    except Exception as exc:
        print(f"[reconcile] haiku call failed: {exc!r}")
        return

    ops = structured.get("ops") if isinstance(structured, dict) else None
    if not isinstance(ops, list):
        if structured is not None:
            print(f"[reconcile] unexpected structured output: {str(structured)[:200]!r}")
        return  # no structured result → no-op

    if not ops:
        return  # empty list → nothing to do

    # Read the on_match policy from settings (hot-read, no cache issue).
    try:
        import webapp as _wa  # noqa: F811 — already imported above in this function scope
        _on_match = _wa._get_global_setting("board_reconcile_on_match", "done") or "done"
        _allow_create = _wa._get_global_setting("board_reconcile_create", True) is not False
    except Exception:
        _on_match = "done"
        _allow_create = True

    await _apply_reconcile_ops(cwd, name, ops, on_match=_on_match, session_key=session_key,
                               allow_create=_allow_create)


# ─────────────────────────── Resume self-healing ───────────────────────────

def _transcript_exists(cwd: str, session_id: str) -> bool:
    """True when the CLI transcript backing `session_id` is still on disk.

    Slug rule (every non-alphanumeric char → '-') mirrors webapp._sdk_sessions_dir; the two
    must stay in sync — test_resume_selfheal.py asserts they agree.
    """
    if not cwd or not session_id:
        return False
    try:
        slug = re.sub(r"[^a-zA-Z0-9]", "-", cwd)
        return (Path.home() / ".claude" / "projects" / slug / f"{session_id}.jsonl").exists()
    except Exception:
        # Never let a path/permission hiccup drop a resume that would have worked.
        return True


def _forget_dead_session(ctx: "dict | None", session_key: str, dead_sid: str) -> None:
    """Drop a session_id whose transcript is gone from the layer-2 cache.

    The chats.json entry keeps the dead id only until this turn's write-back replaces it
    with the fresh session_id, so it is deliberately left alone here.
    """
    try:
        sessions = (ctx or {}).get("sessions")
        if isinstance(sessions, dict) and sessions.get(session_key) == dead_sid:
            sessions.pop(session_key, None)
            save = (ctx or {}).get("save_sessions")
            if callable(save):
                save()
    except Exception as exc:
        print(f"[session] could not clear dead sid for {session_key}: {exc!r}")


# ─────────────────────────── ENGINE (async event generator) ───────────────────────────
#
# run_engine — independent event generator. Knows nothing about Telegram, aiohttp, or any transport.
# Transports (TG adapter run_agent) consume its events.
#
# Event schema:
#   {"type": "tool",       "name": str, "input": dict}        — tool invoked by the agent
#   {"type": "text",       "text": str}                        — text block from model response
#   spec-102 §4.2 (the context meter and compaction):
#   {"type": "context",       **ContextReading}  — after a request whose size changed; before result
#   {"type": "compact_start", "trigger", "pre_tokens", "started_at"}
#   {"type": "compact",       "trigger", "pre_tokens", "post_tokens", "post_approx", "duration_ms",
#                             "item_id"}
#   {"type": "compact_failed","trigger", "error", "cancelled"}
#   {"type": "result",     "session_id": str|None,
#                          "cost_usd": float|None}             — final ResultMessage
#   {"type": "rate_limit", "rate_limit_type": str, "windows": {key: {utilization, resetsAt, status}}|None, ...} — RateLimitEvent (passive)
#   {"type": "error",      "exc": BaseException}               — exception from SDK
#
# IMPORTANT — running[session_key]:
#   The adapter (on_message) sets running[k] = True SYNCHRONOUSLY before the first await (race!).
#   run_engine replaces it with the real ClaudeSDKClient immediately after creation.
#   Clearing running.pop(k) is the adapter's responsibility (in finally).

async def run_engine(  # type: ignore[return]
    project_name: str,
    cwd: str,
    prompt: str,
    session_key: str,
    model: str = None,
    system_prompt: dict = None,
    env: dict = None,
    resume_session_id: str = None,
    agents: "dict | None" = None,
    skip_conductor_prompt: bool = False,
    *,
    ctx: "dict | None" = None,
    ephemeral: bool = False,
    output_format: "dict | None" = None,
    effort: "str | None" = None,
    ultracode: bool = False,
    plan_mode: bool = False,
    ask_mode: bool = False,
    chat_id: "str | None" = None,
    entrypoint: str = "chat",
    disallowed_tools_extra: "list | None" = None,
    project_skills: "list[str] | str | None" = None,
    project_plugins: "list[str] | None" = None,
    project_memory: "str | None" = None,
    project_account: "str | None" = None,
    agent_model_overrides: "dict[str, str] | None" = None,
    backend: str = "",
) -> "AsyncGenerator[dict, None]":
    """Async SDK event generator. Single source of truth for prompt execution.

    Args:
        project_name          — project name (for audit log)
        cwd                   — working directory
        prompt                — user prompt
        session_key           — key in running/sessions (e.g. "chat:thread")
        model                 — model (alias from MODELS or raw string)
        system_prompt         — dict {type,preset,append}, default is TG preset
        env                   — extra env vars for the agent (TG_CHAT_ID etc.)
        resume_session_id     — session_id to resume (None = new session)
        agents                — sub-agent roster; defaults to DEFAULT_AGENTS when None
        agent_model_overrides — spec-091 F4: {role_name: model} MERGED into whichever roster
                                 this call resolves (registry or the DEFAULT_AGENTS fallback)
                                 — it does not replace the roster. Ignored when `agents` is
                                 explicitly passed (that caller already wins outright) or in
                                 plan mode (no custom roster at all). Fed by the legacy
                                 agents_config.executor_model/researcher_model/quick_model
                                 project setting via _build_agents_kwargs.
        skip_conductor_prompt — if True, suppress conductor directive even for fable model
        ctx                   — shared context dict (Spec-028 Phase 1): used for running[]
                                 lookup and live-client registry when PERSISTENT_CLIENT=1.
                                 None → falls back to module-level globals (pre-028 behaviour).
        ephemeral             — if True, always use a fresh ClaudeSDKClient (no live-client
                                 reuse). Set by _run_card which must be fully isolated from
                                 shared sessions.
        output_format         — Spec-029 item 3: optional JSON-schema dict for structured output.
                                 When provided, ClaudeAgentOptions.output_format is set and
                                 ResultMessage.structured_output is passed through the result event.
                                 Shape: {"type": "json_schema", "schema": {...}}.
                                 None (default) → no change to existing behaviour (chat/TG runs).
        effort                — thinking effort override for this run. None (default) → uses
                                 _DEFAULT_EFFORT (env DEFAULT_EFFORT, default "medium"). Pass an
                                 explicit value ("low", "medium", "high") to override per-request.
                                 Note: --effort is honored on Fable 5 (low..xhigh|max; official default high).
        ultracode             — spec-058 v2: when True, activate the CLI's NATIVE ultracode
                                 machinery (settings={"ultracode": true} → Workflow contract +
                                 standing opt-in reminders), run the turn at ULTRACODE_EFFORT
                                 (the effort arg is ignored) and hand the thin ULTRACODE_PROMPT
                                 complement over with the turn. False (default) → no change.
        ask_mode              — spec-082 A: per-tool approval. The turn connects with
                                 permission_mode="default" and a can_use_tool gate that parks
                                 every non-read-only tool call as an operator decision in the
                                 cockpit. Ignored when plan_mode is also set (plan wins).
        project_account       — pin this project to one Claude subscription (an id from
                                 accounts.py). None → the globally selected account. An
                                 override that is gone or not logged in degrades to the global
                                 one rather than failing the run.
        entrypoint            — cost-ledger attribution tag for the on-disk usage ledger:
                                 "chat" (interactive cockpit, default), "card" (kanban auto-run),
                                 "deferred" (post-reset deferred run). Recorded per turn; does not
                                 affect execution.
        backend               — spec-092: identifies which inference backend this call is bound
                                 to (e.g. "" for the default Claude subscription, or an
                                 identifier for a local Ollama endpoint reached via an
                                 ANTHROPIC_BASE_URL/ANTHROPIC_AUTH_TOKEN/ANTHROPIC_MODEL overlay
                                 in `env`). Mirrors project_account/project_memory: the actual
                                 selection rides in `env`, which the live-client fingerprint
                                 excludes, so it must be threaded in explicitly here — otherwise
                                 a client connected for one backend would be reused for the
                                 other. Default "" (Claude, current behaviour) is byte-identical
                                 to every caller that does not pass this argument.

    Yields event dicts. SDK exceptions are wrapped as {"type": "error", "exc": ...}.
    """
    if system_prompt is None:
        # spec-040: transport-neutral DEFAULT_NUDGE (cockpit + kanban auto-run).
        # Callers (TG adapter, cockpit) may pass an explicit system_prompt to override.
        system_prompt = {
            "type": "preset",
            "preset": "claude_code",
            "append": DEFAULT_NUDGE,
            "exclude_dynamic_sections": True,
        }

    resolved_model = MODELS.get(model, model) if model else MODELS.get(DEFAULT_MODEL, DEFAULT_MODEL)

    # spec-080 C4: plan mode and ultracode are mutually exclusive — the Workflow tool IS
    # available inside plan mode (verified live) and would spawn executing agents mid-plan,
    # and ULTRACODE_PROMPT names roster agents a plan turn does not carry. Plan wins.
    if plan_mode and ultracode:
        print(f"[plan-gate] {session_key}: ultracode suppressed for the plan-mode turn")
        ultracode = False
    # spec-082 A: ask ⊕ plan are mutually exclusive and plan wins server-side — a plan turn is
    # already read-only and already gated, so a second gate would only double the taps.
    if plan_mode and ask_mode:
        print(f"[ask-gate] {session_key}: ask mode suppressed — plan mode owns this turn")
        ask_mode = False
    if (plan_mode or ask_mode) and (_no := _typed_command_refusal(prompt, cwd, plan_mode)):
        yield {"type": "error", "exc": RuntimeError(_no)}
        return

    # spec-034 L1: the board paragraph, when cwd has a TASKS.md ('' otherwise). The cards
    # themselves travel with the turn — see _board_turn_context.
    _board_block = _build_board_append(cwd)
    if _board_block:
        existing_append = system_prompt.get("append") or ""
        sep = "\n" if existing_append else ""
        system_prompt = dict(system_prompt)
        system_prompt["append"] = existing_append + sep + _board_block.rstrip("\n")

    # spec-091: walk the three role tiers once per turn and reuse the result below for
    # roster resolution (roles.load_roles), instead of a second independent walk inside it.
    _all_role_files, _ = roles.list_roles_report(cwd)

    # Sub-agent roster: use provided agents or fall back to the default roster.
    # Plan-mode turns drop the custom roster entirely: the CLI's built-in Explore/Plan agent
    # types drive the plan workflow (verified live), and a custom AgentDefinition with
    # permissionMode="bypassPermissions" could hand a child a way around plan-blocking.
    # spec-091 §3.1: resolution order is explicit `agents` kwarg (caller override, e.g. a
    # literal Task/Workflow roster) → compiled role registry (.claude-ops/roles/, whole-file
    # override builtin→global→project) → DEFAULT_AGENTS as the day-one fallback when zero role
    # FILES resolve (byte-identical roster, see roles/builtin/).
    # F1 fix (A1-audit.md): the DEFAULT_AGENTS fallback branches on whether any role FILE
    # resolved (`_all_role_files`), NOT on the enabled/merged dict — disabling every role used
    # to make `_registry_roles` falsy and silently resurrect the original four.
    if plan_mode:
        effective_agents = None
        _registry_roles: dict = {}
    elif agents is not None:
        effective_agents = agents
        _registry_roles = {}
    else:
        _registry_roles = roles.load_roles(cwd, _all_role_files)
        effective_agents = (
            roles.compile_agents(_registry_roles) if _all_role_files else DEFAULT_AGENTS
        )
        if _all_role_files:
            # I1m fix (A2-audit.md): the registry is in play, so EXECUTOR_MODEL/RESEARCHER_MODEL/
            # QUICK_MODEL (if still set) now only feed the unreachable DEFAULT_AGENTS fallback.
            _warn_env_model_override_shadowed()
        # F4 fix (A1-audit.md): the legacy agents_config.executor_model/researcher_model/
        # quick_model project setting used to replace the ENTIRE roster with a DEFAULT_AGENTS-
        # based dict (via the `agents` kwarg, C1's own explicit-override branch above) — hiding
        # every custom/builtin role for a project that set just one of these. MERGE the override
        # model strings into whichever roster we just resolved instead.
        if agent_model_overrides:
            effective_agents = {
                _n: (dataclasses.replace(_d, model=agent_model_overrides[_n])
                     if _n in agent_model_overrides else _d)
                for _n, _d in effective_agents.items()
            }

    # On the local backend every sub-agent runs on the session's model: the endpoint serves no
    # Claude names. Dropping the pins here (not only through CLAUDE_CODE_SUBAGENT_MODEL) keeps
    # the delegation paragraph and the agent monitor from naming a model that is not running.
    if backend == _runtime.OLLAMA_BACKEND and effective_agents:
        effective_agents = {_n: dataclasses.replace(_d, model=None)
                            for _n, _d in effective_agents.items()}

    # A local run has no server-side WebSearch; when the operator runs a search instance, this
    # run gets its own search tool and the dead built-in is denied (local_search.py).
    _local_search_on = backend == _runtime.OLLAMA_BACKEND and _local_search.enabled()
    if _local_search_on:
        effective_agents = _local_search.swap_agent_tools(effective_agents)
        disallowed_tools_extra = list(set(disallowed_tools_extra or []) | {"WebSearch"})

    # N1 fix (A2-audit.md): ClaudeAgentOptions(agents={}) is NOT "no sub-agents" — the SDK
    # drops a falsy dict entirely (claude_agent_sdk/_internal/client.py, query.py), so the
    # initialize request carries no `agents` key at all and the CLI falls back to ITS OWN
    # ~/.claude/agents + <cwd>/.claude/agents discovery plus built-in agent types — exactly the
    # undocumented precedence collision spec-091 §0.1 exists to eliminate. An explicitly empty
    # roster (every role disabled) must instead deny the tools that could spawn one, via the
    # existing (until now dead) disallowed_tools_extra parameter. Plan mode's own `None` roster
    # is unaffected (not falsy-but-empty — `is not None` guards it) since plan mode already
    # needs the CLI's own built-in Explore/Plan agent types.
    if effective_agents is not None and not effective_agents:
        disallowed_tools_extra = list(set(disallowed_tools_extra or []) | {"Agent", "Task", "Workflow"})
        print(f"[roles] {session_key}: empty agent roster — denying Agent/Task/Workflow for this turn")

    # The delegation paragraph, for every model: when a hand-off pays and which model each
    # roster role runs on (see DELEGATION_PROMPT). Off per project (skip_conductor_prompt), in
    # plan mode (the CLI's own plan workflow drives its built-in agents) and when every role is
    # disabled (the tools that could start one are denied just above).
    _delegation_active = (not skip_conductor_prompt and not plan_mode
                          and not (effective_agents is not None and not effective_agents))
    _delegation_text = (_delegation_prompt(effective_agents, local=backend == _runtime.OLLAMA_BACKEND)
                        if _delegation_active else "")
    if _delegation_text:
        existing_append = system_prompt.get("append") or ""
        sep = "\n\n" if existing_append else ""
        system_prompt = dict(system_prompt)
        system_prompt["append"] = existing_append + sep + _delegation_text

    # spec-058 v2: the ultracode complement is NOT appended here — it goes with the turn
    # (_turn_context, queued just before the prompt is sent). The contract itself comes from
    # the native settings flag below.

    # spec-091 G7: role name → model, for the live agent-monitor row (_monitor_delta's "Agent"
    # branch). Works uniformly whether effective_agents came from the registry, an explicit
    # caller override, or the DEFAULT_AGENTS fallback — every AgentDefinition carries `.model`.
    _agent_model_by_name = {
        _n: _d.model for _n, _d in (effective_agents or {}).items() if getattr(_d, "model", None)
    }

    # Fallback model: if fable is unavailable at runtime, degrade to opus silently.
    fallback = "opus" if resolved_model and resolved_model.startswith("fable") else None

    # Spec-029 §2: PostToolUse hook — records tool output to audit log + timeline.
    _post_tool_hook = _make_post_tool_use_hook(
        project_name, session_key, agent_model_lookup=_agent_model_by_name, card=ephemeral)

    # Spec-039: PreCompact hook — observe-only; emits audit line + bus event when native
    # auto-compact fires inside a long-lived client (PERSISTENT_CLIENT=1).  Safe no-op when
    # flag is OFF because the hook only fires if a PreCompact SDK event is emitted.
    _pre_compact_hook = _make_pre_compact_hook(project_name, session_key)

    # Declarative policy rules (docs/RULES.md): looked up per tool call from an mtime-keyed
    # cache, so editing a rule file applies to an already-connected live client too.
    _policy_rules_hook = _policy_rules.make_hook(project_name, cwd, ctx, audit_fn=audit)

    # Spec-029 §1: live streaming — emit text_delta events for incremental cockpit display.
    # STREAM_PARTIAL=0 disables without code changes (e.g. for debugging or regression isolation).
    # Default ON: clean reconciliation (the final {type:"text"} remains authoritative, deltas are
    # preview-only; no double-render because the frontend replaces accumulated delta text on receipt
    # of the finalized block via finalizeStreamingWithMetrics).
    _stream_partial = os.environ.get("STREAM_PARTIAL", "1") not in ("0", "false", "False")
    # Progress notes are a property of the Claude models under the CLI's own thinking display;
    # behind another backend a thinking block holds something else (see PROGRESS_NOTES).
    _surface_notes = PROGRESS_NOTES and not backend
    # Where this run's turn context is queued. A card run uses the project's session key with
    # a client of its own, while the chat's idle live client can wake on a task notification
    # and fire ITS UserPromptSubmit hook at any moment — on a shared slot it would take the
    # card run's blocks. So a throwaway run gets a slot of its own.
    _ctx_key = f"{session_key}#ephemeral" if ephemeral else session_key

    # spec-058 v2: an ultracode turn runs at ULTRACODE_EFFORT whatever the per-turn effort arg
    # says, and the engine passes it explicitly (see ULTRACODE_EFFORT: the CLI no longer pins
    # it). One value feeds the CLI, the ledger and the live-client fingerprint.
    _eff_effort = ULTRACODE_EFFORT if ultracode else (effort if effort is not None else _DEFAULT_EFFORT)
    _sdk_effort = _eff_effort

    # A stored session_id whose transcript is gone (CLI retention cleanup, a wiped
    # ~/.claude/projects/<slug>, a restored backup) makes the CLI exit 1 on --resume. The
    # live-client fallback below rebuilds the SAME options, so it exits 1 again and the turn
    # dies as `sdk_error` — every send in that chat vanishes with no visible error and the
    # project looks "unbound from its chats". Verify the transcript first and start fresh
    # when it is missing, dropping the dead id so nothing re-resumes it.
    if resume_session_id and not _transcript_exists(cwd, resume_session_id):
        print(f"[session] resume {session_key} sid={resume_session_id} — transcript missing, starting fresh")
        _forget_dead_session(ctx, session_key, resume_session_id)
        resume_session_id = None

    print(f"[session] resume {session_key} sid={resume_session_id or 'NEW'}")
    # spec-065 Phase C: expose live-browser tools only when the browser module is on.
    # Built per-run with this run's cwd bound, so the agent drives the SAME browser the
    # operator watches in the cockpit pane (browser_pane keys sessions by cwd).
    _mcp_servers = dict(_ANTIGRAVITY_MCP or {})
    # FIX 2: initialise browser identity before the try-block so stable_append_hash can see them.
    _agent_actions: str = "read"
    _browser_backend: str = "builtin"
    _browser_active: bool = False
    try:
        if _modules.is_enabled("browser"):
            # spec-066: gate mutating browser tools by the per-cwd agent_actions setting.
            try:
                import browser_backends as _browser_backends
                _bspec = _browser_backends.resolve(cwd)
                _agent_actions = _bspec.get("agent_actions", "read")
                _browser_backend = _bspec.get("backend", "builtin")
            except Exception:
                _agent_actions, _browser_backend = "read", "builtin"
            _browser_active = True
            _mcp_servers.update(_browser_tools.build_browser_server(cwd, _agent_actions))
            # Tell the agent the live pane IS "the browser" (don't spawn an external one).
            _existing_append = system_prompt.get("append") or ""
            _sep = "\n\n" if _existing_append else ""
            system_prompt = dict(system_prompt)
            system_prompt["append"] = _existing_append + _sep + _browser_prompt(_browser_backend, _agent_actions)
    except Exception as _browser_mcp_exc:
        print(f"[browser] MCP wiring skipped: {_browser_mcp_exc!r}")
    if _local_search_on:
        _mcp_servers.update(_local_search.build_server())
        _search_append = system_prompt.get("append") or ""
        system_prompt = dict(system_prompt)
        system_prompt["append"] = (_search_append + ("\n\n" if _search_append else "")
                                   + _local_search.PROMPT)
    # spec-038: tell the agent how to surface an image inline. Gate on the media env actually being
    # present (cockpit chat + card runs set it) so the hint only appears when the plumbing is live.
    if (env or {}).get("COPS_MEDIA_DIR"):
        _img_append = system_prompt.get("append") or ""
        _img_sep = "\n\n" if _img_append else ""
        system_prompt = dict(system_prompt)
        system_prompt["append"] = _img_append + _img_sep + IMAGES_PROMPT + "\n\n" + FILES_PROMPT
        # Make the cockpit media helpers (cockpit-img, cockpit-file) reachable from the agent's
        # shell without a manual install step: prepend the repo's tools/ dir to PATH. Placing it
        # first also shadows any stale hand-copied helper elsewhere on PATH. Copy env first so we
        # never mutate the caller's secrets dict.
        env = dict(env or {})
        _tools_dir = str(Path(__file__).resolve().parent / "tools")
        _cur_path = env.get("PATH") or os.environ.get("PATH", "")
        # Always put tools/ FIRST, de-duping any existing entry. The old "skip if already
        # present" guard left a stale hand-copied helper winning when tools/ was on PATH but
        # not first — defeating the shadow-the-stale-copy intent (and making it env-fragile).
        _path_parts = [p for p in _cur_path.split(os.pathsep) if p and p != _tools_dir]
        env["PATH"] = os.pathsep.join([_tools_dir, *_path_parts])

    # One contract for every sub-agent of this session, built-in types included (see
    # SUBAGENT_CONTRACT), plus the cockpit-file hint under the same gate as the media helpers
    # above — a sub-agent has its own system prompt and would otherwise never hear of it.
    _subagent_contract = SUBAGENT_CONTRACT
    if (env or {}).get("COPS_MEDIA_DIR"):
        _subagent_contract += "\n\n" + SUBAGENT_FILES_PROMPT
    if _local_search_on:
        _subagent_contract += "\n\n" + _local_search.SUBAGENT_PROMPT

    # FIX 2: a hash of everything Cardloop puts in the system prompt and the sub-agent prompt,
    # so a change in any of it (a toggled module, RESPONSE_LANGUAGE, an edited role) reconnects
    # the live client. Enumerated rather than hashed from the final text so a caller's own
    # system_prompt does not enter it. Nothing volatile is left in here: the board cards and
    # the ultracode complement travel with the turn; the ultracode toggle itself still
    # reconnects through opts.settings, which _compute_fingerprint covers.
    _stable_append_pieces = [
        DEFAULT_NUDGE,                                          # cockpit prompt (captures RESPONSE_LANGUAGE)
        _delegation_text,                                       # delegation paragraph incl. roster models
        BOARD_PROTOCOL if _board_block else "",                 # board paragraph
        _browser_prompt(_browser_backend, _agent_actions) if _browser_active else "",  # browser variant
        IMAGES_PROMPT if (env or {}).get("COPS_MEDIA_DIR") else "",  # images on/off
        FILES_PROMPT if (env or {}).get("COPS_MEDIA_DIR") else "",   # files on/off
        _subagent_contract,                                     # what every sub-agent is told
        roles.registry_fingerprint(_registry_roles),            # spec-091: role edits evict a reused client
    ]
    _stable_content = "|".join(_stable_append_pieces)
    _stable_append_hash = hashlib.sha256(_stable_content.encode()).hexdigest()[:16]

    # spec-078 Phase 2: per-project brains. `skills` is the SDK context filter (None → CLI default =
    # all skills; list → only those; "all" → every skill). Default to the global lean allowlist so a
    # project pulls only ITS relevant skills. `plugins` opt-in loads a plugin for THIS project only
    # (e.g. marketing-skills on the marketing project) without enabling it globally for others.
    _effective_skills = _merge_project_skills(project_skills, _DEFAULT_SKILLS)
    if (plan_mode or ask_mode) and _effective_skills is not None:
        # What is listed is pre-approved, and then the CLI, which reads the files itself, no longer asks
        # about one that brings rights (_skill_rights). None offers every skill as "all" does, unapproved.
        _effective_skills = (None if _effective_skills == "all" else
                             [n for n, against in _skill_rights(_effective_skills, cwd).items() if against == ""])

    # spec-078 Phase 3a: one canonical brain. "project" turns the CLI's native auto-memory off so
    # the curated ./.claude-ops/memory/ is all the project loads.
    _memory_mode = project_memory or _DEFAULT_MEMORY_MODE
    if _memory_mode not in _MEMORY_MODES:
        print(f"[memory] unknown mode {_memory_mode!r} for {project_name} — falling back to 'auto'")
        _memory_mode = _DEFAULT_MEMORY_MODE
    if _memory_mode == "project":
        # ./.claude-ops/memory/ is this project's only brain: say where notes go (MEMORY_PROMPT).
        # The mode is part of the live-client fingerprint already (memory_mode).
        _mem_append = system_prompt.get("append") or ""
        system_prompt = dict(system_prompt)
        system_prompt["append"] = _mem_append + ("\n\n" if _mem_append else "") + MEMORY_PROMPT
    # Multi-subscription: the active account binds this run to a config dir (and therefore to a
    # set of credentials). `main` yields {} — no CLAUDE_CONFIG_DIR at all, i.e. exactly the
    # single-account behaviour. A registered-but-broken account degrades to main rather than
    # taking the turn down; accounts.env_overrides() logs when it does.
    _account_id = _accounts.resolve(project_account)
    _account_env = _accounts.env_overrides(_account_id)
    if not _account_env:
        _account_id = _accounts.MAIN_ID
    else:
        print(f"[accounts] {session_key} runs on {_account_id} "
              f"(CLAUDE_CONFIG_DIR={_account_env['CLAUDE_CONFIG_DIR']})")
    _effective_env = {**(env or {}), **_memory_env_overrides(_memory_mode), **_account_env}

    # spec-099 A: the window a local model really runs in (None on a cloud run, or when unknown).
    _local_window: "int | None" = None
    # spec-092 P3: the inference backend. Ollama serves a native Anthropic /v1/messages, so
    # routing a run at it is an env overlay on the SAME harness — no second engine.
    #
    # ⚠️ The leak guard is the point of this block, not the overlay. `runtime.
    # ollama_env_overlay` returns `to_unset` for EVERY non-ollama run: those names must be
    # actively removed, not merely not-added, because a value inherited from the service's
    # own environment (a systemd unit, a leftover export) would send subscription-billed
    # traffic to a $0 local endpoint while looking like a perfectly normal turn. Pinned by
    # test_ollama_env_never_leaks_into_claude_run.
    try:
        import runtime as _runtime_mod
        import ollama_backend as _ollama_mod
        if backend == _runtime_mod.OLLAMA_BACKEND:
            _local_window = _ollama_mod.context_window(resolved_model)
            if not _local_window:
                print(f"[runtime] {session_key}: context window of {resolved_model} unknown — "
                      "set OLLAMA_CONTEXT_WINDOW, or the CLI will compact too late")
        _overlay = _runtime_mod.ollama_env_overlay(
            _runtime_mod.RunContext(
                origin_kind="chat", origin_id=session_key or "run", provider="claude",
                backend=backend or "", model=resolved_model or "sonnet",
                account=_account_id or "main", revision=0,
            ),
            base_url=_ollama_mod.base_url() if backend == _runtime_mod.OLLAMA_BACKEND else None,
            auth_token=_ollama_mod.auth_token(),
            context_window=_local_window,
        )
        for _name in _overlay.to_unset:
            _effective_env.pop(_name, None)
        if _overlay.to_set:
            _effective_env.update(_overlay.to_set)
            print(f"[runtime] {session_key}: local backend — ANTHROPIC_BASE_URL="
                  f"{_overlay.to_set.get('ANTHROPIC_BASE_URL')} model={resolved_model}")
    except Exception as _ov_exc:  # noqa: BLE001
        # A failure here must FAIL CLOSED: strip the names rather than leave a half-applied
        # overlay behind. A cloud turn with a stale base url is the expensive mistake.
        for _name in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_MODEL",
                      "ANTHROPIC_DEFAULT_HAIKU_MODEL"):
            _effective_env.pop(_name, None)
        if backend:
            raise RuntimeError(f"cannot route this run at backend {backend!r}: {_ov_exc}") from _ov_exc

    _project_plugin_cfgs: "list[dict]" = []
    for _pid in (project_plugins or []):
        _pp = _plugin_install_path(_pid)
        if _pp:
            _project_plugin_cfgs.append({"type": "local", "path": _pp})
        else:
            print(f"[skills] project plugin {_pid!r} not found in installed_plugins.json — skipped")

    # The CLI reads the window at launch, so a changed one must reconnect a live client. Joined to
    # the backend part of the fingerprint; a cloud run's fingerprint is what it always was.
    _backend_key = f"{backend}:{_local_window}" if _local_window else backend

    _gate_hooks = ([HookMatcher(hooks=[_make_gate_hook(session_key, ctx)])]
                   if plan_mode or ask_mode else [])

    opts = ClaudeAgentOptions(
        model=resolved_model,
        fallback_model=fallback,
        # Which CLI binary serves this run — see the CLAUDE_CLI_PATH note at the top.
        cli_path=_runtime.cli_path(),
        # spec-080: plan turns connect in the CLI's native plan mode (its own 5-phase workflow
        # injection; the read-only part is our gate). permission_mode is part of the live-client fingerprint,
        # so toggling plan on/off reconnects the client with correctly-bound options.
        # spec-082 A: ask turns connect in "default" — NOT bypassPermissions, which SHADOWS
        # can_use_tool (CanUseToolShadowedWarning) and would run every tool ungated.
        permission_mode=("plan" if plan_mode else ("default" if ask_mode else "bypassPermissions")),
        # can_use_tool only when a gate is active — under bypassPermissions it would be
        # shadowed anyway and the SDK emits CanUseToolShadowedWarning noise.
        can_use_tool=(_make_plan_gate_cb(session_key, ctx) if plan_mode
                      else (_make_ask_gate_cb(session_key, ctx) if ask_mode else None)),
        max_buffer_size=SDK_MAX_BUFFER_BYTES,
        # spec-085 Phase 3: sub-agent finalized text rides the stream (parent_tool_use_id
        # tagged) and surfaces in the cockpit's subagent lane. Constant per process, so the
        # live-client fingerprint stays stable.
        forward_subagent_text=bool(FORWARD_SUBAGENT_TEXT),
        cwd=cwd,
        setting_sources=["user", "project", "local"],
        # spec-078: per-project skill filter + opted-in plugins. setting_sources stays intact so the
        # guard-self-lifecycle PreToolUse hook + permissions + env are fully preserved.
        skills=_effective_skills,  # type: ignore[arg-type]
        plugins=_project_plugin_cfgs,  # type: ignore[arg-type]
        resume=resume_session_id,
        disallowed_tools=list(DISALLOWED_TOOLS) + list(disallowed_tools_extra or []),
        system_prompt=system_prompt,
        env=_effective_env,
        mcp_servers=_mcp_servers,
        agents=effective_agents,
        # Appended by the CLI to every sub-agent's system prompt, built-in types included.
        extra_args={"append-subagent-system-prompt": _subagent_contract},
        effort=_sdk_effort,  # type: ignore[arg-type]
        # spec-058 v2: native ultracode switch (Workflow contract + xhigh pin) as inline
        # --settings JSON. None → no flag at all.
        settings=_compose_settings(ultracode, plan_mode),
        hooks={
            "PreToolUse": [HookMatcher(
                matcher="Bash",
                hooks=[_bundle_grep_guard_hook, _dangerous_command_guard_hook],
            ), HookMatcher(hooks=[_policy_rules_hook]),  # no matcher: every tool, incl. mcp__*
                *_gate_hooks],
            "PostToolUse": [HookMatcher(hooks=[_post_tool_hook])],
            "PreCompact": [HookMatcher(hooks=[_pre_compact_hook])],
            # Per-turn context (board, ultracode complement) handed over next to the prompt.
            "UserPromptSubmit": [HookMatcher(hooks=[_make_user_prompt_hook(_ctx_key)]), *_gate_hooks],
            # A sub-agent that stops on nothing is sent back once to write its report.
            "SubagentStop": [HookMatcher(hooks=[_make_subagent_stop_hook(session_key)])],
        },
        # include_hook_events=False (default) — HookEventMessage lifecycle noise adds no extra
        # data beyond what the hook callback already captures, and would flood _process_messages.
        include_partial_messages=_stream_partial,
        # Spec-029 item 3: structured output for card runs. None → no change (chat/TG paths).
        output_format=output_format,
        # spec-073: track file changes so rewind_files() can restore any checkpoint.
        enable_file_checkpointing=FILE_CHECKPOINTS,
    )

    audit(project_name, "TASK", short(prompt, 300), session_key=session_key)
    # the Bash deny hook (one module-level function) labels its audit lines from this
    _guard_remember_project(cwd, project_name, session_key)

    # Spec-028 Phase 1: resolve which running-dict to use.
    # ctx is provided by call sites that have a context dict (run_agent, api_project_chat,
    # _execute_deferred).  Legacy / ctx-less callers (tests) fall back to the module-global
    # `running` dict — behaviour is identical to pre-028.
    _running: dict = ctx["running"] if ctx is not None and "running" in ctx else running

    # spec-102: the context meter. Its size is the prompt tokens of the last request.
    _data_dir = ctx["DATA"] if ctx is not None and "DATA" in ctx else DATA
    _local = bool(backend)
    _meter = _ContextState(model=resolved_model, local=_local,
                           window=_local_window if _local else _env_context_window(_effective_env))
    _meter.session_id = resume_session_id
    # Spec-022: track per-turn usage for cost visibility
    last_usage: dict = {}
    _turn_start_ms: float = 0.0  # wall-clock fallback when SDK duration_ms is absent
    # Background work of a run with a client of its own (_whole_run): what is in here when the run
    # ends stops with its client.
    _work: "dict[str, tuple[str, str]]" = {}
    _run_end: dict = {"notes": [], "unfinished": False}

    def _mark_record(_sid: str, _offset: int) -> None:
        """spec-098 turn mark; never breaks a run."""
        try:
            _rid = current_run(session_key)
            if not (_rid and _sid):
                return
            _turn_marks.record(
                (ctx["DATA"] if ctx is not None and "DATA" in ctx else DATA),
                run_id=_rid, session_id=_sid, offset=_offset, session_key=session_key,
                chat_id=chat_id, source=entrypoint)
        except Exception:
            pass

    # spec-102: a finished `compact` event still waiting for the uuid of its history row.
    _held: list = []

    def _held_compaction() -> list:
        """The events of a finished compaction that have not been sent yet. The one place a held
        one is released, so it is noted here: once, and with the id it goes out with."""
        if not _held:
            return []
        event = _held.pop()
        _note_compaction(ctx, session_key, event)
        return [event, _meter.event()]

    # Shared inner generator: processes SDK messages and yields engine events.
    # Extracted so both the live-client branch and the `async with` branch share
    # identical event-processing logic with no duplication.
    async def _process_messages(client):
        """Read messages from `client` and yield engine events."""
        nonlocal last_usage, _turn_start_ms
        _own_entry = (ctx or {}).get("live_clients", _live_clients).get(session_key)
        if getattr(_own_entry, "client", None) is not client:
            _own_entry = None       # a card runs on a client of its own
        else:
            _own_entry.unheard = False      # the prompt goes with whatever ended before it
        _turn_start_ms = __import__("time").monotonic() * 1000
        served_model: "str | None" = None  # FIX 1: populated from SDK init SystemMessage
        _mark_pending_new = False
        _mark_sid = resume_session_id
        try:
            # spec-098: the transcript's byte size BEFORE the prompt reaches the CLI is where
            # "forget from here" truncates. A new session (no resume id) is marked at offset 0
            # once the init message names it.
            if current_run(session_key):
                if resume_session_id:
                    _sz = _turn_marks.transcript_size(cwd, resume_session_id)
                    if _sz is not None:
                        _mark_record(resume_session_id, _sz)
                else:
                    _mark_pending_new = True
        except Exception:
            pass
        # spec-102 §4.2: the old size is loaded before the turn — a compaction starts from it,
        # and a turn that measures nothing (a stopped `/compact`) still reports it.
        _before = _client_context(client)
        try:
            _meter.tokens, _meter.approx, _stored = await asyncio.to_thread(
                _load_context, _data_dir, cwd, resume_session_id, resolved_model, _local)
            _meter.take_limits(_stored)
        except Exception as exc:
            print(f"[context] {session_key}: could not load the last reading: {exc!r}")
        if _before is not None and (_before.model, _before.local) == (resolved_model, _local):
            _meter.take_limits({"window": _before.window, "compact": _before.compact,
                                "fixed": _before.fixed})
            _meter.limits_asked = _before.limits_asked
        _meter.stop_flag = _watch_interrupt(client)
        with contextlib.suppress(AttributeError, TypeError):
            client._cardloop_context = _meter
        # What belongs to this turn rather than to the session (see _turn_context): the board,
        # in full for a new session and as changes afterwards, and the ultracode complement the
        # first time the toggle is on. Queued here so the hook finds it when the prompt lands.
        _blocks: "list[str]" = []
        _commits: list = []     # run by the hook once the blocks are delivered (_turn_commit)
        _fresh = resume_session_id is None
        # Recorded per chat; the slot the hook reads stays the session's (the hook is bound
        # when the client connects, which may be before it is known which chat it serves).
        _told = _told_key(session_key, chat_id)
        _board_ctx, _board_now = _board_turn_plan(_told, cwd, fresh=_fresh,
                                                  track=not ephemeral)
        if _board_ctx:
            _blocks.append(_board_ctx)
            if _board_now is not None:
                _commits.append(lambda: _board_told.__setitem__(_told, _board_now))
        if ultracode:
            if ephemeral or _fresh or _told not in _ultracode_told:
                _blocks.append(ULTRACODE_PROMPT + "\n" + _ultracode_roster_note(effective_agents))
                if not ephemeral:
                    _commits.append(lambda: _ultracode_told.add(_told))
        elif not ephemeral:
            _ultracode_told.discard(_told)
        if plan_mode:
            _blocks.append(PLAN_TURN_PROMPT)
        if _blocks:
            _turn_context[_ctx_key] = _blocks
            _turn_commit[_ctx_key] = _commits
        else:
            _turn_context.pop(_ctx_key, None)
            _turn_commit.pop(_ctx_key, None)
        await client.query(prompt)
        # Spec-043 C: track the max pt seen across all AssistantMessages in this turn
        # where a usage object is actually present (not None).  Using MAX rather than
        # last-seen protects against intermediate tool-use AssistantMessages that may
        # carry a usage dict with partial/0 values before the final message arrives
        # with the real full-context count.
        # Distinguishing "usage present = 0" (write 0) from "no usage on message"
        # (skip) ensures a turn where the SDK omits usage entirely does NOT silently
        # carry forward the previous turn's stale value.
        _turn_max_pt: "int | None" = None  # None = no usage-bearing message seen yet this turn
        # spec-085 Phase 3: per-turn sub-agent text forwarding state (see _subagent_text_events).
        _sub_tool_to_task: dict = {}
        _sub_text_counts: dict = {}
        # spec-085 Phase 3 fix: task_id -> task_type, learned from TaskStartedMessage. Progress
        # and notification messages carry NO task_type of their own, and the CLI reports a
        # sub-agent's own tool executions as tasks too — without this the cockpit could not tell
        # "an agent" from "a bash call inside an agent" and drew a lane row for each.
        _sub_task_types: dict = {}
        # spec-102 §5.4: task_id -> size last sent, and what its row last said about itself.
        _sub_sizes: dict = {}
        _sub_rows: dict = {}
        # A resumed turn can carry two init messages (see _turn_messages); say a model
        # mismatch once per turn, not once per init.
        _mismatch_told = False
        _source = (_turn_messages(client, session_key) if _own_entry is not None
                   else _whole_run(client, session_key, _meter.stop_flag, _work, _run_end))
        async for msg in _source:
            if _own_entry is not None and _asks_model(msg):
                _own_entry.unheard = False
            # spec-102: without a preserved segment (a `/compact` that kept no messages) the
            # history row is the summary line, and that is the message after the boundary.
            if _held and not getattr(msg, "parent_tool_use_id", None):
                if isinstance(msg, UserMessage):
                    _held[0]["item_id"] = getattr(msg, "uuid", None)
                for _ev in _held_compaction():
                    yield _ev
            # Background sub-agent traffic: the CLI forwards sub-agents' AssistantMessages
            # (and their stream events) on the SAME stdout with parent_tool_use_id set.
            # Without this guard their tool/text blocks interleave with the orchestrator's
            # own text_delta stream — the chat canvas splits the answer MID-WORD at delta
            # boundaries and their usage inflates _turn_max_pt. The chat lane stays
            # orchestrator-only; the ONE exception (spec-085 Phase 3) is a sub-agent's
            # finalized TextBlocks, surfaced as capped subagent/text lane events.
            if getattr(msg, "parent_tool_use_id", None):
                for _sub_ev in _subagent_text_events(msg, _sub_tool_to_task, _sub_text_counts,
                                                     notes=_surface_notes):
                    yield _sub_ev
                # A sub-agent fills its own context: shown on its row, never on the meter.
                _tid = _sub_tool_to_task.get(msg.parent_tool_use_id)
                _usage = getattr(msg, "usage", None)
                if _tid and isinstance(msg, AssistantMessage) and isinstance(_usage, dict):
                    _size = _prompt_size(_usage)
                    if _size and abs(_size - _sub_sizes.get(_tid, 0)) > SUBAGENT_CONTEXT_STEP:
                        _sub_sizes[_tid] = _size
                        _row = _sub_rows.get(_tid) or {}
                        yield {
                            "type": "subagent", "subtype": "progress", "task_id": _tid,
                            "description": _row.get("description"), "status": None,
                            "summary": None, "last_tool_name": _row.get("last_tool_name"),
                            "task_type": _sub_task_types.get(_tid) or None,
                            "context_tokens": _size,
                        }
                continue
            if isinstance(msg, UserMessage):
                # A delivery from another session/peer, surfaced live instead of only in history.
                _peer_ev = _peer_message_event(msg)
                if _peer_ev is not None:
                    print(f"[peer] {session_key}: {_peer_ev['kind']} message from "
                          f"{_peer_ev['sender']} ({len(_peer_ev['text'])} chars)")
                    yield _peer_ev
                continue
            if isinstance(msg, AssistantMessage):
                # usage of the last assistant message = full prompt of the current turn:
                # input + cache_read + cache_creation == get_context_usage().totalTokens (verified)
                _raw_usage = getattr(msg, "usage", None)
                # Normalise: dict → use as-is; truthy non-dict (rare) → {}; None → sentinel.
                u: "dict | None" = _raw_usage if isinstance(_raw_usage, dict) else (
                    {} if _raw_usage is not None else None
                )
                if u is not None:
                    # Usage object IS present on this message (even if all counts are 0).
                    # Track the maximum so the final full-context message wins over any
                    # preceding partial/zero values from intermediate tool-use messages.
                    pt = _prompt_size(u)
                    _turn_max_pt = pt if _turn_max_pt is None else max(_turn_max_pt, pt)
                    last_usage = u  # capture for the result event (last-seen wins for cost math)
                    if _meter.measured(_turn_max_pt):
                        yield _meter.event()
                for blk in msg.content:
                    if isinstance(blk, TextBlock) and blk.text.strip():
                        yield {"type": "text", "text": blk.text}
                    elif _surface_notes and _progress_note(blk):
                        yield {"type": "text", "text": _progress_note(blk), "note": True}
                    elif isinstance(blk, ToolUseBlock):
                        # The Files tab's "Recent" list: which files did the agent just write.
                        _fs_browser.record_touched(DATA, cwd, blk.name, blk.input)
                        yield {"type": "tool", "name": blk.name, "input": blk.input or {}}
            elif isinstance(msg, StreamEvent):
                # Spec-029 §1: incremental text delta for live cockpit streaming.
                # Only content_block_delta / text_delta carries visible text — all other
                # event subtypes (message_start, message_delta, content_block_start/stop,
                # input_json_delta for tool calls, etc.) are silently ignored here.
                # The finalised AssistantMessage TextBlock above remains the source of truth.
                try:
                    evt = msg.event
                    if (
                        evt.get("type") == "content_block_delta"
                        and evt.get("delta", {}).get("type") == "text_delta"
                    ):
                        delta_text = evt["delta"].get("text", "")
                        if delta_text:
                            yield {"type": "text_delta", "text": delta_text}
                except Exception:
                    pass  # never let a malformed partial event break the turn
            elif isinstance(msg, RateLimitEvent):
                _note_limit(client, msg.rate_limit_info)
                yield _rate_limit_event(msg.rate_limit_info)
            elif isinstance(msg, ResultMessage):
                for _note in _run_end["notes"]:
                    yield {"type": "text", "text": _note}
                _meter.session_id = getattr(msg, "session_id", None) or _meter.session_id
                # Spec-022: per-turn cost visibility fields
                _u = last_usage
                _cache_read = _u.get("cache_read_input_tokens", 0) or 0
                _fresh = (_u.get("input_tokens", 0) or 0) + (_u.get("cache_creation_input_tokens", 0) or 0)
                _pt = _cache_read + _fresh  # == _meter.tokens when >0
                _cache_hit_pct = round((_cache_read / _pt) * 100) if _pt > 0 else 0
                # Duration: prefer SDK attribute, fall back to wall-clock measurement.
                # SDK may expose duration_ms or duration_api_ms on ResultMessage.
                _dur = getattr(msg, "duration_ms", None)
                if _dur is None:
                    _dur = getattr(msg, "duration_api_ms", None)
                if _dur is None and _turn_start_ms > 0:
                    _dur = round(__import__("time").monotonic() * 1000 - _turn_start_ms)
                # Cost ledger: persist this turn's usage facts to disk (only turns that actually
                # carried a usage object — _turn_max_pt is None on error-only/usage-less turns,
                # which we skip rather than log a misleading all-zeros row).
                if _turn_max_pt is not None:
                    append_usage_ledger({
                        "ts": time.time(),
                        "entrypoint": entrypoint,
                        "project": project_name,
                        "session_key": session_key,
                        "model": resolved_model,
                        # FIX 1(d): record the actual served model id (may differ from requested
                        # alias when fallback_model engaged — e.g. fable→opus degradation).
                        "model_served": served_model,
                        "effort": _eff_effort,
                        "ultracode": ultracode,
                        "context_tokens": _meter.tokens,
                        "fresh_tokens": _fresh,
                        "cache_read_tokens": _cache_read,
                        "cache_hit_pct": _cache_hit_pct,
                        "cost_usd": getattr(msg, "total_cost_usd", None),
                        "duration_ms": _dur,
                        # How the turn ended, in the CLI's own words. Without these the ledger
                        # could say what a turn cost but not whether it finished.
                        "terminal_reason": getattr(msg, "terminal_reason", None),
                        "stop_reason": getattr(msg, "stop_reason", None),
                        "is_error": getattr(msg, "is_error", None),
                        "api_error_status": getattr(msg, "api_error_status", None),
                    })
                elif getattr(msg, "is_error", None):
                    # A turn that failed before any usage was reported writes no ledger row
                    # (an all-zero row would mislead the cost views); keep a durable trace of
                    # the failure on the timeline instead.
                    try:
                        if _timeline_append_cb:
                            _timeline_append_cb(session_key, {
                                "kind": "turn_failed",
                                "terminal_reason": getattr(msg, "terminal_reason", None),
                                "api_error_status": getattr(msg, "api_error_status", None)})
                    except Exception:
                        pass
                # A clean interrupt never raises: client.interrupt() makes the CLI end the
                # query loop and say so HERE, not through an exception. Without this the only
                # trace of an operator Stop is the optimistic `operator_stop` row the caller
                # writes before it knows whether the interrupt even landed.
                _mu = getattr(msg, "model_usage", None) or {}
                _canonical_served = _pick_served_model(_mu, resolved_model) or served_model
                _tr = getattr(msg, "terminal_reason", None)
                if _tr in ("aborted_streaming", "aborted_tools"):
                    _record_turn_abort(session_key, _tr, "clean interrupt (client.interrupt())")
                try:
                    _end_sid = _mark_sid or getattr(msg, "session_id", None)
                    _end_rid = current_run(session_key)
                    if _end_sid and _end_rid and any(
                            r.get("run_id") == _end_rid and "offset" in r
                            for r in _turn_marks.read(
                                (ctx["DATA"] if ctx is not None and "DATA" in ctx else DATA), _end_sid)):
                        _turn_marks.record_end(
                            (ctx["DATA"] if ctx is not None and "DATA" in ctx else DATA),
                            run_id=_end_rid, session_id=_end_sid)
                except Exception:
                    pass
                # spec-102: a turn that ends while compacting has to close what it opened.
                _errs = getattr(msg, "errors", None)
                _failed = _meter.compaction_failed(
                    "; ".join(map(str, _errs)) if _errs else None,
                    cancelled=_tr in ("aborted_streaming", "aborted_tools"))
                if _failed:
                    yield _failed
                if not ephemeral and not _meter.limits_asked:
                    _meter.limits_asked = True
                    _meter.take_limits(await _context_usage(client, CONTEXT_USAGE_LIMITS_TIMEOUT_SEC))
                yield _meter.event()
                yield {
                    "type": "result",
                    "session_id": getattr(msg, "session_id", None),
                    "cost_usd": getattr(msg, "total_cost_usd", None),
                    **_meter.fields(),
                    "cache_ttl_sec": _transcript_stats.cache_ttl_sec(last_usage),
                    # api_error_status: HTTP status when run failed (e.g. 429 = rate-limited).
                    # None on success. Available since SDK v2.1.110.
                    "api_error_status": getattr(msg, "api_error_status", None),
                    **_limit_facts(client, msg, _account_id),
                    **({"unfinished": True} if _run_end["unfinished"] else {}),
                    # Spec-022: per-turn cache/token metrics (facts from SDK usage)
                    "cache_read_tokens": _cache_read,
                    "fresh_tokens": _fresh,
                    "prompt_tokens": _pt if _pt > 0 else _meter.tokens,
                    "cache_hit_pct": _cache_hit_pct,
                    "duration_ms": _dur,
                    # Spec-029 item 3: structured output from ResultMessage (None when not requested
                    # or when the CLI did not populate it). Consumers that set output_format should
                    # read this field; all other consumers ignore it (it is always present as None).
                    "structured_output": getattr(msg, "structured_output", None),
                    # FIX 1(c): actual model id served by the SDK (None when init event absent).
                    "model_served": served_model,
                    # FIX 1(f): stop_reason from ResultMessage (available in SDK types.py).
                    "stop_reason": getattr(msg, "stop_reason", None),
                    # The CLI's own account of how the query loop ended ("completed",
                    # "max_turns", "aborted_streaming", "aborted_tools", ...). Cardloop used to
                    # guess this; the CLI knows the cases we cannot see.
                    "terminal_reason": getattr(msg, "terminal_reason", None),
                    # is_error: the ONE ResultMessage field this repo never read anywhere.
                    "is_error": getattr(msg, "is_error", None),
                    # Why this turn was initiated (human prompt vs task notification vs peer).
                    "origin": getattr(msg, "origin", None),
                    # Structured error payload the CLI attaches to a failed result.
                    "errors": getattr(msg, "errors", None),
                    # The alias/id this turn ASKED for, so a consumer can compare without
                    # re-deriving it from project state.
                    "model_requested": resolved_model,
                    # What actually ran, per turn, from model_usage — unlike model_served
                    # above (init message only, i.e. once per live-client lifetime).
                    "canonical_served": _canonical_served,
                    # Raw per-model usage (2-3 small dicts): lets a later pass split the
                    # turn's own cost from auto-mode helper traffic without re-deriving it.
                    "model_usage": _mu or None,
                }
            elif isinstance(msg, SystemMessage):
                if isinstance(msg, TaskStartedMessage):
                    # spec-085 Phase 3: remember the spawning tool_use id so forwarded
                    # sub-agent text can be attached to this task's lane row.
                    if getattr(msg, "tool_use_id", None):
                        _sub_tool_to_task[msg.tool_use_id] = msg.task_id
                    _sub_task_types[msg.task_id] = getattr(msg, "task_type", None) or ""
                    _sub_rows[msg.task_id] = {"description": msg.description}
                    # spec-088: the durable per-agent row (monitors registry) — the chat lane
                    # below is client state and is wiped on run_end.
                    _ld = _task_lifecycle_monitor_delta(msg)
                    if _ld and _monitor_update_cb:
                        try:
                            _monitor_update_cb(session_key, _owned(_ld, chat_id, _meter.session_id, ephemeral))
                        except Exception:
                            pass
                    yield {
                        "type": "subagent",
                        "subtype": "started",
                        "task_id": msg.task_id,
                        "description": msg.description,
                        "status": None,
                        "summary": None,
                        "last_tool_name": None,
                        "task_type": getattr(msg, "task_type", None),
                    }
                elif isinstance(msg, TaskProgressMessage):
                    _ld = _task_lifecycle_monitor_delta(msg)  # spec-088: live tail on the row
                    if _ld and _monitor_update_cb:
                        try:
                            _monitor_update_cb(session_key, _ld, only_existing=True)
                        except Exception:
                            pass
                    _sub_rows[msg.task_id] = {
                        "description": msg.description,
                        "last_tool_name": getattr(msg, "last_tool_name", None)}
                    yield {
                        "type": "subagent",
                        "subtype": "progress",
                        "task_id": msg.task_id,
                        "description": msg.description,
                        "status": None,
                        "summary": None,
                        "last_tool_name": getattr(msg, "last_tool_name", None),
                        "task_type": _sub_task_types.get(msg.task_id) or None,
                    }
                elif isinstance(msg, TaskNotificationMessage):
                    # Card b6f5cc: a task-completion notification flips a tracked background monitor
                    # to a terminal status. spec-069 P3 (RC#3): a Workflow/Monitor task's monitor is
                    # registered under the TOOL's taskId, but this notification's task_id is a DIFFERENT
                    # internal id — so we also pass tool_use_id, the stable shared key, and _monitor_update
                    # falls back to matching by it. only_existing guard → no phantom monitor is spawned.
                    try:
                        # spec-071: shared superset status map — the old inline map lacked
                        # killed/cancelled, so those flips were silently lost in-turn.
                        _nd = _notification_monitor_delta(msg)
                        _note_task_end(_own_entry, _nd)
                        if _monitor_update_cb and _nd:
                            print(f"[monitor] task-notification id={_nd['id']} tool_use_id={_nd.get('tool_use_id')} → {_nd['status']}")
                            _monitor_update_cb(session_key, _nd, only_existing=True)
                    except Exception:
                        pass
                    yield {
                        "type": "subagent",
                        "subtype": "notification",
                        "task_id": msg.task_id,
                        "description": msg.summary,   # notification has no description field
                        "status": msg.status,
                        "summary": msg.summary,
                        "last_tool_name": None,
                        "task_type": _sub_task_types.get(msg.task_id) or None,
                        # docs/internal/sdk-feature-audit/02-subagent-output.md: the CLI always
                        # names an on-disk file alongside a task-completion notification
                        # (required field on TaskNotificationMessage); surface it so the cockpit
                        # can offer the raw output even when the agent forgot to cockpit-file it.
                        # getattr(..., None) is defensive only — the SDK guarantees this key.
                        "output_file": getattr(msg, "output_file", None),
                    }
                elif isinstance(msg, TaskUpdatedMessage):
                    # spec-071: a background task's terminal state can arrive ONLY here (per SDK
                    # docs — e.g. TaskStop reports status="killed" with the notification
                    # suppressed). Flip the monitor from this message too; no yield (UI noise).
                    try:
                        _nd = _notification_monitor_delta(msg)
                        _note_task_end(_own_entry, _nd)
                        if _monitor_update_cb and _nd:
                            print(f"[monitor] task-updated id={_nd['id']} → {_nd['status']}")
                            _monitor_update_cb(session_key, _nd, only_existing=True)
                    except Exception:
                        pass
                elif msg.subtype == "init":
                    if isinstance(msg.data, dict) and msg.data.get("session_id"):
                        _meter.session_id = msg.data["session_id"]
                    if _mark_pending_new:
                        _mark_pending_new = False
                        try:
                            _new_sid = (msg.data or {}).get("session_id") if isinstance(msg.data, dict) else None
                            if _new_sid:
                                _mark_sid = _new_sid
                                _mark_record(_new_sid, 0)
                        except Exception:
                            pass
                    # FIX 1(a): capture the actual model the SDK initialised with.
                    # The init SystemMessage carries {"type":"system","subtype":"init","data":{...}}
                    # where data["model"] is the full model id (e.g. "claude-fable-5").
                    # Keep it silent (no yield) unless a family mismatch is detected below.
                    _init_model = (msg.data or {}).get("model") if isinstance(msg.data, dict) else None
                    if _init_model:
                        served_model = str(_init_model)
                    # FIX 1(b): emit model_info event ONCE if served family != requested alias.
                    # Family match rule: requested alias substring present in served id.
                    # "fable" in "claude-fable-5" → match; "opus" in "claude-opus-4-8" → match.
                    if served_model and resolved_model:
                        # Normalise: strip "claude-" prefix to get the family token (fable, opus, sonnet…)
                        _req_alias = (resolved_model or "").replace("claude-", "").split("-")[0]
                        _mismatch = _req_alias not in served_model.lower()
                        if _mismatch and not _mismatch_told:
                            _mismatch_told = True
                            yield {
                                "type": "model_info",
                                "requested": resolved_model,
                                "served": served_model,
                                "fallback": True,
                            }
                elif msg.subtype in _FALLBACK_SUBTYPES:
                    # The CLI switched models mid-session — tell the operator and leave a
                    # durable trace (the strip in the chat is live-only).
                    _fb = _model_fallback_event(msg, resolved_model)
                    if _fb is not None:
                        print(f"[model] {session_key}: fallback {_fb['requested']} → "
                              f"{_fb['served']} ({_fb['reason']})")
                        try:
                            if _timeline_append_cb:
                                _timeline_append_cb(session_key, {
                                    "kind": "model_fallback", "requested": _fb["requested"],
                                    "served": _fb["served"], "reason": _fb["reason"],
                                    "scope": _fb["scope"]})
                        except Exception:
                            pass
                        yield _fb
                elif msg.subtype == "status" and not _of_subagent(msg):
                    _kind, _err = _compaction_status(msg)
                    _ev = None
                    if _kind == "compacting":
                        _ev = _meter.compaction_started(
                            "manual" if _context_meter.is_compact_command(prompt) else "auto")
                    elif _kind == "failed":
                        _ev = _meter.compaction_failed(_err)
                        print(f"[compact] {session_key}: not compacted: {_err}")
                    if _ev:
                        yield _ev
                elif msg.subtype == "compact_boundary" and not _of_subagent(msg):
                    # From here the session goes on from the summary. The segment's size is the
                    # MAX usage seen, so it starts over — and the pre-compaction usage must not
                    # describe what follows.
                    _turn_max_pt = None
                    last_usage = {}
                    _facts = await _context_usage(client, CONTEXT_USAGE_BOUNDARY_TIMEOUT_SEC)
                    _meter.limits_asked = _meter.limits_asked or _facts is not None
                    _cev = _meter.compaction_done(_compact_event(msg), _facts)
                    print(f"[compact] {session_key}: {_cev['trigger']} "
                          f"{_cev['pre_tokens']} -> {_cev['post_tokens']} tokens")
                    _held.append(_cev)
                    await asyncio.to_thread(_remember_compaction, _data_dir, _meter, _cev)
                    if _cev["item_id"]:
                        for _ev in _held_compaction():
                            yield _ev
                else:
                    # Other SystemMessage subtypes remain silent toward the UI, but a NEW
                    # subtype from a newer CLI must not vanish from observability entirely —
                    # log each distinct one once per process (root-fix C).
                    _st = str(getattr(msg, "subtype", None) or "?")
                    if _st not in _UNKNOWN_SUBTYPES_SEEN:
                        _UNKNOWN_SUBTYPES_SEEN.add(_st)
                        print(f"[engine] unhandled SystemMessage subtype {_st!r} observed "
                              f"({session_key}) — logged once for observability")

        # The stream closed without a result: a compaction still open ends here.
        if _meter.compacting or _held:
            for _ev in _end_compaction("the CLI stream ended")[0]:
                yield _ev

    def _end_compaction(error: str, cancelled: bool = False) -> "tuple[list, bool]":
        """spec-102 §4.2: the turn died while compacting. -> (events to yield first, whether the
        error itself is swallowed). A manual compaction that failed lost nothing: it ends with a
        normal result that keeps the old size. An automatic one is followed by the error."""
        held = _held_compaction()     # it finished; only its event was still waiting
        failed = _meter.compaction_failed(error, cancelled)
        if failed is None:
            return held, False
        if failed["trigger"] != "manual":
            return [failed], False
        fields = _meter.fields()
        return [failed, _meter.event(), {
            "type": "result", "session_id": _meter.session_id, "cost_usd": None, **fields,
            "cache_ttl_sec": None, "api_error_status": None, "cache_read_tokens": 0,
            "fresh_tokens": 0, "prompt_tokens": _meter.tokens, "cache_hit_pct": 0,
            "duration_ms": (round(time.monotonic() * 1000 - _turn_start_ms)
                            if _turn_start_ms else None),
            "structured_output": None, "model_served": None, "stop_reason": None,
            "terminal_reason": None, "is_error": False, "origin": None, "errors": None,
            "model_requested": resolved_model, "canonical_served": None, "model_usage": None,
        }], True

    # ── Spec-028 Phase 2: live-client branch (flag-gated, ephemeral=False only) ──────────────────
    # When PERSISTENT_CLIENT=0 (default) _get_or_create_live_client returns None immediately and
    # we fall through to the pre-028 `async with` path — byte-identical behaviour.
    try:
        live = await _get_or_create_live_client(
            ctx, session_key, opts, ephemeral=ephemeral,
            stable_append_hash=_stable_append_hash, effort=_eff_effort,
            memory_mode=_memory_mode, account=_account_id, backend=_backend_key,
            chat_id=chat_id,
        )
    except TurnMustWait as _pinned:
        yield {"type": "error", "exc": _pinned}
        _running.pop(session_key, None)
        return
    except Exception as _lc_exc:
        # Live-client setup failure must never silently swallow the turn — degrade gracefully.
        print(f"[live-client] setup failed for {session_key} ({_lc_exc!r}), falling back to fresh client")
        live = None

    # spec-080 C1 (spec-082 A: same for ask turns): a client pinned by live background children
    # is reused on fingerprint mismatch (deferred reconnect). For a GATED turn that reuse is
    # fatal-but-silent: the old client has no can_use_tool bound and the CLI subprocess is still
    # in bypassPermissions — the turn would execute full-auto with no gate and no error. Abort
    # loudly instead.
    if (plan_mode or ask_mode) and live is not None and not _plan_client_fingerprint_ok(
            ctx, session_key, opts, _stable_append_hash, _eff_effort, _memory_mode, _account_id,
            backend=_backend_key):
        _mode_name = "Plan mode" if plan_mode else "Ask mode"
        print(f"[{'plan' if plan_mode else 'ask'}-gate] {session_key}: live client pinned by "
              f"running background tasks — aborting gated turn instead of running ungated")
        yield {"type": "error", "exc": _GatedTurnPinned(
            f"{_mode_name} could not activate: this session's client is pinned by still-running "
            f"background tasks and cannot be reconnected. Wait for them to finish "
            "(or stop them) and resend the message.")}
        _running.pop(session_key, None)
        return

    # Dispatcher state for the gate callbacks (read at call time, never captured). The key is the
    # project's, and agents of a plan may still be running behind that gate, so it moves only for a turn
    # that has got the chat's client: not for one that is told to wait, not for a run with a client of
    # its own (a board card), and not for a `/compact`, which says nothing about the plan.
    if plan_mode or ask_mode or not (ephemeral or _context_meter.is_compact_command(prompt)):
        if plan_mode:
            _plan_turn_chat[session_key] = chat_id
            _plan_write_paths.pop(session_key, None)
        else:
            _plan_turn_chat.pop(session_key, None)
            _retire_plan_client(ctx, session_key)
        _plan_gate_approved.pop(session_key, None)
        if ask_mode:
            _ask_turn_chat[session_key] = chat_id
        else:
            _ask_turn_chat.pop(session_key, None)

    if live is not None:
        # ── Persistent-client path ────────────────────────────────────────────────────────────────
        # The client is already connected; we skip __aenter__ / __aexit__.
        # running[session_key] is set here (replacing the True placeholder) so the watchdog and
        # /stop command can interrupt mid-turn.  We MUST pop it in finally (the adapter's finally
        # also pops it, making this double-safe).
        # We do NOT call client.disconnect() — the live-client registry owns the lifecycle.
        # spec-071: the engine turn is the sole stream consumer — pause the between-turns drain
        # BEFORE query() so exactly one reader pulls from the SDK message buffer at a time.
        _lc_registry: "dict[str, _LiveEntry]" = (ctx or {}).get("live_clients", _live_clients)
        _lc_entry = _lc_registry.get(session_key)
        if _lc_entry is not None and _lc_entry.client is live:
            await _stop_drain(_lc_entry)
        _running[session_key] = live
        try:
            async for event in _process_messages(live):
                if _lc_entry is not None:
                    _lc_entry.last_message = time.monotonic()
                yield event
        except ProcessError as exc:
            if exc.exit_code == 143:
                # SIGTERM to the CLI subprocess — expected on interrupt/stop/service shutdown.
                # Log concisely and do not propagate; avoids asyncio "never retrieved" noise.
                print(f"[engine] subprocess terminated (143) — expected on interrupt/shutdown ({session_key})")
                _record_turn_abort(session_key, "terminated", str(exc))
                for _ev in _end_compaction(str(exc), cancelled=True)[0]:
                    yield _ev
            else:
                # Subprocess state is unknown after an error — evict so the next turn reconnects fresh.
                _hint = _buffer_overflow_hint(exc)
                if _hint:
                    print(f"[engine] {_hint} ({session_key})")
                print(f"[live-client] error during turn for {session_key} ({exc!r}) — evicting")
                _reason, _sub, _errs = _abort_reason_for(exc, _hint)
                _record_turn_abort(session_key, _reason, str(exc),
                                   sdk_subtype=_sub, sdk_errors=_errs)
                await _evict_live_client(session_key, ctx)
                _events, _swallow = _end_compaction(str(exc))
                for _ev in _events:
                    yield _ev
                if not _swallow:
                    yield {"type": "error", "exc": exc}
        except Exception as exc:
            # Subprocess state is unknown after an error — evict so the next turn reconnects fresh.
            _hint = _buffer_overflow_hint(exc)
            if _hint:
                print(f"[engine] {_hint} ({session_key})")
            print(f"[live-client] error during turn for {session_key} ({exc!r}) — evicting")
            _reason, _sub, _errs = _abort_reason_for(exc, _hint)
            _record_turn_abort(session_key, _reason, str(exc),
                               sdk_subtype=_sub, sdk_errors=_errs)
            await _evict_live_client(session_key, ctx)
            _events, _swallow = _end_compaction(str(exc) or type(exc).__name__)
            for _ev in _events:
                yield _ev
            if not _swallow:
                yield {"type": "error", "exc": exc}
        finally:
            # DO NOT disconnect — the live client must survive for the next turn.
            # The adapter (safe_run / api_project_chat finally) clears running[k] separately;
            # we do it here too as a safety net for ctx-isolated callers.
            _running.pop(session_key, None)
            _held_compaction()  # a cancelled turn: the compaction still happened
            # spec-071: resume the between-turns drain (skip if the entry was evicted mid-turn).
            _lc_entry = _lc_registry.get(session_key)
            if _lc_entry is not None and _lc_entry.client is live:
                if _lc_entry.unheard:
                    _lc_entry.expect_turn()
                _start_drain(_lc_entry, ctx)
    else:
        # ── Standard fresh-client path (pre-028 behaviour, unchanged) ────────────────────────────
        try:
            async with ClaudeSDKClient(options=opts) as client:
                _running[session_key] = client  # replace True-placeholder (for /stop)
                async for event in _process_messages(client):
                    yield event
                for _tid in _work:
                    with contextlib.suppress(Exception):
                        if _monitor_update_cb:
                            _monitor_update_cb(session_key, {
                                "id": _tid, "status": "stopped" if _meter.stop_flag[0] else "failed",
                                "tail": "(stopped: the run that started it has ended)"}, only_existing=True)
        except ProcessError as exc:
            if exc.exit_code == 143:
                # SIGTERM to the CLI subprocess — expected on interrupt/stop/service shutdown.
                # Log concisely and do not propagate; avoids asyncio "never retrieved" noise.
                print(f"[engine] subprocess terminated (143) — expected on interrupt/shutdown ({session_key})")
                _record_turn_abort(session_key, "terminated", str(exc))
                for _ev in _end_compaction(str(exc), cancelled=True)[0]:
                    yield _ev
            else:
                _hint = _buffer_overflow_hint(exc)
                if _hint:
                    print(f"[engine] {_hint} ({session_key})")
                _reason, _sub, _errs = _abort_reason_for(exc, _hint)
                _record_turn_abort(session_key, _reason, str(exc),
                                   sdk_subtype=_sub, sdk_errors=_errs)
                _events, _swallow = _end_compaction(str(exc))
                for _ev in _events:
                    yield _ev
                if not _swallow:
                    yield {"type": "error", "exc": exc}
        except Exception as exc:
            _hint = _buffer_overflow_hint(exc)
            if _hint:
                print(f"[engine] {_hint} ({session_key})")
            _reason, _sub, _errs = _abort_reason_for(exc, _hint)
            _record_turn_abort(session_key, _reason, str(exc),
                               sdk_subtype=_sub, sdk_errors=_errs)
            _events, _swallow = _end_compaction(str(exc) or type(exc).__name__)
            for _ev in _events:
                yield _ev
            if not _swallow:
                yield {"type": "error", "exc": exc}
        finally:
            _held_compaction()  # a cancelled turn: the compaction still happened


def _build_ctx(*, web_port: int = None, web_password: str = None) -> dict:
    """Build the shared context dict passed to webapp.start().

    Values come from module-level state so the cockpit and kanban auto-run share
    the same topics/sessions/running/etc. dicts.

    Also registers webapp callbacks to avoid circular import in hooks.

    web_port, web_password: passed in from bot.py (it already read + applied env).
    """
    import webapp as _webapp  # lazy — called only at startup after webapp is fully loaded
    _register_webapp_callbacks(_webapp._timeline_append, _webapp._bus_publish, _webapp._monitor_update,
                               _webapp._has_live_agent_monitors, _webapp._bg_run_event,
                               create_pending_plan=_webapp.create_pending_plan,
                               resolve_plan=_webapp.resolve_decision,
                               pending_plan_id=_webapp._pending_plan_id,
                               create_pending_tool=_webapp.create_pending_tool_decision,
                               running_stream_agents=_webapp._running_stream_agents,
                               client_replaced=_webapp._client_replaced)

    _web_port = web_port if web_port is not None else int(os.getenv("WEB_PORT", "8787"))
    _web_password = web_password if web_password is not None else _rs.get("WEB_PASSWORD", "")

    return {
        "port": _web_port,
        "password": _web_password,
        "topics": topics,
        "sessions": sessions,
        "running": running,
        "costs": costs,
        "rate_limits": rate_limits,
        "resolve_project": resolve_project,
        "REGISTRY": REGISTRY,
        "save_sessions": save_sessions,
        "save_topics": save_topics,
        "DATA": DATA,
        "DEFAULT_CWD": DEFAULT_CWD,
        "DEFAULT_MODEL": DEFAULT_MODEL,
        "VAULT_PROJECTS": Path(os.environ["VAULT_PROJECTS"]) if os.environ.get("VAULT_PROJECTS") else None,
        "HERE": HERE,
        # Engine + models for kanban auto-run
        "run_engine": run_engine,
        "MODELS": MODELS,
        "DEFAULT_AGENTS": DEFAULT_AGENTS,
        # Per-project agents_config helper (Spec 017 Phase C)
        "_build_agents_kwargs": _build_agents_kwargs,
        # Spec-021 Phase 4 / spec-042: pending handoff summaries awaiting injection (shared with webapp via ctx)
        "pending_handoff": pending_handoff,
        # spec-042: callable to persist pending_handoff to disk (save_handoff in engine.py).
        "save_handoff": save_handoff,
        # Context early-warn: tracks session keys that have already fired the CONTEXT_WARN_AT alert.
        # Shared by reference — webapp.py reads/writes it via ctx["context_warned"].
        "context_warned": context_warned,
        # Spec-028: persistent-client feature flag + registry (exported so webapp can read without
        # importing bot.py; webapp passes ctx to run_engine which reads these fields).
        "PERSISTENT_CLIENT": PERSISTENT_CLIENT,
        "live_clients": _live_clients,
        # spec-039: eviction callable exposed via ctx so webapp.py can evict live clients
        # without importing bot.py.  Signature: async (session_key: str, ctx: dict|None) -> None.
        "evict_live_client": _evict_live_client,
        # session rewind (docs/internal/sdk-feature-audit/04-session-rewind.md): exposed via
        # ctx so webapp.py can fork a conversation without importing engine.py directly
        # (same anti-circular-import convention as evict_live_client/run_engine above).
        "rewind_conversation": rewind_conversation,
        # webapp calls this after a rewind or a forget-from-here cut the conversation.
        "reset_turn_context": reset_turn_context,
        "rewind_refused_hint": _rewind_refused_hint,
        # spec-080: pending-plan store hooks exposed via ctx so e2e_fake_engine (which never
        # touches engine.py's private callback registry) can drive the exact same store.
        "create_pending_plan": _webapp.create_pending_plan,
        "resolve_plan": _webapp.resolve_plan,
        # spec-034 L2: board reconciler callable (webapp.py must not import bot.py directly)
        "reconcile_board": reconcile_board,
    }


async def _graceful_shutdown(registry: "dict[str, object]") -> None:
    """Flush session state and evict all live clients on process shutdown.

    spec-039 safety constraint (cgroup gotcha): this function MUST NOT call
    systemctl, kill, or os._exit — it only persists state on the way down.
    Process termination is owned entirely by systemd.  Idempotent and exception-safe.

    `registry` is the live-client dict to drain (in production: the module-level
    `_live_clients`).  Eviction is done via a synthetic ctx so _evict_live_client
    pops from the correct dict regardless of whether it matches `_live_clients`.
    """
    # 1. Persist in-flight session_ids so the next startup can resume them.
    try:
        save_sessions()
        print("[shutdown] sessions.json flushed")
    except Exception as exc:
        print(f"[shutdown] WARNING: failed to flush sessions.json: {exc!r}")

    # 2. Gracefully disconnect all live CLI subprocesses.
    if not registry:
        return
    keys = list(registry.keys())
    print(f"[shutdown] evicting {len(keys)} live client(s): {keys}")
    # Build a synthetic ctx so _evict_live_client targets `registry`, not `_live_clients`,
    # in the rare case they are different objects (tests, future multi-registry setups).
    _shutdown_ctx = {"live_clients": registry}
    for key in keys:
        try:
            await _evict_live_client(key, _shutdown_ctx)
        except Exception as exc:
            print(f"[shutdown] WARNING: eviction failed for {key}: {exc!r}")
