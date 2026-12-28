> ARCHITECTURE = code map (where to find what). Gotchas → CLAUDE.md. HTTP contract → docs/API.md. Running → CONTRIBUTING.md.

# ARCHITECTURE.md — Cardloop

Navigation guide for the codebase. Source of truth = the code; this file is the map. Changing behavior → find the right file and line here.

> Cardloop — a browser IDE for managing projects via Claude Code, Codex or Grok Build. Claude remains the default; provider choice is pinned per web chat/card run.
> **Single process** (aiohttp): `bot.py` imports `webapp.py` and runs the cockpit in the same event loop. Shared `running` lock → no race condition between channels on the same cwd.

```
┌─────────────────────────────────────────────────────────────────┐
│                      SINGLE PYTHON PROCESS                       │
│                                                                  │
│  Cockpit / Kanban ─┬─► run_engine() ───────► Claude SDK         │
│                    ├─► run_codex_engine() ─► Codex SDK          │
│                    └─► run_grok_engine() ──► grok CLI (ACP)     │
│                                                                  │
│  Shared state: running{} · sessions{} · topics{} (via ctx)      │
└─────────────────────────────────────────────────────────────────┘
```

---

## Core: `bot.py` + provider engines

`bot.py` — web-only launcher: loads env/auth, builds `ctx`, starts the cockpit.

