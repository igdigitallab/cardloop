// spec-095: the provider list lives in ONE table (lib/providers.ts); `Provider` is derived from
// it, so adding an engine there widens every `Provider`-typed field below at once.
import type { CompactEvent, CompactFailedEvent, CompactionInfo, CompactStartEvent } from './lib/compaction'
import type { ContextReading } from './lib/contextMeter'
import type { PlanWord } from './lib/planToggle'
import type { Provider } from './lib/providers'
export type { Provider }

export interface GitHealth {
  branch: string
  dirty: number
  unpushed: number
  /** GitHub visibility — private/public repo (null = not on GitHub / not yet determined) */
  visibility?: 'private' | 'public' | null
}

export interface ProjectHealth {
  git: GitHealth | null
}

export interface ProjectCapability {
  key: string
  label: string
  on: boolean
  hint: string
}
export interface ProjectStructureHealth {
  archetype: string
  capabilities: ProjectCapability[]
  security_warn: boolean
  security_hint: string | null
}

/** One real, actionable ailment found by the project health check (features/project_health). */
export interface HealthFinding {
  id: string
  severity: 'warn' | 'crit'
  title: string
  detail: string
  fix_hint: string
  /** Tells apart several findings of one check (e.g. which memory index, which settings file). */
  subject: string
  /** Only `project_settings_untrusted`: the operator may acknowledge it. */
  ackable?: boolean
  /** sha256 of the file the finding is about; posted back to acknowledge exactly that content. */
  ack_sha256?: string
}

/** GET /api/projects/{id}/health-check — an empty `findings` list means healthy (the pill is hidden). */
export interface ProjectHealthCheck {
  project_id: string
  name: string
  findings: HealthFinding[]
  checked_at: number | null
  took_ms: number
  errors: string[]
  skipped: string[]
}

export interface Project {
  id: string
  name: string
  cwd: string
  model: string
  /** Session key (e.g. "chat:thread" for projects, "free-<uuid>" for free chats). Backend `session_key`. */
  session_key: string
  health: ProjectHealth
  /** True for free chats (no TG/git, cwd=$HOME). */
  is_free?: boolean
  /** Active incidents (err-cards on the board outside Done). 🚨 badge in the sidebar. */
  incidents?: number
  /** Whether log/test sources are configured for the error scanner. */
  log_cmd?: string | null
  test_cmd?: string | null
  /** TG error notifications. OFF by default. */
  notify_on_error?: boolean
  /** Spec-024: virtual group label assigned to this project (null = ungrouped). */
  group?: string | null
  /** Spec-031: whether this project/free-chat is starred. */
  favorite?: boolean
  /** ops:b2a081 — true while an agent turn is in flight for this project. */
  running?: boolean
  /** ops:b2a081 — true when a turn just finished and the operator hasn't opened the tab yet. */
  awaiting?: boolean
  provider?: Provider
  board_provider?: Provider
  codex_model?: string
  /** spec-095: default model for Grok board cards / new Grok chats in this project. */
  grok_model?: string
  /** Claude subscription pinned to this project (null/undefined = follow the global choice). */
  account?: string | null
  /** spec-092 P3: inference endpoint pinned to this project. "" / absent = the cloud
   *  subscription; "ollama" = every turn of this project runs on the local box, and a chat
   *  cannot move itself back to the cloud. */
  backend?: string | null
}

export interface AgentProviderModel {
  value: string
  label: string
  default?: boolean
  default_reasoning?: string | null
  reasoning_levels: string[]
}

/** spec-092: one Claude subscription selectable as a runtime dimension.
 *  `available:false` means the credentials are missing or expired — the row must be shown
 *  and greyed, never hidden: an invisible account looks like an account that does not exist. */
export interface AgentProviderAccount {
  id: string
  label: string
  available: boolean
  /** True for the account a project/chat inherits when it pins none of its own. */
  active: boolean
  email?: string
  plan?: string
  /** Why it is unavailable — surfaced as the row's title attribute. */
  reason?: string
  /** Signed out (or credentials gone): the runtime menu offers "Log in" for it. */
  login_required?: boolean
  login_expires_at?: string | null
  /** The login ended or ends within days (the server owns the threshold). */
  login_ends_soon?: boolean
  /** The server swaps an INHERITED pin on this account for the global one (failed file check).
   *  A CLI-reported sign-out greys the row but does not swap — the turn is refused instead. */
  falls_back?: boolean
  /** Id of an earlier account signed in to the SAME subscription ("" = this one has its own). */
  same_login_as?: string
}

/** spec-092 P3: an inference endpoint this provider's harness can be pointed at.
 *  `id: ""` is the provider's own (cloud) endpoint; `"ollama"` is the local one. Listed even
 *  while unavailable so the operator can see it exists and read why it is down. */
export interface AgentProviderBackend {
  id: string
  label: string
  available: boolean
  /** `context_window`: what a local model really runs in; absent when the server does not know. */
  models: (AgentProviderModel | { value: string; label: string; context_window?: number })[]
  error?: string | null
}

export interface AgentProviderInfo {
  provider: Provider
  enabled: boolean
  available: boolean
  authenticated: boolean
  auth_type?: string | null
  models: AgentProviderModel[]
  reasoning_levels: string[]
  capabilities: Record<string, boolean>
  /** spec-092: always present (empty for providers with no account dimension). */
  accounts?: AgentProviderAccount[]
  /** spec-092 P3: always present (empty for providers with no backend dimension). */
  backends?: AgentProviderBackend[]
  error?: string | null
  subscription_label?: string
  /** spec-095: subscription plan the adapter reported (e.g. a Grok tier); optional. */
  plan_type?: string | null
  /** spec-095: extras the Grok row carries beyond Codex's (CLI build, advisories, sandbox facts).
   *  Declared so a reader sees the whole payload; no surface renders them yet. */
  version?: string | null
  warnings?: string[]
  sandbox?: { profile?: string; deny_count?: number; bwrap?: boolean; probe?: string }
}

// ─── Spec-024: Project Groups ────────────────────────────────────────────────

export interface ProjectGroups {
  /** Ordered list of group labels. */
  groups: string[]
  /** Map of project_id → group label. */
  assignments: Record<string, string>
}

export interface ClaudeMd {
  path: string
  content: string
  exists: boolean
}

export interface TaskCard {
  id: string
  text: string
  description?: string | null
  /** Card 43665f: optional per-card model override (opus/sonnet/haiku/fable). */
  model?: string | null
  provider?: Provider | null
  /** Card 5e1c0a: true when a spec sidecar (data/card-specs/<id>.md) exists. */
  has_spec?: boolean
}

/** GET /api/projects/{id}/cards/{card}/spec response. */
export interface CardSpec {
  exists: boolean
  content: string
}

/** Incident card = id starts with 'err-'. UI highlights it with a red border. */
export function isIncidentCard(card: TaskCard): boolean {
  return card.id.startsWith('err-')
}

export interface BoardColumn {
  key: string
  label: string
  cards: TaskCard[]
}

export interface Board {
  columns: BoardColumn[]
  done_count: number
  exists: boolean
  /** card_ids queued for sequential agent execution */
  queued?: string[]
}

// ─── Spec 009: quality gate result ───────────────────────────────────────────

export interface GateTestResult {
  detected: boolean
  ok: boolean
  cmd: string | null
  exit_code: number | null
  output: string
  timed_out: boolean
}

export interface GateResult {
  verdict: 'safe' | 'risky' | 'unknown'
  /** Reason for unknown verdict when no worktree (e.g. "legacy") */
  reason?: string
  tests: GateTestResult | null
  lint: null
}

// ─── C2-gate: worktree run meta ───────────────────────────────────────────

export interface RunMeta {
  card_id: string
  ts: string
  outcome: string
  mode: 'worktree' | 'legacy'
  branch: string | null
  base_branch: string | null
  wt_path: string | null
  has_changes: boolean
  applied: boolean
  discarded: boolean
}

export interface RunResult {
  content: string
  exists: boolean
  meta?: RunMeta | null
}

export interface TestResult {
  detected: boolean
  ok: boolean
  cmd: string | null
  exit_code: number | null
  timed_out?: boolean
  output: string
}

// ─── File Explorer ────────────────────────────────────────────────────────

export interface FileEntry {
  name: string
  type: 'dir' | 'file'
  size: number
}

export interface FileListing {
  path: string
  entries: FileEntry[]
}

export interface FileContent {
  path: string
  content: string
  lang: string
  size: number
  error?: string
}

// Explorer (absolute-path view, /api/fs/*)
export interface FsInfo {
  home: string
  /** Where the explorer opens: the project's cwd, or $HOME for the server-files view. */
  start: string
  roots: { path: string; label: string }[]
}

export interface FsCrumb {
  name: string
  path: string
  /** False above the reachable ceiling — shown as plain text, not a link. */
  ok: boolean
}

export interface FsListing {
  path: string
  /** null at the ceiling: there is nothing above to go up to. */
  parent: string | null
  crumbs: FsCrumb[]
  entries: FileEntry[]
  truncated: boolean
}

export interface FsFile {
  path: string
  lang: string
  size: number
  /** Opaque on-disk revision (a string: nanosecond mtimes do not survive JSON numbers). */
  rev: string
  content: string
  editable?: boolean
  error?: string
  /** Set for types the browser shows itself, from /api/fs/raw (no text content). */
  kind?: FsMediaKind
}

export type FsMediaKind = 'image' | 'pdf' | 'video' | 'audio'

/** A row of the explorer's "Recent" list. */
export interface FsRecent {
  path: string
  name: string
  /** Epoch seconds. */
  t: number
  /** "agent" = a Write/Edit tool call wrote it; "disk" = only its mtime says it changed. */
  src: 'agent' | 'disk'
  tool: string
  size: number
}

export interface FsStat {
  input: string
  path: string | null
  kind: 'dir' | 'file' | 'missing' | 'denied'
  /** Deepest reachable folder above a missing path. */
  nearest?: string
}

export type TabId = 'logs' | 'board' | 'files' | 'memory' | 'timeline' | 'settings' | 'specs' | 'browser' | 'agents'

// ─── Epic-lens: Spec list (GET /api/projects/{id}/epic-specs) ─────────────────

export interface EpicSpecCard {
  id: string
  text: string
  column?: string
}

export interface EpicSpec {
  spec_id: string
  title: string
  status: string
  name: string
  cards: {
    open: EpicSpecCard[]
    done: EpicSpecCard[]
  }
  done_count: number
  total: number
  progress: number
}

export interface EpicSpecsResp {
  specs: EpicSpec[]
}

// ─── Settings (card f2ba02) ───────────────────────────────────────────────────

// ─── Spec 017 Phase C: per-project sub-agent config ──────────────────────────
export interface AgentsConfig {
  executor_model?: string
  researcher_model?: string
  quick_model?: string
  conductor_prompt?: boolean
}