### Engine (transport-independent core)
- **`run_engine(...)` (engine.py)** — `async def -> AsyncGenerator[dict, None]`. Drives the Claude Agent SDK, yields events `{tool|text|result|rate_limit|error}`. **Transport-agnostic.** All channels are its consumers. Change agent logic → here.
- **`run_codex_engine(...)` (codex_engine.py)** — isolated optional adapter for ChatGPT subscription-authenticated Codex threads. Handles discovery, start/resume/read/list, normalized events, usage, plan sandbox, native subagents, and interrupt. It is lazy-imported and gated by `CODEX_ENABLED`.
- **`run_grok_engine(...)` (grok_engine.py)** — isolated optional adapter for the official `grok` CLI on a SuperGrok subscription (spec-095). One `grok agent --no-leader stdio` process per turn spoken to over ACP; hermetic env allowlist; a generated custom sandbox profile + login in its own `GROK_HOME` (`<data>-grok-home`, NEXT TO the data dir — the data dir is hidden from the model as one directory); a data dir or home reached through a symlink in the project is refused; the first verified login is pinned (`<data>/grok_account.json`) because `auth.json` is writable by the model's shell; folder trust pinned; a wire tripwire for MCP/hook starts; a cached real-turn sandbox-denial probe gates availability; `GrokTurn.interrupt()` is the Stop handle. Gated by `GROK_ENABLED` only: choosing Grok in the picker is the consent (no per-project switch). Runbook → `docs/GROK.md`, traps → GOTCHAS.md §Grok.
- **`context_meter.py`** (spec-102) — the one context policy for every engine, a leaf module (standard library only): the `ContextReading` fields and thresholds (`reading`, `compact_at`, `early_due`), the `/compact` command (`is_compact_command`), and the store of the last measured size per session, `data/context_readings.json` (`remember`, `recall`, `limits_for`, `drop`; numbers and ids, never text).
- **Context events** — besides the events above, every chat engine yields `context` (a `ContextReading`), `compact_start`, `compact` and `compact_failed`, and calls `ctx["note_compaction"]` when a compaction finishes (`webapp._note_compaction`: the `session_compacted` timeline row). The meter has two sources, `context` events and the history response. Contract: docs/API.md, Context and compaction.
- **`grok_history.py`** — disk reader for Grok sessions under `<GROK_HOME>/sessions/<urlencoded cwd>/<id>/`: `history_feed` (rows plus `feed_id`; a compacted session is read from `updates.jsonl`), `history_messages` (display rows, 100 cap), `list_sessions`, `session_exists`, `session_context`, `search_sessions`. Blocking IO (call via `run_in_executor`); its rows are untrusted (the model's own shell can write them).
- **`grok_usage.py`** — reader/aggregator of the engine's own ledgers `data/grok_usage.jsonl` and `data/grok_limit_errors.jsonl`; `summary()` is the `providers.grok` block of `/api/usage/dashboard` (`limits` always `null`, `notional_usd` = API-equivalent, local 5 h / 7 d counters).
- **`grok_jsonl.py`** — shared bounded JSONL readers (`open_regular`, `read_small`, `iter_jsonl`: `O_NOFOLLOW`, regular files only, byte windows, giant/malformed lines skipped) used by `grok_history` and `grok_usage`.
- **`grok_sends.py`** — the send ledger `data/grok_sent/<session-id>`: SHA-256 of every prompt the cockpit sent into a Grok session, written through `ProviderSpec.note_send`; `tag_rows` marks a user row `verified` only if it matches, and `handoff.build_handoff` never carries an unverified one as a constraint.
- **`providers.py`** — the provider table (`ProviderSpec`, spec-095 D6): which ctx key holds a provider's engine factory, which chat-record field persists its resume id, which engine kwarg takes it, which `result` event key brings the new id back, its model field/default and capability map. Every run site resolves its provider through it (`providers.get(name)`, strict) so adding a provider is one `register(...)` plus its engine, not an edit at every `provider == "codex"` branch. It also carries an optional per-project `gate` (no provider uses it since 2026-10-03; the only caller is `webapp._provider_gate_refusal`), the `send_ledger` hook and the `session_exists` hook.
- **Engine consumers:**
  - `_run_card(...)` in **webapp.py** — card auto-run.
  - `api_project_chat` in **webapp.py** — web chat (SSE consumer).
- **Sub-agent roster (`roles.py`, spec-091)** — declarative, cockpit-editable `AgentDefinition`s for the Task/Workflow tool: a three-tier file registry (builtin ships in git → global → project), whole-file override by name. `run_engine` compiles it via `roles.compile_agents(roles.load_roles(cwd))`; `DEFAULT_AGENTS` in engine.py is only the fallback for a broken/partial install (zero role files resolved) — a normal checkout never reaches it.
- **Bash deny guard (`command_guard.py`)** — the last-resort PreToolUse(Bash) hook. `command_guard.classify_command` (pure, stdlib only) lexes the command into simple commands and applies argv-level rules: host-irreversible shapes (rm/chmod on `/` or `$HOME`, force push to master/main, hard reset, `~/.ssh` writes, `docker system prune`, mkfs, dd to a device, fork bomb) and every way of skipping git hooks (`--no-verify`, `-n`, `core.hooksPath`, `SKIP_SECRET_SCAN`). `engine._dangerous_command_guard_hook` wraps it, audits every deny as `[project] DENY: <rule-id>: <command>` (the project comes from a cwd registry that `run_engine` fills) and is registered next to the bundle-grep guard in `run_engine`. Details and limits: GOTCHAS.md, Security.

### Concurrency / state
- **`running{key: bool}`** — per-`cwd` lock. Reserved SYNCHRONOUSLY before the first await, released in `finally`. Guards against two parallel processes on the same project.
- **`sessions{key: session_id}`** (LAYER 2, `data/sessions.json`) — Claude-only legacy cache, cleared by `/reset`. Codex thread IDs and Grok session IDs live only in provider-pinned chat/free-chat records.
- **`topics{key: {project,cwd,model,log_cmd,...}}`** (LAYER 1, `data/topics.json`) — channel→project mapping, permanent.

### Project registry
- `build_registry()` (bot.py:154), `resolve_project(name)` (bot.py:166), `_home_sub(*parts)` (bot.py:122) — paths from `Path.home()` (no hardcoded `/home/<user>`). New project → alias in `_REG_RAW` or auto-scan `~`.

### Utilities
- `audit()` + `_is_destructive()` — full-auto audit log in `data/audit/`.

### Startup
- `main()` (bot.py) — loads env/auth, builds `ctx` (a dict of shared state references), calls `webapp.start(app, ctx)`.

---

## Cockpit: `webapp.py` (~3730 lines, 57 routes)

aiohttp server. **Does NOT import `bot.py`** (would double the state!) — everything comes via `ctx` (passed from `bot.py:_on_start`).

- **`AppCtx(TypedDict, total=False)` (webapp.py:1479)** — types for `ctx`: `topics/sessions/running/resolve_project/run_engine/DATA/HERE/...`. At runtime it's a plain dict; the annotation exists for readability. **Want to know what's available in webapp — see AppCtx.**
- `start(app, ctx)` — registers all routes + middleware. **Full route list → `docs/API.md`.**
- **Auth:** cookie `cops_auth`, `_derive_token` via `hashlib.scrypt` (salt `WEB_COOKIE_SALT`), `secure/httponly/samesite`, rate-limit 5 fails/5min → 429. Middleware on `/api/*` except `/api/health`, `/api/login`.

### Key handler groups (named `api_*`)
| Area | Handlers | Notes |
|---|---|---|
| Projects | `api_projects`, `api_new_project`, `api_rename`, `api_health`, `api_git_sync` | rename migrates SDK sessions+Timeline (`_migrate_cwd_keyed_state`) |
| Settings (f2ba02) | `api_settings_get/post` (global `data/settings.json`), `api_project_settings_get/post` (topics.json) | `_get_global_setting`/`_git_enabled`/`_effective_default_model`; git_enabled=false → run-mode legacy |
| Board/Tasks | `api_project_tasks`, `api_create_task`, `api_move_task`, `api_delete_task`, `api_update_task`, `api_card_run`, `api_tasks_done` | `card_id` validated by `_valid_card_id`/`_CARD_ID_RE` |
| Auto-run | **`_run_card`** → `_write_sidecar` + `_move_card_after_run` | split into helpers. Move to In Progress → run_engine |
| Chat/SSE | `api_project_chat`, `api_chat_stop`, `_sse_stream`, `api_activity_stream` | shared `_sse_stream` |
| Files | `api_project_files`, `api_project_file`, `api_global_files`, `api_global_file` | shared `_read_file_content`; anti-traversal `_resolve_safe`/`_resolve_global_safe` |
| Prompts | `api_prompts` (CRUD) | `data/prompts.json` |
| Sessions | `api_project_sessions`, `api_project_set_session`, `api_project_session_history`, `_grok_session_messages` | Routes by active provider: Claude transcripts, native Codex threads, or Grok session files (verified-tagged). Claude history pages come from `history_index.py` (per-file message-offset index); `session_links.py` + `_prev_session_info` name the session a chat continued from after a context reset (`prev_session`) |
| Usage | `api_usage`, `api_usage_dashboard` | Claude oauth limits plus provider-filtered Claude/Codex/Grok turn and token totals (`providers.grok` only while Grok is enabled) |
| Provider gate seam (spec-095) | `_provider_gate_refusal`, `_gated_engine`, `_gate_project`, `_grok_info`, `api_project_chat_handoff`, `_rotate_adapter_chat` | ONE choke point for a per-project provider gate at every selection and run site (409 / error event) — INERT since 2026-10-03, no provider registers a gate (choosing Grok is the consent); registry row for Grok (bounded 4 s wait, omitted when disabled); handoff out of Grok re-read server-side; adapter-chat rotation |
| Project memory | `api_project_memory` (GET), `api_project_memory_write` (POST), `api_project_memory_delete` (DELETE) | Path: `<cwd>/.claude-ops/memory/` (new) + fallback to `~/.claude/projects/<cwd>/memory/` (legacy). Agent writes via normal Write. Helpers: `_project_memory_dir`, `_memory_read_all`, `_memory_write`, `_memory_delete`, `_memory_reindex`. Names validated by `_valid_memory_name` (slug-regex). |
| **Project secrets** (Spec 007) | `api_project_secrets` (GET), `api_project_secrets_set` (POST), `api_project_secrets_delete` (DELETE) | Path: `<cwd>/.claude-ops/secrets/secrets.env` (chmod 600, gitignored). **Values are NEVER returned via API** — only key names. Helpers: `_project_secrets_path`, `_secrets_read`, `_secrets_write`, `_secrets_set`, `_secrets_delete`, `_secrets_ensure_gitignore`. Keys validated by `_SECRETS_KEY_RE = ^[A-Z_][A-Z0-9_]*$`. Limits: 8KB/value, 100 keys. |
| **Timeline** (Spec 008) | `api_project_timeline` (GET) | Persistent event bus log. Helpers: `_timeline_init`, `_timeline_path`, `_timeline_append`, `_timeline_slug_from_cwd`, `_timeline_read_events`. Hook in `_bus_publish` — single write point. File: `data/timeline/<slug>.jsonl` (+ `.jsonl.1` backup). env field is never written. |
| Misc | `api_logs`, `api_claude_md`, `api_audit`, `api_upgrade`, `api_scan_errors`, `_ingest_errors_to_board` | |
| Subprocess | `_run_log_cmd`, `_run_test_cmd`, `api_project_logs` | `create_subprocess_exec(*shlex.split())` — NOT shell |

---

## Frontend: `web/src/` (React + Vite + TS, 39 files)

```
web/src/
├── main.tsx                  entry point
├── App.tsx                   root: projects, tabs, polling
├── api.ts                    HTTP client (VITE_BACKEND_URL || localhost:8787)
├── types.ts                  types (ChatSSEEvent etc.)
├── i18n/
│   ├── en.ts                 UI string keys (the only locale)
│   └── index.ts              export const t = en
├── lib/
│   ├── storage.ts            readLS/writeLS (localStorage)
│   ├── providers.ts          ⭐ the ONE provider table (Claude/Codex/Grok): label, tag, continuity + model field, servesDefaultModel, reportsLimits; mirrors providers.py
│   ├── providerUsage.ts      Codex + Grok usage blocks → one shape · refusal.ts: the server's 409 sentence vs busy/stale · settingsPayload.ts: what Settings may POST
│   ├── contextMeter.ts       pure logic of the meter: chip, panel, banner, cache state, the one token formatter
│   ├── compaction.ts         "is a compaction running" reducer (no timers) + the compaction rows of the feed
│   ├── chatContext.ts        one reducer for what a chat knows about its context, and every reset of it
│   └── runtimeStatus.ts      the runtime pill's rows (Grok = muted "limits not reported")
├── hooks/
│   ├── useChatStream.ts      ⭐ chat SSE stream (reader, chunk-safe parsing)
│   ├── useAsyncLoad.ts       generic loading/error/data
│   ├── useClickOutside.ts
│   ├── useProjectActivity.tsx  activity bus
│   └── useUnreadTracker.ts
├── components/
│   ├── ProjectView.tsx       project container (tabs left + chat right)
│   ├── ProjectTabBar.tsx · Sidebar.tsx (DnD)
│   ├── ChatTab parts:        ToolBlock · SessionSelector · SessionContextPanel
│   ├── ContextMeter          the meter chip and banner · ContextPanel: what opens behind it
│   ├── SessionDialog         "Compact or start over", the same on every engine · CompactRow: a compaction in the feed
│   ├── FileExplorer.tsx      ⭐ shared for Files/GlobalFiles: tree + tabs + editor over /api/fs/* (FilePathBar · FileTabsBar · SplitHandle; state in lib/filesTabs.ts, paths in lib/fsPath.ts)
│   ├── Modal.tsx · ConfirmModal.tsx · Toast.tsx
│   ├── ErrorBoundary.tsx     ⭐ wraps ProjectView + each tab
│   ├── PromptPicker · SkillPicker · UsageBadge · ProjectStructureCard
│   ├── EditableMarkdown · HealthDot · LoginScreen · Spinner
├── tabs/                     overview | claude-md | logs | board | files | memory | secrets | timeline
│   ├── ChatTab.tsx           core + useChatStream
│   ├── BoardTab.tsx          kanban (isActive-guard on polling)
│   ├── FilesTab / GlobalFilesTab  (thin wrappers over FileExplorer)
│   ├── OverviewTab · LogsTab · MemoryTab · ClaudeMdTab · SecretsTab
│   └── TimelineTab.tsx       ⭐ Spec 008: history from GET /timeline + live via useProjectActivity (SSE reuse)
└── styles/                   ⭐ styles.css split into 11 partials
    ├── base.css (vars/theme/light) · layout · sidebar · tabbar · overview
    └── board · chat · files · modal · forms · timeline
        (root styles.css = 11 @import in cascade order)
```

---

## Timeline — event bus persistence (Spec 008)

Every event from `_bus_publish(session_key, event)` is additionally written to the project's JSONL log.

**Architecture:**
- Single write point — hook in `_bus_publish` calls `_timeline_append(session_key, event)`.
- `_timeline_init(ctx)` — called from `start()`, stores the `DATA/timeline/` path and a reference to `ctx["topics"]` in module-level variables `_TIMELINE_DATA_DIR` / `_TIMELINE_TOPICS`.
- `_timeline_path(session_key)` — resolves `session_key → cwd` via `_TIMELINE_TOPICS`, builds path `DATA/timeline/<slug>.jsonl`. If session_key not found — `_unknown.jsonl`.
- `_timeline_slug_from_cwd(cwd)` — `cwd.replace('/', '-')`, analogous to `_sdk_sessions_dir`.
- `_timeline_append(session_key, event)` — adds `ts=time.time()`, truncates `text` >2000 chars, excludes the `env` field (always), rotates >5MB → `.jsonl.1`. Swallows ALL exceptions.
- `_timeline_read_events(session_key, limit, before)` — reads `.jsonl` + `.jsonl.1`, parses gracefully (broken lines → skip), sorts by ts, paginates.

**Security:** the `env` field is excluded in `_timeline_append` — project secrets never reach the log. Verified by test `test_api_timeline_env_not_in_response`.

**Frontend:** `TimelineTab.tsx` — history via `GET /api/projects/{id}/timeline`, live events via `useProjectActivity` (reuses the existing SSE connection, no new socket opened).

---

## Secrets flow (Spec 007)

Project secrets are injected into the agent's env on every `run_engine` call:
- **Cockpit chat** (`webapp.py:api_project_chat`): `env=_secrets_read(cwd)`.
- **Cards** (`webapp.py:_run_card`): `env=_secrets_read(cwd)` from the main project cwd (not worktree).
- Agent sees secrets as `os.environ["MY_KEY"]` — standard environment variables.
- Secrets are NOT logged in `audit()` — that function only accepts (project, kind, text). env is never passed there.
- Secrets do NOT reach transcripts/sessions/sidecars — they live in the process env, not in text.

---

## Tests: `tests/` (see CLAUDE.md for the current counts)

`venv/bin/python -m pytest -q` (or `make test`). Fixtures — `conftest.py` (aiohttp client, tmp-cwd, mock ctx, `_auth_token`).
- **Critical:** `test_board_parser` (regression = lost tasks in production), `test_security` + `test_security_regressions` (path-traversal, card_id, rate-limit), `test_board_api`, `test_run_card`, `test_chat_sse`, `test_project_rename`, `test_ingest_errors`.
- **New (Spec 007):** `test_secrets` — 47 tests: path, round-trip, chmod 600, gitignore, key validation, limits, cwd isolation, audit non-leak, API GET/POST/DELETE with critical value non-leak test.
- **New (Spec 008):** `test_timeline` — 32 tests: slug stability, path resolve, append+ts+truncate+env-exclusion, 5MB rotation, bus_publish integration, graceful broken lines, backup .jsonl.1, API GET/limit/before/env-not-in-response.
---

## Data and operations

- `data/topics.json` (LAYER 1, permanent; per-project settings: model/notify_on_error/log_cmd/test_cmd/git_enabled) · `data/sessions.json` (LAYER 2, `/reset` clears) · `data/settings.json` (global settings f2ba02, mtime hot-reload) · `data/prompts.json` · `data/runs/<card>.md` (sidecars) · `data/audit/` · `data/inbox/` (uploaded files) · `data/timeline/<slug>.jsonl` (Timeline Spec 008). **`data/` is in .gitignore.**
- `.env` (secrets, not in git) · `.env.example` + `web/.env.example` (placeholders).
- **Grok (spec-095, only with `GROK_ENABLED`)** — state beside `data/`: `data-grok-home/` (its own login, sessions and the generated `config.toml` / `sandbox.toml`; mode 700), `grok_usage.jsonl` + `grok_limit_errors.jsonl` (engine-written ledgers, no rotation), `grok_sandbox_probe.json` (cached sandbox-denial verdict), `grok_sent/` (send ledger), `grok-canary/` (the probe's canary file). Tools: `tools/grok-acct` (`login` / `status` / `logout` under that home), `tools/grok_record_fixtures.py` (re-record `tests/fixtures/grok/*.jsonl` from the real CLI), `tools/grok-verify` (`check`: the CLI-bump gate — real-binary `grok_live` + egress canary + a fixture re-record diffed against the committed ones by event/field skeleton, then the `KNOWN_GOOD_VERSIONS` edit it prints but never applies; `soak`: a long run of tiny real turns with process/litter/size/egress watch; both borrow a login into a throwaway `GROK_HOME`). Test kit: `tests/fake_grok_acp.py` (fake CLI replaying the fixtures), pytest markers `grok_live` / `grok_canary` (real binary, opt-in), `tests/e2e/test_grok_*.py`.
- `cardloop.service` (systemd; unit name overridable via `CARDLOOP_SERVICE`) · **`restart-self.sh`** (THE ONLY way to restart from inside the agent — detached via systemd-run; details in CLAUDE.md).
- `TASKS.md` (board, sessions read this) · `DONE.md` (archive, sessions do NOT read this) · `docs/API.md` · `CONTRIBUTING.md` · `LICENSE` (MIT).

---

## Single task flow (end-to-end)

```
card→In Progress / web chat
  → reserve running[cwd] (synchronously)
  → (card C2) mode detector: git+clean → worktree, else legacy
  → (worktree) git worktree add .worktrees/card-<id> -b card-<id>
  → run_engine(cwd=effective_cwd) drives SDK, yields events
  → adapter renders (web: SSE / card: sidecar)
  → (worktree) auto-commit on branch card-<id>, diff vs base_branch
  → session_id saved, running released in finally
  → (card) → Review/Failed (surfaced in cockpit)
  → (C2-gate) user in Review sees diff + buttons:
      🧪 Check  → POST /check → _run_quality_gate(wt_path) → verdict safe/risky/unknown
                  (tests run IN the worktree; apply is NOT blocked — user decides)
      ✓ Apply   → git merge --no-ff card-<id> → Done (worktree removed)
      ✗ Discard → worktree+branch removed → Backlog
      Conflict  → 409, merge --abort, worktree intact, card stays in Review
```

### C2-gate: files
- `data/runs/<card_id>.md` — human-readable sidecar (agent response, diff)
- `data/runs/<card_id>.json` — machine-readable metadata (mode, branch, wt_path, has_changes, applied, discarded, gate:{verdict,ts})