export interface ProjectSettings {
  git_enabled: boolean
  model: string | null
  notify_on_error: boolean
  log_cmd: string
  test_cmd: string
  agents_config: AgentsConfig
  /** spec-051: resume policy after a rate-limit. ask (default) / always / never. */
  auto_resume_mode: 'ask' | 'always' | 'never'
  /** spec-067: per-project autopilot mode. off (default) / propose / auto. */
  autopilot?: 'off' | 'propose' | 'auto'
  /** spec-075: per-project context pack override. null/undefined = inherit global. */
  context_pack_enabled?: boolean | null
  board_provider: Provider
  codex_model: string
  /** spec-095: optional so a server that predates Grok (no field echoed) still type-checks and
   *  its settings round-trip without inventing a value. */
  grok_model?: string
  /** Subscription pinned to this project. null = inherit the globally selected account. */
  account?: string | null
  /** spec-092 P3: "" = cloud subscription, "ollama" = pin every turn to the local box. */
  backend?: string | null
  /** Policy rules (docs/RULES.md): load project rule files that version control tracks.
   *  Optional so an older server (field not echoed) still type-checks. */
  rules_trust_tracked?: boolean
}

// ─── spec-067: Autopilot ──────────────────────────────────────────────────────

export interface AutopilotDecision {
  ts: number
  project: string
  // A suppressed decision (loop guard) carries no action/priority/rationale at all —
  // the shadow loop records only why it stopped. Typing these as non-null once crashed
  // the whole Settings tab (formatAction called .replace on undefined).
  action: string | null
  priority: 'P1' | 'P3' | 'P4' | 'P5' | null
  rationale: string | null
  mode: 'propose' | 'auto'
  shadow: true
  suppressed?: boolean
  loop_signal?: string
  repeat_count?: number
}

export interface AutopilotStatus {
  global_enabled: boolean
  paused: boolean
  daily_cap: number
  tokens_today: number
  active_runs: number
  max_concurrent: number
  rl_reserve: number
  per_project: Record<string, 'off' | 'propose' | 'auto'>
}

export interface GlobalSettingsEffective {
  scan_interval_sec: number
  default_model: string
  // Board reconciler settings (Task A)
  board_reconcile_enabled?: boolean
  board_reconcile_on_match?: 'done' | 'review'
  /** Card 43665f: default model for board-card agent runs. '' = use sonnet. */
  board_card_model?: string
  /** spec-075: inject project memory/board/activity at session start. Default true. */
  context_pack_enabled?: boolean
}

export interface GlobalSettings {
  stored: Record<string, unknown>
  effective: GlobalSettingsEffective
  spec: Record<string, { type: string; min: number | null; max: number | null }>
}

// ─── Timeline (Spec 008) ──────────────────────────────────────────────────────

export interface TimelineEvent {
  ts: number
  session_key: string
  kind: 'run_start' | 'tool' | 'text' | 'run_end' | string
  source?: 'card' | 'chat' | 'tg' | string
  run_id?: string
  /** run_start: prompt text */
  prompt?: string
  /** text: accumulated text */
  text?: string
  /** tool: rich tool data */
  tool?: import('./types').RichTool
  /** run_end: outcome (`requeued`: the turn could not start, its message is back in the queue) */
  outcome?: 'ok' | 'fail' | 'requeued'
  /** context_pack: number of chars injected */
  chars?: number
  /** session_rotated / auto_rotated: why the session was rotated + the context at the time */
  trigger?: 'auto' | 'manual' | string
  context_tokens?: number | null
  threshold?: number
  handoff?: boolean
  /** session_compacted: the context size before and after, and the engine (absent = Claude). */
  pre_tokens?: number | null
  post_tokens?: number | null
  provider?: string
}

// ─── Project Secrets (Spec 007) ───────────────────────────────────────────────

export interface ProjectSecrets {
  /** Names of keys stored — values are NEVER returned by the API. */
  keys: string[]
  exists: boolean
}

export interface ProjectLogs {
  lines: string[]
  configured: boolean
  cmd?: string | null
}

// ─── Project Memory (Feature B) ───────────────────────────────────────────

export interface MemoryFile {
  name: string
  content: string
}

export interface ProjectMemory {
  files: MemoryFile[]
  exists: boolean
}

// ─── Agent roles (spec-091 Phase 1): declarative sub-agent + main-agent role
// files under .claude-ops/roles/, mirrors docs/internal/specs/spec-091-agent-roles/
// IMPLEMENTATION.md §4 exactly. ────────────────────────────────────────────

export type RoleScope = 'builtin' | 'global' | 'project'

/** The `Role` dataclass (roles.py) serialized to JSON, plus the one UI-only field
 *  the HTTP layer adds: `shadowed_by`. (The `main` role concept — a separate per-project
 *  prompt appended to CLAUDE.md — was removed: CLAUDE.md is already the main agent's own
 *  instruction file, so `is_main`/`main` no longer exist on this contract.) */
export interface RoleJSON {
  name: string
  scope: RoleScope
  path: string
  description: string
  prompt: string
  enabled: boolean
  tools: string[] | null
  disallowed_tools: string[] | null
  model: string | null
  effort: string | null
  max_turns: number | null
  skills: string[] | null
  mcp_servers: string[] | null
  memory: string | null
  permission_mode: string | null
  color: string | null
  extras: Record<string, unknown>
  warnings: string[]
  /** The scope that currently overrides this same-named role, or null when this
   *  row IS the effective one for its name. */
  shadowed_by: RoleScope | null
}

export interface RoleParseError {
  name: string
  scope: RoleScope
  path: string
  error: string
}

/** GET /api/projects/{id}/roles. No `effective` key — the backend computes it for
 *  nothing (no reader); the effective set is `shadowed_by === null` on `roles`. */
export interface ProjectRoles {
  roles: RoleJSON[]
  errors: RoleParseError[]
  global_dir: string
  project_dir: string
}

/** GET /api/projects/{id}/roles/{name}?scope= — the raw file text alongside the
 *  parsed role, so the editor round-trips unknown frontmatter keys byte-for-byte.
 *  `role` is null and `error` names the parse failure when the file exists but fails
 *  to parse (webapp.py `api_project_role_get`) — the raw `content` is still returned
 *  so the UI can show it for the operator to fix. */
export interface RoleFile {
  role: RoleJSON | null
  content: string
  error: string | null
}

// ─── Policy rules (docs/RULES.md): GET /api/projects/{id}/rules ─────────────

export type PolicyRuleTier = 'project' | 'global' | 'pack'
export type PolicyRuleStatus = 'active' | 'disabled' | 'untrusted' | 'shadowed' | 'invalid'

/** One rule FILE. `action`/`event` are null when the file did not parse. */
export interface PolicyRule {
  name: string
  tier: PolicyRuleTier
  path: string
  enabled: boolean
  /** false = a project file that version control tracks while the trust opt-in is off. */
  trusted: boolean
  status: PolicyRuleStatus
  action: 'block' | 'warn' | null
  event: 'bash' | 'file' | 'mcp' | 'all' | null
  /** One-line summary of what the rule matches. */
  match: string
  message: string
  /** In-memory count since the cockpit started. */
  hits: number
  last_hit: number | null
  diagnostics: string[]
}

export interface ProjectRules {
  rules: PolicyRule[]
  /** Directory-level problems (symlinked rules dir, the VCS could not answer). */
  diagnostics: string[]
  trust_tracked: boolean
  global_dir: string
  project_dir: string | null
  limits: { max_rules: number; max_file_kb: number; max_pattern_chars: number }
}

// ─── Spec-037: Multi-chat per project ─────────────────────────────────────

/** A single named chat thread within a project. */
export interface Chat {
  id: string
  name: string
  session_id: string | null
  created_at: number
  provider: Provider
  model: string | null
  codex_thread_id: string | null
  codex_account?: string | null
  codex_thread_account?: string | null
  /** spec-095: Grok's own resume id, parallel to `codex_thread_id` (absent = never ran on Grok). */
  grok_session_id?: string | null
  /** spec-092: Claude subscription pinned to THIS chat (null = inherit the project's). */
  account?: string | null
  /** spec-092: inference backend ("" / absent = the provider's native one). */
  backend?: string | null
  /** spec-092: 'ok' | 'unavailable' | 'unknown' — whether this chat's provider can run NOW. */
  provider_status?: 'ok' | 'unavailable' | 'unknown'
  /** spec-092: compare-and-swap token; PATCHing the runtime must echo it back. */
  runtime_revision?: number
  /** spec-102: "Compact early" of this chat; absent = off (never set). */
  early_compact?: boolean | null
  /** The operator's last word on Plan mode here (lib/planToggle); null = nothing was said yet. */
  planning?: PlanWord | null
}

export interface ChatsResponse {
  active: string
  chats: Chat[]
}

// ─── C2: Session management ────────────────────────────────────────────────

export interface SessionInfo {
  session_id: string
  last_used: string   // ISO datetime string (file mtime — used as session timestamp)
  preview: string
  is_active: boolean
  label?: string | null
  /** ISO datetime of session creation — provided by backend when available (spec-042). */
  created?: string | null
  /** Total message count in the session — provided by backend when available (spec-042). */
  message_count?: number | null
  /** Context token count (input + cache) from the last assistant turn in the session. */
  context_tokens?: number | null
  /** spec-098: engine of the row; absent = claude (only Codex/Grok rows carry it). */
  provider?: string
}

// ─── C1: Chat SSE events ───────────────────────────────────────────────────

export interface ChatEventText {
  type: 'text'
  text: string
  /** A progress note: the model's own commentary between tool calls, not part of the answer. */
  note?: boolean
  /** Mirrors the twin bus event's seq — lets the direct-stream dead-bus fallback dedup
   *  against the bus once it recovers and replays the same event. */
  seq?: number
}

// Spec-029 §1: incremental text delta for live streaming preview.
// Deltas arrive before the finalised {type:"text"} block and are used to
// update the in-progress assistant bubble in real time. The finalised text
// block remains the source of truth; the UI reconciles on receipt.
export interface ChatEventTextDelta {
  type: 'text_delta'
  text: string
  /** Mirrors the twin bus event's seq — see ChatEventText. */
  seq?: number
}

// Rich tool call — kind discriminates rendering
export interface RichToolBash   { name: string; kind: 'bash';   cmd: string; desc?: string }
export interface RichToolEdit   { name: string; kind: 'edit';   file: string; old?: string; new?: string; count?: number; cell_type?: string }
export interface RichToolWrite  { name: string; kind: 'write';  file: string; preview: string }
export interface RichToolRead   { name: string; kind: 'read';   file: string }
export interface RichToolSearch { name: string; kind: 'search'; pattern: string; path?: string }
export interface RichToolOther  { name: string; kind: 'other';  summary: string }
export type RichTool = RichToolBash | RichToolEdit | RichToolWrite | RichToolRead | RichToolSearch | RichToolOther

export type ChatEventTool = RichTool & { type: 'tool'; seq?: number }

// spec-102: the context reading and the compaction events are defined by the modules that read them.
export type { ContextReading, CompactionInfo, CompactStartEvent, CompactEvent, CompactFailedEvent }

export interface ChatEventResult extends ContextReading {
  type: 'result'
  /** The engine that ran the turn, and ITS resume id (the other two are null for it). */
  provider?: Provider
  session_id?: string | null
  codex_thread_id?: string | null
  grok_session_id?: string | null
  cache_read_tokens?: number | null
  fresh_tokens?: number | null
  prompt_tokens?: number | null
  cache_hit_pct?: number | null
  duration_ms?: number | null
  utilization?: number | null
  /** Prompt-cache TTL of this turn's last request, seconds; null = keep the last known. */
  cache_ttl_sec?: number | null
}

export interface ChatEventError {
  type: 'error'
  error: string
  /** The CLI's own verdict when the turn died on a result frame ("max_turns", "api_error", ...). */
  terminal_reason?: string | null
  /** The result frame's subtype ("error_max_turns", "error_during_execution", ...). */
  subtype?: string | null
}

export interface ChatEventDone {
  type: 'done'
}

export interface ChatEventRateLimit {
  type: 'rate_limit'
  status: string
}

/** Spec-041 A3: backend was busy and enqueued the prompt instead of starting a turn. */
export interface ChatEventQueued {
  type: 'queued'
  /** Absent when the server DROPPED the text as a duplicate — there is no queue item then,
   *  which is why the client must not treat this ack as "safely parked somewhere". */
  item?: { id: string; text: string; created_at: number }
  /** true = identical text is already running or queued, so this send was discarded. */
  duplicate?: boolean
}

/** spec-086: backend was busy and INJECTED the prompt into the running turn (CLI steering).
 *  The user bubble renders from THIS ack locally (not from the activity-bus 'steer' event,
 *  which may be delayed or dropped by a dead bus connection) — the bus event is now only a
 *  dedup-checked mirror for other tabs/sessions watching the same turn. */
export interface ChatEventSteered {
  type: 'steered'
}

/** Emitted when the served model family mismatches the requested alias (e.g. fable→opus degrade). */
export interface ChatEventModelInfo {
  type: 'model_info'
  requested: string
  served: string
  fallback?: boolean
  /** true = the family matched but the GENERATION is stale (a stale CLI bundle). */
  generation?: boolean
  /** Newest id of the requested family, per the live /v1/models listing. */
  expected?: string | null
  /** Why the CLI switched models mid-session ("overloaded", "refusal: bio", …), when it said. */
  reason?: string | null
}

export type ChatSSEEvent =
  | (ContextReading & { type: 'context'; seq?: number })
  | CompactStartEvent
  | CompactEvent
  | CompactFailedEvent
  | ChatEventText
  | ChatEventTextDelta
  | ChatEventTool
  | ChatEventResult
  | ChatEventError
  | ChatEventDone
  | ChatEventRateLimit
  | ChatEventQueued
  | ChatEventSteered
  | ChatEventModelInfo

// ─── Chat message (UI state) ───────────────────────────────────────────────

export type ChatToolCall = RichTool

export interface HistoryMessage {
  /** 'compact' = a native compaction's summary (CLI auto-compact or /compact) — same session. */
  role: 'user' | 'assistant' | 'compact'
  text: string
  tools: RichTool[]
  /** spec-073: transcript uuid of a user message — the file-checkpoint anchor for rewind. */
  uuid?: string | null
  /** epoch ms from the transcript line's ISO timestamp — rendered next to the copy/save actions. */
  ts?: number | null
  /** Position in this session's feed, used as the paging cursor. */
  idx?: number
  /** The row holds nothing but progress notes (commentary between tool calls). */
  note?: boolean
  /** Extra user input within an existing turn. */
  steered?: boolean
  /** `compact` rows (spec-102 §4.5); a value that is not known is null. */
  trigger?: string | null
  pre_tokens?: number | null
  post_tokens?: number | null
  post_approx?: boolean | null
  duration_ms?: number | null
}

/** Response shape for GET /api/projects/{id}/session-history */
export interface SessionHistoryResponse extends ContextReading {
  messages: HistoryMessage[]
  session_id: string | null
  provider?: Provider
  codex_thread_id?: string | null
  grok_session_id?: string | null
  /** Unix milliseconds of the last assistant turn (from transcript timestamp or file mtime). null if no assistant turn. */
  last_turn_at?: number | null
  /** Prompt-cache TTL of the last request, seconds (Claude only). */
  last_cache_ttl_sec?: number | null
  /** Names the source the server read the feed from; opaque. */
  feed_id?: string | null
  /** The session this one continued from after a context reset. Sent only when the page holds
   *  the session's first message (or the chat has no session yet); null = nothing above it. */
  prev_session?: PrevSession | null
  /** spec-098 P4: earliest turn-mark start of the session, epoch ms; null = no marks (nothing can be forgotten from here). */
  forget_from_ms?: number | null
}

/** A chat session's predecessor across a context reset (GET session-history `prev_session`). */
export interface PrevSession {
  session_id: string
  /** Absent on legacy Claude-to-Claude links. */
  provider?: Provider
  next_provider?: Provider
  /** What reset the context: auto-rotation, ↺ by hand, "New session"; null when recognised from
   *  an older session's handoff rather than recorded at the reset. */
  trigger: 'auto' | 'manual' | 'new' | 'switch' | 'subscription' | null
  /** Unix seconds of the reset, when recorded. */
  at: number | null
  /** Context size that triggered an auto-rotation. */
  context_tokens: number | null
  /** Whether the new session started from a handoff summary. */
  carried: boolean
  /** That summary, as the new session received it. */
  handoff: string | null
  /** The previous session's title, if it has one. */
  label: string | null
  /** False once the previous transcript is gone from disk (CLI retention). */
  available: boolean
}

/** Per-turn cost metrics stamped onto assistant messages when result event arrives. */
export interface TurnMetrics {
  cache_hit_pct: number
  prompt_tokens: number
  cache_read_tokens: number
  fresh_tokens: number
  duration_ms: number | null
  /** Subscription utilization % (0-100), null when not reported by this turn. */
  utilization?: number | null
}

export interface ChatMessage {
  id: string
  role: 'user' | 'assistant' | 'board' | 'model_fallback' | 'runtime' | 'session_break' | 'compact'
  /** Accumulated text content */
  text: string
  /** Tool calls that happened during this turn */
  tools: ChatToolCall[]
  /** True while the SSE stream is still active for this message */
  streaming: boolean
  /** spec-063: message produced by an autonomous background run (drain-surfaced CLI turn). */
  bgRun?: boolean
  /** A progress note (commentary between tool calls): a sealed fragment, rendered muted. */
  note?: boolean
  /** spec-073: transcript uuid (user messages from history) — enables the file-rewind action. */
  uuid?: string
  /** spec-098 P4: the run a LIVE-rendered row belongs to (its run_start's run_id). A live row has no
   *  transcript uuid until the next history read; "Forget from here" anchors by this instead. */
  runId?: string
  /** The id this tab gave the send (`msg_id`): a queued message is found by it when it runs. */
  msgId?: string
  /** History messages only: position in the whole feed (HistoryMessage.idx). */
  idx?: number
  /** Scroll-back rows only: the session the row was read from. */
  sid?: string
  sessionProvider?: Provider
  /** role === 'session_break': the reset between `prev` and the session after it (`next`,
   *  null while that session has no id yet). */
  sessionBreak?: { prev: PrevSession; next: string | null }
  /** Error message if the turn ended with an error */
  error?: string
  /** role === 'compact': what is known about that compaction; `text` is the summary. */
  compaction?: CompactionInfo | null
  /** Output of a `/compact` turn: no user row, no metrics, not an anchor for "Forget from here". */
  compactTurn?: boolean
  /** The turn was refused because this Claude account is signed out — render "Log in". */
  loginAccount?: string
  /** Unix timestamp (ms) when the message was created / result arrived */
  ts?: number
  /** Cost visibility metrics — stamped when result event arrives (assistant only) */
  metrics?: TurnMetrics
  /** Spec-052: board event payload — present only when role === 'board' */
  board?: ActivityEventBoard
  /** True while this user message is sitting in the server-side send queue, not yet run. */
  queued?: boolean
  /** Model fallback payload — present only when role === 'model_fallback' */
  modelFallback?: { requested: string; served: string; expected?: string | null; generation?: boolean; reason?: string | null }
  /** spec-092: runtime-switch marker — present only when role === 'runtime'.
   *  A provider crossing starts a NEW conversation thread on the other engine: the handoff
   *  summary (spec-092 P2) does not exist yet, so the strip must say out loud that the
   *  history is not carried. Silent amnesia reads as a healthy continuation, which is worse
   *  than an obvious reset. */
  runtime?: { from: string; to: string; crossed: boolean; carried: boolean; unreplayed: number }
}

// ─── Prompt templates ─────────────────────────────────────────────────────

export interface Prompt {
  id: string
  title: string
  text: string
  category?: string
}

// ─── Activity bus events (server → client via /activity-stream) ────────────

export interface ActivityEventRunStart {
  kind: 'run_start'
  source: 'card' | string
  prompt: string
  run_id: string
  chat_id?: string
  /** The sender's own id of this message (a chat send or a queued one). */
  msg_id?: string
  /** Seq-tagged since spec (bus reconnect replay) — absent on older server builds. */
  seq?: number
  /** The server already stripped SDK service blocks (_strip_service_blocks) from `prompt` at
   *  the _bus_publish boundary. True means the ENTIRE original prompt was service-block noise
   *  (e.g. a background <task-notification> wake-up) — `prompt` is now empty and this turn
   *  should render like a 'bg' source turn (no user bubble), not an empty one. */
  prompt_service_only?: boolean
}

export interface ActivityEventText {
  kind: 'text'
  text: string
  run_id: string
}

export interface ActivityEventTool {
  kind: 'tool'
  run_id: string
  tool: RichTool
}

export interface ActivityEventRunEnd {
  kind: 'run_end'
  outcome: 'ok' | 'fail' | 'requeued'
  run_id: string
  chat_id?: string
  /** Seq-tagged since spec (bus reconnect replay) — absent on older server builds. */
  seq?: number
}

// ─── Spec-035 L4: sub-agent bus event ────────────────────────────────────────
// Arrives via /activity-stream from either:
//   - TG consumer (bot.py:1727): {kind:"subagent", run_id:null, type:"subagent", ...}
//   - Chat path (webapp.py L1 publish): {seq:N, type:"subagent", ...} (no kind field)
// We treat both: check kind==="subagent" OR type==="subagent".
/** A delivery from ANOTHER Claude Code session (peer/channel/coordinator/observer).
 *  The CLI classifies it via message `origin`; the engine surfaces it live instead of
 *  leaving it to be discovered in the history feed after a reload. */
export interface ChatEventPeerMessage {
  type: 'peer_message'
  /** origin kind: 'peer' | 'channel' | 'coordinator' | 'observer' | a newer CLI's own value. */
  kind: string | null
  /** Sender-asserted display name — for display and reply routing, never identity proof. */
  sender: string | null
  from_session?: string | null
  text: string
  seq?: number
}

export interface ActivityEventSubagent {
  kind: 'subagent'
  run_id: string | null
  // engine fields
  type?: string
  subtype: 'started' | 'progress' | 'notification' | 'text'
  task_id: string
  description: string | null
  status: string | null
  summary: string | null
  last_tool_name: string | null
  /** Task kind from the CLI ("local_agent" / "local_workflow" / …). The CLI reports a
   *  sub-agent's own tool executions as tasks too, so the lane needs this to tell them apart. */
  task_type?: string | null
  /** spec-102 §5.4: size and window of the sub-agent's own context (subtype "progress"). */
  context_tokens?: number | null
  context_window?: number | null
  /** spec-085 Phase 3: subtype "text" — a forwarded sub-agent text block (capped server-side). */
  text?: string
  // seq from live turn buffer (optional — may be absent on older TG-sourced events)
  seq?: number
}

/** Spec-035 L3: response from GET /api/projects/{id}/live */
export interface LiveTurnSnapshot {
  running: boolean
  turn_id: string | null
  /** Server wall-clock epoch (seconds, float) — the one timer source of truth. */
  started_at: number | null
  model: string | null
  cost_usd: number | null
  /** The user prompt that started this turn — used to reconstruct the user bubble on
   *  hydration when the run_start was missed (queued / card / deferred runs). */
  prompt?: string
  /** Latest seq in the buffer — subscribe activity-stream from here to avoid duplicates. */
  cursor: number
  /** Buffered events in chronological order (oldest to newest). */
  events: Array<Record<string, unknown>>
  /** spec-052 Phase 7: recent actionable board strips, re-injected into the chat feed
   *  on hydration so they survive reload / inactive tab / mid-stream. */
  board_events?: ActivityEventBoard[]
  /** Pending handoff summary from the previous session (if any). */
  pending_handoff?: string | null
  /** The chat that summary was made for; null when nobody recorded it. */
  pending_handoff_chat_id?: string | null
  /** The chat_id this live turn belongs to — consumers should compare with their
   *  own effectiveChatId to avoid adopting a foreign chat's in-flight turn. */
  chat_id?: string | null
}

/** A peer delivery that landed while NO turn was running, so it arrives on the bus rather
 *  than on a turn's SSE stream (the mid-turn twin is ChatEventPeerMessage). */
export interface ActivityEventPeerMessage {
  kind: 'peer_message'
  /** The origin's own kind ('peer-message' | 'channel' | ...), kept out of `kind` so the
   *  bus routing key stays stable. */
  peer_kind?: string | null
  sender?: string | null
  from_session?: string | null
  text: string
}

// ─── Background-task monitors (card b6f5cc) ────────────────────────────────────
// Long-running shells / Monitor / Workflow tasks the agent started. Live updates arrive
// as {kind:"monitor", monitor: Monitor}; snapshot via GET /api/projects/{id}/monitors.
export interface Monitor {
  id: string
  kind: 'bash' | 'monitor' | 'workflow' | 'task' | string
  label: string
  status: 'running' | 'stopping' | 'stopped' | 'done' | 'failed' | string
  started: number
  ts: number
  tail?: string
  agent?: string | null
  /** spec-091 G7: the agent role's model, when the roles registry knows the role name.
   *  Absent for rows the registry can't identify (e.g. no role files at all yet). */
  model?: string | null
  persistent?: boolean
  /** spec-089 §2: the SDK's own result pointers, carried through from the terminal
   *  TaskNotification/TaskUpdated so the completion-wake prompt can cite them directly. */
  output_file?: string
  summary?: string
  /** Set on a bus event when the monitor was dismissed/cleared — drop it from the list. */
  removed?: boolean
}

export interface ActivityEventMonitor {
  kind: 'monitor'
  monitor: Monitor
}

// Emitted by _rotate_session_core after the session is reset. The chat uses it to recover the
// fresh-session view when the in-component reset continuation was lost (remount/refresh during
// the haiku handoff).
export interface ActivityEventSessionRotated {
  kind: 'session_rotated'
  source: string
  trigger: string
  /** null/absent for a manual reset; the context size + cap for an auto-rotate. */
  context_tokens?: number
  threshold?: number
  handoff: boolean
}

// spec-051: rate-limit hit mid-run; project policy is "ask" → prompt operator
// to auto-resume when the window resets. Resolved via api.deferredConfirm.
export interface ActivityEventRateLimitPrompt {
  kind: 'rate_limit_prompt'
  deferred_id: string
  /** The chat that was cut off; absent for a card's run. */
  chat_id?: string
  resets_at_display?: string
}

/** The question above is off: answered in some window, or the chat has gone on without it. */
export interface ActivityEventRateLimitAnswered {
  kind: 'rate_limit_answered'
  deferred_id: string
  chat_id?: string
}

// ─── Spec-052: board event surfaced in chat stream ────────────────────────────
// Emitted by the backend into each project's activity stream when a card changes
// state, an incident fires, a kanban run starts/ends, or a reconcile occurs.
export interface ActivityEventBoard {
  kind: 'board_event'
  event: 'incident' | 'moved' | 'run_start' | 'run_end' | 'reconcile'
  card_id: string
  title: string
  column_from: string | null
  column_to: string | null
  severity: 'info' | 'success' | 'error'
  summary: string
  ts: number
}

// spec-080: plan-mode approval gate — a plan awaits an operator decision / a decision landed.
export interface ActivityEventPlanReady {
  kind: 'plan_ready'
  plan_id: string
  chat_id?: string | null
  plan_text_preview?: string
}

/** The operator's last word on Plan mode in this chat (lib/planToggle `PlanWord`). */
export interface ActivityEventPlanning {
  kind: 'planning'
  chat_id?: string | null
  open: boolean
  n: number
  said: string[]
}

export interface ActivityEventPlanDecided {
  kind: 'plan_decided'
  plan_id: string
  chat_id?: string | null
  approved?: boolean
  status?: string
}

// spec-082 A: ask mode — one tool call awaits an operator decision / a decision landed.
export interface ActivityEventToolReady {
  kind: 'tool_ready'
  decision_id: string
  chat_id?: string | null
  tool_name: string
  tool_preview?: string
}

export interface ActivityEventToolDecided {
  kind: 'tool_decided'
  decision_id: string
  chat_id?: string | null
  tool_name?: string
  allowed?: boolean
  status?: string
}

/** spec-086: an operator message injected into the RUNNING turn (CLI steering). */
export interface ActivityEventSteer {
  kind: 'steer'
  text: string
  msg_id?: string
  chat_id?: string
  seq?: number
}

export type ActivityEvent =
  | ActivityEventRunStart
  | ActivityEventSteer
  | ActivityEventText
  | ActivityEventTool
  | ActivityEventRunEnd
  | ActivityEventSubagent
  | ActivityEventPeerMessage
  | ActivityEventMonitor
  | ActivityEventRateLimitPrompt
  | ActivityEventRateLimitAnswered
  | ActivityEventBoard
  | ActivityEventSessionRotated
  | ActivityEventSessionDeleted
  | ActivityEventForgetResidue
  | ActivityEventChatForgotten
  | ActivityEventPlanReady
  | ActivityEventPlanning
  | ActivityEventPlanDecided
  | ActivityEventToolReady
  | ActivityEventToolDecided

// spec-098: a whole session was deleted (every window refetches its list; the chat clears if it was
// the chat's own session). Emitted with persist=false.
export interface ActivityEventSessionDeleted {
  kind: 'session_deleted'
  provider: string
  session_id: string
  project_id: string
  chat_ids: string[]
}

// spec-098 P4: a chat's turns were cut from its session ("Forget from here"); every window
// showing that chat refetches its history. persist=false.
export interface ActivityEventChatForgotten {
  kind: 'chat_forgotten'
  provider: string
  session_id: string
  project_id: string
  chat_id: string
  cut_ts: number
}

// spec-098: result of the post-delete residue scan (paths only, never text).
export interface ActivityEventForgetResidue {
  kind: 'forget_residue'
  provider: string
  session_id: string
  clean: boolean
  hits: { path: string; store?: string }[]
  truncated?: boolean
}

export interface VersionInfo {
  current: string
  latest: string | null
  behind: number
  update_available: boolean
  channel: string
  can_self_update: boolean
  reason: string | null
  update_status: { state: string; detail: string; ts: number } | null
  /** Newest claude-agent-sdk on PyPI vs the one this venv runs. Optional: the
   *  server always sends it, but `latest` stays null until the first check lands. */
  sdk?: SdkVersionInfo
}

export interface SdkVersionInfo {
  name: string
  installed: string | null
  latest: string | null
  update_available: boolean
  checked_at: number | null
}

// ─── Spec-065: module/extension registry ──────────────────────────────────────
export interface Module {
  id: string
  name: string
  description: string
  version: string
  provides: string[]
  enabled: boolean
  // spec-066: per-module config (the browser module carries the backend selection).
  config?: Record<string, unknown>
}

// ─── spec-067: Director ───────────────────────────────────────────────────────
export interface DirectorResult {
  ok: boolean
  reason?: string
  assessment: string
  priority: 'P1' | 'P3' | 'P4' | 'P5'
  focus: string
  proposed_cards: { title: string; why: string }[]
  question_for_operator: string | null
  cards_created: number
  notebook_note: string
}

// ─── Spec-066: pluggable browser backends ─────────────────────────────────────
export interface BrowserConfig {
  backend: 'builtin' | 'cloakbrowser' | 'external-cdp'
  cdp_url: string
  manager_url: string
  default_profile: string
  per_project_profile: Record<string, string>
  agent_actions: 'read' | 'full'
  proxy?: string
  geoip?: boolean
  humanize?: boolean
  timezone?: string
  locale?: string
}

export interface CloakProfile {
  id: string
  name: string
  status: string
}

// GET /api/browser/backends response.
export interface BrowserBackends {
  current?: { backend: string; agent_actions: string }
  tiers: {
    builtin: { available: boolean }
    cloakbrowser: { installed: boolean; binary_ready: boolean; version: string | null }
    'external-cdp': { available: boolean }
  }
  manager: { configured: boolean; url: string | null; token_set: boolean }
  config: {
    backend: string
    cdp_url: string
    manager_url: string
    default_profile: string
    agent_actions: string
  }
  install_log?: string
  error?: string
}

// ─── Spec-074: global search (Cmd/Ctrl+K) ─────────────────────────────────────
export interface SearchHit {
  project_id: string
  project_name: string
  source: 'chat' | 'timeline' | 'board' | 'file'
  /** Epoch seconds */
  ts: number
  /** FTS5 snippet — matched terms wrapped in private-use control-char delimiters
   *  (backend search.py: SNIPPET_OPEN/SNIPPET_CLOSE = \x01/\x02), NOT literal HTML.
   *  Render via a splitter that emits a real <mark>, never dangerouslySetInnerHTML. */
  snippet: string
  /** spec-079: deep-link anchors, interpreted per source. chat → session_id (+ uuid of the
   *  matched message, present for user messages); board → card_id. Timeline has none. */
  ref: {
    session_id?: string; uuid?: string
    card_id?: string
    /** file hits: repo-relative path + 1-based line of the matched chunk. */
    path?: string; line?: number; tier?: 'doc' | 'code'
    codex_thread_id?: string; grok_session_id?: string; provider?: Provider
  }
  provider?: Provider
}

/** spec-079: a search hit resolved into "open this inside the project view".
 *  Consumed by ProjectView via a nonce-keyed effect, mirroring `settingsRequest`. */
export interface SearchNavTarget {
  id: string
  tab: TabId
  cardId?: string
  filePath?: string
  nonce: number
}

/** spec-079: a chat hit opens a read-only transcript peek instead of rebinding the live
 *  chat — switching the active session is destructive (and 409s mid-run), and reading is
 *  what the operator actually wants from a search result. */
export interface SessionPeekTarget {
  projectId: string
  projectName: string
  sessionId: string
  /** The hit's resume id for a non-default provider (Codex thread, Grok session). Unset for
   *  Claude, whose id is `sessionId`. */
  continuityId?: string
  provider?: Provider
  uuid?: string
  /** epoch seconds (search index unit) — converted to ms before hitting the API. */
  ts?: number
}

export interface SearchResponse {
  hits: SearchHit[]
  error?: string
}
