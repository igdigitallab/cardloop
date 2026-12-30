import { continuityQuery } from './lib/providers'

const OPTS: RequestInit = { credentials: 'include' }

// Usage analytics payload (GET /api/usage/dashboard) — full historical cost/usage
// indexed from ALL ~/.claude transcripts by usage_scanner.py.
export interface UsageModelRow {
  model: string; input: number; output: number
  cache_read: number; cache_creation: number; turns: number; cost: number
}
// Token/cost bucket for a delegation role (main orchestrator or sub-agent worker).
export interface DelegationRoleBucket {
  turns: number; input: number; output: number
  cache_read: number; cache_creation: number; cost: number
}

export interface UsageDashboard {
  ready: boolean
  error?: string
  scanning?: boolean
  days: number | null
  overview: {
    input: number; output: number; cache_read: number; cache_creation: number
    turns: number; cost: number; sessions: number; subagent_turns: number; subagent_cost: number
  }
  by_day: { day: string; input: number; output: number; cache_read: number; cache_creation: number; turns: number; cost: number }[]
  by_model: UsageModelRow[]
  by_project: { project: string; sessions: number; turns: number; input: number; output: number; cost: number }[]
  by_project_branch?: { project: string; branch: string; sessions: number; turns: number; input: number; output: number; cost: number }[]
  by_hour?: { hour: number; turns: number; cost: number; input: number; output: number }[]
  subagents: { agent_type: string; input: number; output: number; cache_read: number; cache_creation: number; dispatches: number; turns: number; cost: number }[]
  recent_sessions: { session_id: string; project: string; branch: string; last: string; duration_min: number; model: string; turns: number; input: number; output: number; cost: number }[]
  all_models: string[]
  pricing_as_of: string
  generated_at: string
  // spec-delegation-metrics additions
  delegation?: {
    main: DelegationRoleBucket
    sub: DelegationRoleBucket
    by_role_model: { role: 'main' | 'sub'; model: string; turns: number; input: number; output: number; cost: number }[]
    ratio_cost: number   // 0..1 fraction of total cost that went to sub-agents
    ratio_turns: number  // 0..1 fraction of total turns that ran in sub-agents
  }
  delegation_by_day?: { day: string; main_cost: number; sub_cost: number; main_turns: number; sub_turns: number }[]
  subagent_health?: {
    dispatches: number; completed: number; other: number
    failure_rate_pct: number; avg_tool_uses: number; avg_duration_ms: number
    by_status: { status: string; count: number }[]
  }
  top_tools?: { tool: string; turns: number }[]
  providers?: {
    claude: { turns: number; cost: number; subscription_cost_available: true }
    codex: {
      turns: number; input: number; output: number; cached_input: number
      reasoning_output: number; cost: null; subscription_cost_available: false
      by_model: { model: string; turns: number; input: number; output: number; cached_input: number; reasoning_output: number }[]
    }
    /** spec-095: Grok subscription turns. A DIFFERENT shape from Codex on purpose (the server
     *  names the fields `cached`/`reasoning` and keys `by_model` by model id) — read it through
     *  `normalizeProviderUsage`, never field-by-field. `notional_usd` is an API-price
     *  equivalent, not spend (SuperGrok is a flat subscription); `limits` is always null —
     *  xAI reports no subscription windows. Absent when Grok is switched off. */
    grok?: {
      turns: number; input: number; output: number; cached: number; reasoning: number
      by_model: Record<string, { turns: number; input: number; output: number }>
      notional_usd?: number | null
      limits: null
    }
  }
}

export interface UsageLimitRow {
  status: string; resets_at: number | null; utilization: number | null; ts: number; label?: string
  /** What the window gates: `plan` = every turn (5-hour, weekly, any new kind), `model` = one
   *  model's bucket (Opus, Fable), `credits` = the pay-as-you-go wallet. Absent on old payloads
   *  and the passive snapshot — then inferred from the key (`windowScope`). */
  scope?: 'plan' | 'model' | 'credits'
  /** Window length in seconds when known; picks the SHORTEST window a plan has. */
  period?: number | null
}
// The server asks Codex every few minutes while the cockpit is open and after each Codex turn;
// `ts` is when the numbers were read — the badge dims an old reading rather than passing it off as live.
export interface CodexLimits {
  ts: number | null
  plan_type: string | null
  limit_name: string | null
  limits: Record<string, UsageLimitRow>
}
export interface UsageLimits {
  limits: Record<string, UsageLimitRow>
  codex?: CodexLimits | null
  codex_account?: string
  /** Per-login readings when there are signed-in subscriptions beyond the default. */
  codex_accounts?: {
    id: string; label: string; active: boolean; plan_type?: string | null
    limits: Record<string, UsageLimitRow> | null; ts: number | null
  }[]
  now: number
  /** id of the subscription every new run uses. */
  account?: string
  /** Present only once a second subscription is registered — otherwise null. */
  accounts?: AccountRow[] | null
  /** How Claude turns are paid: only `subscription` has plan windows; `api_key`, `bedrock`
   *  and `vertex` bill per token. Absent on an older server = subscription. */
  billing?: 'subscription' | 'api_key' | 'bedrock' | 'vertex'
}

/** One selectable Claude subscription. `limits` may be null for an inactive account whose
 *  access token went stale — only a running CLI refreshes it. */
export interface AccountRow {
  id: string
  label: string
  is_main: boolean
  active: boolean
  ok: boolean
  reason: string
  email: string
  plan: string
  shared_ok: boolean
  shared_broken: string[]
  limits: Record<string, UsageLimitRow> | null
  limits_ts: number | null
  /** Id of an earlier slot signed in to the SAME subscription ("" = this slot has its own): its
   *  numbers are that slot's numbers, not a second plan's. */
  same_login_as?: string
  /** The CLI says this account is signed out (or its credentials are gone) — offer "Log in". */
  login_required?: boolean
  /** ISO time the CLI reports the login lapses, when it knows. */
  login_expires_at?: string | null
  /** The login ended or ends within days (the server owns the threshold). */
  login_ends_soon?: boolean
}

/** One login of one provider, in the subscriptions window. */
export interface Subscription {
  id: string
  label: string
  /** The server's own login (~/.claude, ~/.codex): other programs there may use it too. */
  is_main: boolean
  default: boolean
  /** Claude: turned off — in no menu, never a fallback, its pins ignored. */
  off: boolean
  signed_in: boolean
  email: string
  plan: string
  /** ISO time the login ends, when the CLI writes one (Claude). */
  login_ends: string | null
  login_ends_soon: boolean
  problem: string
  /** Id of an earlier login of the SAME subscription, "" = its own. */
  twin: string
  /** Claude, on the default: who runs its chats while it is signed out ("" = nobody, they are refused). */
  stand_in: string
  /** Claude `main`: it runs the default's chats right now. */
  standing_in: boolean
  /** Claude: explicit picks; those of an off one count too — turning it on restores them. */
  pins: { chats: number; projects: number } | null
  limits: Record<string, UsageLimitRow> | null
}

export interface SubscriptionProvider {
  id: 'claude' | 'codex' | 'grok'
  enabled: boolean
  reason: string
  can_add: boolean
  rows: Subscription[]
}

/** A sign-in where the code goes from this screen to the provider's page (Codex, Grok). */
export interface DeviceLogin {
  login_id: string
  mode: 'code' | 'link'
  url: string
  user_code: string
  state: 'waiting' | 'done' | 'failed' | 'cancelled'
  error: string
  email: string
}

type SubscriptionsAnswer = { providers: SubscriptionProvider[]; added?: string }

/** One cockpit sign-in (`claude auth login` running on the server, waiting for the code). */
export interface AccountLoginSession {
  ok: boolean
  login_id: string
  account: string
  state: 'starting' | 'waiting_code' | 'exchanging' | 'done' | 'failed' | 'cancelled'
  /** The sign-in page to open in the browser; empty once the code was submitted. */
  url: string
  error: string
  email: string
  expires_in: number
  /** After a sign-in: label of another slot already on this subscription ("" = none). */
  shares_login_with?: string
}

export interface AccountsPayload {
  active: string
  accounts: AccountRow[]
  login_hint: string
  accounts_root: string
}

export interface UsageLedgerEntry {
  turns: number; fresh_tokens: number; cache_read_tokens: number; cost_usd: number
}
// Ledger ultracode bucket with avg cost per orchestrator turn.
export interface UltracodeDetailBucket extends UsageLedgerEntry {
  avg_cost_per_turn: number
}
export interface UsageLedger {
  days: number; now: number
  total: UsageLedgerEntry
  by_entrypoint: Record<string, UsageLedgerEntry>
  by_day: Record<string, UsageLedgerEntry>
  ultracode: UsageLedgerEntry
  top_sessions: Array<{ session_key: string; turns: number; fresh_tokens: number; cache_read_tokens: number; cost_usd: number; max_context_tokens: number; project: string | null; entrypoint: string }>
  // spec-delegation-metrics additions (source: Cardloop-initiated main turns · not retroactive)
  ultracode_detail?: {
    on: UltracodeDetailBucket   // ultracode=true runs
    off: UltracodeDetailBucket  // ultracode=false runs
    by_model: { model: string; turns: number; cost_usd: number }[]  // WHERE ultracode=true, by model
  }
  by_effort?: { effort: string; turns: number; fresh_tokens: number; cost_usd: number }[]
}

/** spec-094: GET /api/system-load — how loaded this host is, judged against its own limits. */
export type LoadSignal = {
  id: string
  level: 'ok' | 'warn' | 'crit'
  /** 0..1 bar fill: 0.5 at the warn line, 1.0 at the crit line. */
  pressure: number
  value: string
  text: string
  hint: string
}
export type SystemLoad = {
  level: 'ok' | 'warn' | 'crit' | 'unknown'
  /** 0..100: the worst signal's pressure. */
  score: number
  at: number | null
  /** Seconds since the sampler last ran, on the SERVER clock. */
  age_s: number | null
  chats: { live: number; max: number }
  signals: LoadSignal[]
  top: { kind: string; project: string; rss_mb: number }[]
  host: { os?: string; cpus?: number; mem_gb?: number | null }
  warming_up?: boolean
  /** Set when the server's sampler is failing (the numbers cannot be trusted). */
  error?: string
}

/** The endpoints that delete logins take nothing else (a plain cross-site form cannot send it). */
const POST_JSON: RequestInit = { method: 'POST', headers: { 'Content-Type': 'application/json' } }

async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, { ...OPTS, ...init })
  if (!res.ok) {
    const text = await res.text().catch(() => res.statusText)
    // Attach parsed JSON body (if any) so callers can inspect error codes
    let body: Record<string, unknown> | null = null
    try { body = JSON.parse(text) } catch { /* ignore */ }
    throw Object.assign(new Error(text), { status: res.status, body })
  }
  return res.json() as Promise<T>
}

/** Human message from an apiFetch failure: the server's {error} when there is one. */
export function apiErrorMessage(e: unknown): string {
  const body = (e as { body?: { error?: unknown } } | null)?.body
  if (body && typeof body.error === 'string') return body.error
  return e instanceof Error ? e.message : String(e)
}

const fsQuery = (path: string, project?: string) =>
  `path=${encodeURIComponent(path)}${project ? `&project=${encodeURIComponent(project)}` : ''}`

/** URL of a file's bytes (previews, downloads). A plain GET, so <img>/<video>/<iframe>/<a> can use it. */
export function fsRawUrl(path: string, project?: string, opts?: { rev?: string; download?: boolean }): string {
  let q = fsQuery(path, project)
  if (opts?.download) q += '&download=1'
  if (opts?.rev) q += `&rev=${encodeURIComponent(opts.rev)}`  // cache-buster: the agent rewrites images in place
  return `/api/fs/raw?${q}`
}

export const api = {
  health: () => apiFetch<{ ok: boolean }>('/api/health'),

  me: () => apiFetch<{ authed: boolean }>('/api/me'),

  // Live model registry — display labels resolved from /v1/models (subscription),
  // falling back to bundled static labels (web/src/lib/models.ts) when unavailable.
  models: () =>
    apiFetch<{ source: 'live' | 'static'; models: { value: string; label: string }[] }>('/api/models'),

  agentProviders: () =>
    apiFetch<{ default: import('./types').Provider; providers: import('./types').AgentProviderInfo[] }>(
      '/api/agent-providers'
    ),

  login: (password: string, totp?: string) =>
    apiFetch<{ ok: boolean }>('/api/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(totp ? { password, totp } : { password }),
    }),

  logout: () =>
    apiFetch<{ ok: boolean }>('/api/logout', { method: 'POST' }),

  version: (check?: boolean) =>
    apiFetch<import('./types').VersionInfo>(`/api/version${check ? '?check=1' : ''}`),

  update: () =>
    apiFetch<{ status: string; error?: string }>('/api/update', { method: 'POST' }),

  projects: () =>
    apiFetch<{ projects: import('./types').Project[] }>('/api/projects'),

  newProject: (intent?: string, type?: string) =>
    apiFetch<{ id: string; name: string; session_key: string; cwd: string; started: boolean }>(
      '/api/projects/new',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ intent: intent || '', type: type || '' }),
      }
    ),

  /** Open the project bound to an external key, creating it on first use (lib/extOpen.ts). */
  openProject: (body: Record<string, string>) =>
    apiFetch<{ id: string; cwd: string; name: string; session_key: string; created: boolean; group?: string | null }>(
      '/api/projects/open',
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) },
    ),

  claudeMd: (id: string) =>
    apiFetch<import('./types').ClaudeMd>(`/api/projects/${id}/claude-md`),

  saveClaudeMd: (id: string, content: string) =>
    apiFetch<import('./types').ClaudeMd>(`/api/projects/${id}/claude-md`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content }),
    }),

  // Card 931573: global (home) agent-rules CLAUDE.md — view + edit. The id arg is ignored
  // (kept so the EditableMarkdown load/save signatures are satisfied unchanged).
  globalClaudeMd: (_id: string) =>
    apiFetch<import('./types').ClaudeMd>(`/api/global/claude-md`),

  saveGlobalClaudeMd: (_id: string, content: string) =>
    apiFetch<import('./types').ClaudeMd>(`/api/global/claude-md`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content }),
    }),

  projectLogs: (id: string) =>
    apiFetch<import('./types').ProjectLogs>(`/api/projects/${id}/logs`),

  // Card b6f5cc: background-task monitors (long-running shells / Monitor / Workflow tasks).
  monitors: (id: string) =>
    apiFetch<{ monitors: import('./types').Monitor[] }>(`/api/projects/${id}/monitors`),

  // Stop the task behind a running row (agent, Workflow, Monitor or background shell).
  stopMonitor: (id: string, mid: string) =>
    apiFetch<{ ok: boolean; stopped: boolean; via?: string }>(
      `/api/projects/${id}/monitors/${encodeURIComponent(mid)}/stop`, { method: 'POST' }),

  // Dismiss a lingering monitor row (does not kill the shell — read-only clear).
  dismissMonitor: (id: string, mid: string) =>
    apiFetch<{ ok: boolean; removed: boolean }>(`/api/projects/${id}/monitors/${mid}`, { method: 'DELETE' }),

  // spec-089 §7: last N steps of one monitor row (transcript peek on row click)
  monitorTail: (id: string, mid: string, n = 20) =>
    apiFetch<{ kind: string; status: string; path: string; lines: string[] }>(
      `/api/projects/${id}/monitors/${encodeURIComponent(mid)}/tail?n=${n}`
    ),

  tasks: (id: string) =>
    apiFetch<import('./types').Board>(`/api/projects/${id}/tasks`),

  createTask: (id: string, text: string, column?: string, description?: string | null,
               provider?: import('./types').Provider | null, model?: string | null) =>
    apiFetch<import('./types').Board>(`/api/projects/${id}/tasks`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, column, ...(description != null ? { description } : {}),
        ...(provider ? { provider } : {}), ...(model ? { model } : {}) }),
    }),

  moveTask: (id: string, card: string, to: string) =>
    apiFetch<import('./types').Board>(`/api/projects/${id}/tasks/${card}/move`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ to }),
    }),

  deleteTask: (id: string, card: string) =>
    apiFetch<import('./types').Board>(`/api/projects/${id}/tasks/${card}`, {
      method: 'DELETE',
    }),

  updateTask: (
    id: string,
    card: string,
    text: string,
    description?: string | null,
    /** Card 43665f: per-card model override. undefined = don't touch; '' = clear. */
    model?: string | null,
    provider?: import('./types').Provider | null,
  ) =>
    apiFetch<import('./types').Board>(`/api/projects/${id}/tasks/${card}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text,
        ...(description !== undefined ? { description } : {}),
        ...(model !== undefined ? { model } : {}),
        ...(provider !== undefined ? { provider } : {}),
      }),
    }),

  tasksDone: (id: string) =>
    apiFetch<{ content: string; exists: boolean }>(`/api/projects/${id}/tasks/done`),

  cardRun: (id: string, card: string) =>
    apiFetch<import('./types').RunResult>(`/api/projects/${id}/tasks/${card}/run`),

  // Card 5e1c0a: card spec sidecar
  getCardSpec: (id: string, card: string) =>
    apiFetch<import('./types').CardSpec>(`/api/projects/${id}/cards/${card}/spec`),

  putCardSpec: (id: string, card: string, content: string) =>
    apiFetch<import('./types').CardSpec>(`/api/projects/${id}/cards/${card}/spec`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content }),
    }),

  // Batch-send cards to agent → sequential queue (one at a time)
  runBatch: (id: string, cardIds: string[]) =>
    apiFetch<{ ok: boolean; queued: number; started: string | null }>(`/api/projects/${id}/cards/run-batch`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ card_ids: cardIds }),
    }),

  // Spec 009: quality gate — run tests in the card's worktree and get a verdict
  checkCard: (id: string, card: string) =>
    apiFetch<import('./types').GateResult>(
      `/api/projects/${id}/tasks/${card}/check`,
      { method: 'POST' }
    ),

  applyCard: (id: string, card: string) =>
    apiFetch<{ ok: boolean; applied: boolean; card_id: string }>(
      `/api/projects/${id}/tasks/${card}/apply`,
      { method: 'POST' }
    ),

  discardCard: (id: string, card: string) =>
    apiFetch<{ ok: boolean; discarded: boolean; card_id: string }>(
      `/api/projects/${id}/tasks/${card}/discard`,
      { method: 'POST' }
    ),

  // Review acceptance: bulk or selective archive of Review cards (moves to DONE.md).
  // Body is either { ids: [...] } for specific cards or { all: true } for the whole column.
  acceptReview: (id: string, body: { ids: string[] } | { all: true }) =>
    apiFetch<import('./types').Board & { ok: boolean; accepted: number }>(
      `/api/projects/${id}/cards/accept-review`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }
    ),

  files: (id: string, path: string) =>
    apiFetch<import('./types').FileListing>(
      `/api/projects/${id}/files?path=${encodeURIComponent(path)}`
    ),

  file: (id: string, path: string) =>
    apiFetch<import('./types').FileContent>(
      `/api/projects/${id}/file?path=${encodeURIComponent(path)}`
    ),

  // Spec-037: multi-chat per project
  chats: (id: string) =>
    apiFetch<import('./types').ChatsResponse>(`/api/projects/${id}/chats`),

  /** `session_id` continues an existing Claude session of the project; asking twice returns the same chat. */
  createChat: (id: string, options?: { name?: string; provider?: import('./types').Provider; model?: string; session_id?: string }) =>
    apiFetch<import('./types').Chat>(`/api/projects/${id}/chats`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(options ?? {}),
    }),

  /** spec-092: `provider`/`model`/`backend`/`account` switch this chat's runtime mid-session.
   *  They are validated against the RESULTING state server-side and applied as a
   *  compare-and-swap on `expected_revision` — send the `runtime_revision` the UI last read,
   *  and on 409 refetch the chat before retrying. 409 also means "busy" (a turn, a background
   *  turn or live sub-agents), distinguished by `busy:true` in the error body. */
  patchChat: (
    id: string,
    chatId: string,
    patch: {
      name?: string
      active?: boolean
      provider?: import('./types').Provider
      model?: string | null
      backend?: string | null
      account?: string | null
      codex_account?: string | null
      expected_revision?: number
      /** spec-102: compact after an answer, once the context passes the early point. */
      early_compact?: boolean
    },
  ) =>
    apiFetch<{ active: string; chat: import('./types').Chat }>(
      `/api/projects/${id}/chats/${encodeURIComponent(chatId)}`,
      {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(patch),
      }
    ),

  /** spec-092 P2: build (commit=false) or ARM (commit=true) the handoff block a runtime
   *  crossing hands to the other engine. Deterministic server-side — no model call, so an
   *  all-local chat's transcript never leaves the box to be summarised. */
  chatHandoff: (
    id: string,
    chatId: string,
    payload: {
      messages: { role: string; text: string; tools?: unknown[] }[]
      from_label: string
      to_label: string
      commit?: boolean
      text?: string
    },
  ) =>
    apiFetch<{
      armed?: boolean
      handoff: {
        text: string
        constraints: string[]
        files: string[]
        recent: { role: string; text: string }[]
        unreplayed: number
      }
    }>(`/api/projects/${id}/chats/${encodeURIComponent(chatId)}/handoff`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),

  deleteChat: (id: string, chatId: string) =>
    apiFetch<{ ok: boolean; active: string }>(
      `/api/projects/${id}/chats/${encodeURIComponent(chatId)}`,
      { method: 'DELETE' }
    ),

  // C2: session management
  sessions: (id: string) =>
    apiFetch<{ sessions: import('./types').SessionInfo[] }>(`/api/projects/${id}/sessions`),

  // spec-042: rotate with optional handoff flag.
  // handoff=true → backend builds a cheap summary and seeds the next session.
  // handoff=false (or omitted) → blank reset (prior behaviour).
  // chatId = the chat on screen; without it the server resets whichever chat it calls active.
  rotate: (id: string, handoff: boolean, chatId?: string) =>
    apiFetch<{ ok: boolean; reset: boolean; handoff: boolean }>(
      `/api/projects/${id}/rotate`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ handoff, chat_id: chatId || undefined }),
      }
    ),

  setSession: (id: string, body: { action: 'new' } | { action: 'resume'; session_id: string }) =>
    apiFetch<{ active: string | null }>(`/api/projects/${id}/session`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),

  // spec-098: delete a whole session everywhere. dry_run -> plan + plan_token; else execute.
  // Failures throw like apiFetch (status + body {error, code}); see lib/forget.ts for the mapping.
  deleteSession: (
    id: string, provider: string, sid: string,
    body:
      | { dry_run: true }
      | { dry_run: false; plan_token: string; also_delete?: { provider: string; session_id: string }[] },
  ) =>
    apiFetch<
      | { ok: true; plan_token: string; plan: import('./lib/forget').ForgetPlan }
      | { ok: true; deleted: Record<string, number>; also_deleted: { provider: string; session_id: string }[]; residue: string }
    >(
      `/api/projects/${id}/sessions/${encodeURIComponent(provider)}/${encodeURIComponent(sid)}/delete`,
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) },
    ),

  // spec-098 P4: forget a chat's turns from an anchor (a user row's uuid) to the end of its session.
  // dry_run -> plan + plan_token; else execute. Failures throw like apiFetch ({error, code}).
  forgetFromHere: (
    id: string, chatId: string,
    body: ({ anchor_uuid: string } | { anchor_run_id: string }) & (
      | { dry_run: true }
      | { dry_run: false; plan_token: string; also_delete?: { provider: string; session_id: string }[] }),
  ) =>
    apiFetch<
      | { ok: true; plan_token: string; plan: import('./lib/forget').ForgetTurnPlan }
      | import('./lib/forget').ForgetTurnResult
    >(
      `/api/projects/${id}/chats/${encodeURIComponent(chatId)}/forget`,
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) },
    ),

  // #2: manual label for any session (empty = remove)
  setSessionLabel: (id: string, sid: string, label: string) =>
    apiFetch<{ ok: boolean; session_id: string; label: string | null }>(
      `/api/projects/${id}/sessions/${encodeURIComponent(sid)}/label`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ label }),
      }
    ),

  // #4: run project tests
  runTests: (id: string) =>
    apiFetch<import('./types').TestResult>(`/api/projects/${id}/test`, {
      method: 'POST',
    }),

  // `anchor` (spec-079) centres the returned window on a specific message instead of the
  // tail — without it the feed is capped at the last 100 messages and an older search hit
  // is unreachable. A miss on both anchors degrades to the tail, so it is always safe.
  // `continuity` (spec-095) names ONE thread of a non-default provider — a Codex thread or a
  // Grok session — by provider + its own resume id; `continuityQuery` owns the wire names so no
  // call site spells `codex_thread_id` / `grok_session_id` itself. Claude's id is `sessionId`.
  // `page` pages a session by message position (HistoryMessage.idx): `before` = the `limit`
  // messages just above that one (scrolling back), `since` = that message to the end.
  sessionHistory: (id: string, sessionId?: string, anchor?: { uuid?: string; ts?: number },
                   continuity?: { provider?: string; id?: string | null },
                   page?: { before?: number; since?: number; limit?: number },
                   chatId?: string) => {
    const p = new URLSearchParams()
    // The chat on screen: without it an id-less read answers for the server's active chat.
    if (chatId) p.set('chat_id', chatId)
    if (sessionId) p.set('session_id', sessionId)
    if (anchor?.uuid) p.set('around_uuid', anchor.uuid)
    if (anchor?.ts) p.set('around_ts', String(Math.round(anchor.ts)))
    if (page?.before != null) p.set('before', String(page.before))
    if (page?.since != null) p.set('since', String(page.since))
    if (page?.limit != null) p.set('limit', String(page.limit))
    for (const [k, v] of Object.entries(continuityQuery(continuity?.provider, continuity?.id))) p.set(k, v)
    const qs = p.toString()
    return apiFetch<import('./types').SessionHistoryResponse>(
      `/api/projects/${id}/session-history${qs ? `?${qs}` : ''}`
    )
  },

  // C1-stop: interrupt the running agent on the server
  stopChat: (id: string) =>
    apiFetch<{ ok: boolean; stopped: boolean }>(`/api/projects/${id}/chat/stop`, {
      method: 'POST',
    }),

  // spec-089 §1: stop every running Workflow/sub-agent (monitors panel button)
  stopAgents: (id: string) =>
    apiFetch<{ ok: boolean; stopped: string[]; via: string }>(`/api/projects/${id}/agents/stop`, {
      method: 'POST',
    }),

  // ops:b2a081 — mark project as seen (clears attention badge on background tabs)
  projectSeen: (id: string) =>
    apiFetch<{ ok: boolean; awaiting: boolean }>(`/api/projects/${id}/seen`, {
      method: 'POST',
    }),

  // spec-073: rewind tracked files to the checkpoint at a user message (file undo).
  rewindFiles: (id: string, messageUuid: string) =>
    apiFetch<{ ok: boolean }>(`/api/projects/${id}/rewind`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message_uuid: messageUuid }),
    }),

  // Chat message queue — server-side persist; survives page reload
  chatQueue: (id: string) =>
    apiFetch<{ items: Array<{ id: string; text: string; created_at: number }> }>(
      `/api/projects/${id}/chat/queue`
    ),
  chatQueueAdd: (id: string, text: string, chatId?: string) =>
    apiFetch<{ item: { id: string; text: string; created_at: number } }>(
      `/api/projects/${id}/chat/queue`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        // Multichat: carry the originating chat_id so the drained run routes back to this tab.
        body: JSON.stringify({ text, ...(chatId ? { chat_id: chatId } : {}) }),
      }
    ),
  // spec-086: inject a message into the RUNNING turn (CLI steering); server falls back to
  // the ordinary queue when the turn is not steerable — {steered:false, item} then.
  // spec-089 §5: `urgent` interrupts the running turn (like Stop) and enqueues at the HEAD
  // of the queue instead — for local CLI commands (/goal, /clear, ...) that only take effect
  // at a turn boundary. Response then carries `urgent`/`interrupted`.
  // `mode` = the toggles. A message joins only a turn of its own kind (planning, asking, normal);
  // otherwise it becomes a turn of its own, in the mode it was sent in.
  chatSteer: (id: string, text: string, chatId?: string, msgId?: string, urgent?: boolean,
              mode?: { plan_mode: boolean; ask_mode: boolean; effort?: string }) =>
    apiFetch<{
      steered: boolean;
      item?: { id: string; text: string; created_at: number };
      urgent?: boolean;
      interrupted?: boolean;
    }>(
      `/api/projects/${id}/chat/steer`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          text,
          ...(chatId ? { chat_id: chatId } : {}),
          ...(msgId ? { msg_id: msgId } : {}),
          ...(urgent ? { urgent: true } : {}),
          ...mode,
        }),
      }
    ),
  chatQueueEdit: (id: string, msgId: string, text: string) =>
    apiFetch<{ item: { id: string; text: string; created_at: number } }>(
      `/api/projects/${id}/chat/queue/${encodeURIComponent(msgId)}`,
      {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text }),
      }
    ),
  chatQueueDelete: (id: string, msgId: string) =>
    apiFetch<{ ok: boolean }>(
      `/api/projects/${id}/chat/queue/${encodeURIComponent(msgId)}`,
      { method: 'DELETE' }
    ),

  // Check whether there is an active run (for restoring UI after refresh)
  projectRunning: (id: string) =>
    apiFetch<{ running: boolean }>(`/api/projects/${id}/running`),

  // Spec-035 L3: cold-open snapshot — current LiveTurn buffer (running state + event history)
  projectLive: (id: string) =>
    apiFetch<import('./types').LiveTurnSnapshot>(`/api/projects/${id}/live`),

  // Agent skills (global + project)
  projectSkills: (id: string) =>
    apiFetch<{
      global: { name: string; description: string }[]
      project: { name: string; description: string }[]
    }>(`/api/projects/${id}/skills`),

  // Incident scanner: manual trigger + count of active err-cards on the board
  scanErrors: (id: string) =>
    apiFetch<{ ok: boolean; scanned: number; added: number; updated: number; error?: string }>(
      `/api/projects/${id}/scan-errors`, { method: 'POST' }
    ),
  projectIncidents: (id: string) =>
    apiFetch<{ count: number; by_column: Record<string, number> }>(
      `/api/projects/${id}/incidents`
    ),

  // Feature B: project memory files
  memory: (id: string) =>
    apiFetch<import('./types').ProjectMemory>(`/api/projects/${id}/memory`),

  saveMemory: (id: string, name: string, content: string) =>
    apiFetch<import('./types').ProjectMemory>(`/api/projects/${id}/memory/${encodeURIComponent(name)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content }),
    }),

  deleteMemory: (id: string, name: string) =>
    apiFetch<import('./types').ProjectMemory>(`/api/projects/${id}/memory/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    }),

  // spec-091 Phase 1: declarative agent role registry (.claude-ops/roles/), mirrors the
  // memory endpoints above exactly — see IMPLEMENTATION.md §4.
  roles: (id: string) =>
    apiFetch<import('./types').ProjectRoles>(`/api/projects/${id}/roles`),

  // Policy rules (docs/RULES.md): read-only list with hit counts; rules are edited as files.
  rules: (id: string) =>
    apiFetch<import('./types').ProjectRules>(`/api/projects/${id}/rules`),

  role: (id: string, name: string, scope: import('./types').RoleScope) =>
    apiFetch<import('./types').RoleFile>(
      `/api/projects/${id}/roles/${encodeURIComponent(name)}?scope=${encodeURIComponent(scope)}`
    ),

  // `overwrite` is sent only when the caller KNOWS the write should replace an existing
  // file (a self-edit of the file already open, or the operator confirmed a 409 from a
  // prior attempt) — FX4/N5: the backend now answers 409 when the target exists and this
  // flag is absent, so an unconditional `{overwrite:true}` here would defeat that guard.
  saveRole: (id: string, name: string, scope: import('./types').RoleScope, content: string, overwrite?: boolean) =>
    apiFetch<{ role: import('./types').RoleJSON }>(
      `/api/projects/${id}/roles/${encodeURIComponent(name)}`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(overwrite ? { scope, content, overwrite: true } : { scope, content }),
      }
    ),

  deleteRole: (id: string, name: string, scope: import('./types').RoleScope) =>
    apiFetch<{ ok: boolean }>(
      `/api/projects/${id}/roles/${encodeURIComponent(name)}?scope=${encodeURIComponent(scope)}`,
      { method: 'DELETE' }
    ),

  setRoleEnabled: (id: string, name: string, scope: import('./types').RoleScope, enabled: boolean) =>
    apiFetch<{ role: import('./types').RoleJSON }>(
      `/api/projects/${id}/roles/${encodeURIComponent(name)}/enabled`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ scope, enabled }),
      }
    ),

  // Free chats (not bound to a project)
  freeCreate: (body?: { cwd?: string; model?: string; label?: string; provider?: import('./types').Provider }) =>
    apiFetch<{ id: string; label: string; cwd: string; model: string; created_at: number }>(
      '/api/free',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body || {}),
      }
    ),

  freeRename: (id: string, label: string) =>
    apiFetch<{ ok: boolean; id: string; label: string }>(`/api/free/${id}/rename`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ label }),
    }),

  freeDelete: (id: string) =>
    apiFetch<{ ok: boolean }>(`/api/free/${id}`, { method: 'DELETE' }),

  // Claude Code subscription limits (rate_limits SDK, updated passively)
  usage: () => apiFetch<UsageLimits>('/api/usage'),
  systemLoad: (signal?: AbortSignal) => apiFetch<SystemLoad>('/api/system-load', { signal }),

  // Multi-subscription: list accounts, add one, switch which one new runs use.
  accounts: () => apiFetch<AccountsPayload>('/api/accounts'),
  accountAdd: (id: string, label?: string) =>
    apiFetch<{ ok: boolean; linked: string[]; next_step: string }>(
      '/api/accounts', { method: 'POST', body: JSON.stringify({ id, label }) }),
  accountActivate: (id: string) =>
    apiFetch<{ ok: boolean; active: string; in_flight: number }>(
      '/api/accounts/active', { method: 'POST', body: JSON.stringify({ id }) }),
  accountRemove: (id: string) =>
    apiFetch<{ ok: boolean; active: string }>(
      '/api/accounts/remove', { method: 'POST', body: JSON.stringify({ id }) }),
  // Every subscription of every provider; each verb answers with the fresh list.
  subscriptions: () => apiFetch<SubscriptionsAnswer>('/api/subscriptions'),
  subscriptionAdd: (provider: string, label: string) =>
    apiFetch<SubscriptionsAnswer>(`/api/subscriptions/${provider}`, { ...POST_JSON, body: JSON.stringify({ label }) }),
  subscriptionDo: (provider: string, id: string, verb: 'default' | 'off' | 'logout' | 'remove' | 'rename', body: object = {}) =>
    apiFetch<SubscriptionsAnswer>(
      `/api/subscriptions/${provider}/${encodeURIComponent(id)}/${verb}`, { ...POST_JSON, body: JSON.stringify(body) }),
  deviceLoginStart: (provider: string, id: string, mode: 'code' | 'link') =>
    apiFetch<DeviceLogin>(
      `/api/subscriptions/${provider}/${encodeURIComponent(id)}/login`, { ...POST_JSON, body: JSON.stringify({ mode }) }),
  deviceLogin: (loginId: string) => apiFetch<DeviceLogin>(`/api/subscriptions/login/${loginId}`),
  deviceLoginLink: (loginId: string, url: string) =>
    apiFetch<DeviceLogin>(`/api/subscriptions/login/${loginId}/link`, { ...POST_JSON, body: JSON.stringify({ url }) }),
  deviceLoginCancel: (loginId: string) =>
    apiFetch<{ ok: boolean }>(`/api/subscriptions/login/${loginId}/cancel`, { ...POST_JSON, body: '{}' }),
  /** Start `claude auth login` for this account on the server → the sign-in URL. */
  accountLoginStart: (id: string) =>
    apiFetch<AccountLoginSession>(
      `/api/accounts/${encodeURIComponent(id)}/login`, { method: 'POST', body: '{}' }),
  /** Hand the code the browser showed to the waiting CLI. */
  accountLoginCode: (loginId: string, code: string) =>
    apiFetch<AccountLoginSession>(
      `/api/accounts/login/${encodeURIComponent(loginId)}/code`,
      { method: 'POST', body: JSON.stringify({ code }) }),
  accountLoginCancel: (loginId: string) =>
    apiFetch<{ ok: boolean }>(
      `/api/accounts/login/${encodeURIComponent(loginId)}/cancel`, { method: 'POST', body: '{}' }),

  // Usage analytics — full historical cost/usage over ALL ~/.claude transcripts
  // (CLI + Cardloop + sub-agents). days='all' for all-time; models = filter subset.
  usageDashboard: (days: number | 'all' = 30, models?: string[]) => {
    const p = new URLSearchParams()
    p.set('days', String(days))
    if (models && models.length) p.set('models', models.join(','))
    return apiFetch<UsageDashboard>(`/api/usage/dashboard?${p.toString()}`)
  },

  // Cardloop-originated cost ledger: by entrypoint (chat/card/deferred) + ultracode flag.
  usageLedger: (days: number | 'all' = 7) =>
    apiFetch<UsageLedger>(`/api/usage/ledger?days=${days === 'all' ? 9999 : days}`),

  // Force an immediate incremental transcript re-scan.
  usageScan: () =>
    apiFetch<{ ok: boolean; scan: { new: number; updated: number; skipped: number; turns: number; sessions: number } }>(
      '/api/usage/scan', { method: 'POST' }),

  // Export usage as CSV (by project + branch).
  usageExport: (days: number | 'all' = 30, models?: string[]): Promise<Blob> => {
    const p = new URLSearchParams()
    p.set('days', String(days))
    if (models && models.length) p.set('models', models.join(','))
    return fetch(`/api/usage/export.csv?${p.toString()}`, OPTS).then(r => {
      if (!r.ok) throw new Error('export failed')
      return r.blob()
    })
  },

  // Change project model (fable/opus/sonnet/haiku) — takes effect on the next request
  setModel: (id: string, model: 'fable' | 'opus' | 'sonnet' | 'haiku') =>
    apiFetch<{ ok: boolean; model: string; topics_updated: number }>(
      `/api/projects/${id}/model`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model }),
      }
    ),

  // Global file browser (from $HOME)
  globalFiles: (path: string) =>
    apiFetch<import('./types').FileListing>(
      `/api/global/files?path=${encodeURIComponent(path)}`
    ),

  globalFile: (path: string) =>
    apiFetch<import('./types').FileContent>(
      `/api/global/file?path=${encodeURIComponent(path)}`
    ),

  globalFileWrite: (path: string, content: string) =>
    apiFetch<{ ok: boolean; path: string }>(
      `/api/global/file?path=${encodeURIComponent(path)}`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ content }),
      }
    ),

  // Explorer: absolute-path view shared by the project Files tab and Server files.
  // `project` only adds that project's cwd as a reachable root.
  fsInfo: (project?: string) =>
    apiFetch<import('./types').FsInfo>(`/api/fs/info${project ? `?project=${encodeURIComponent(project)}` : ''}`),

  fsList: (path: string, project?: string) =>
    apiFetch<import('./types').FsListing>(`/api/fs/list?${fsQuery(path, project)}`),

  fsFile: (path: string, project?: string) =>
    apiFetch<import('./types').FsFile>(`/api/fs/file?${fsQuery(path, project)}`),

  fsWrite: (path: string, content: string, baseRev: string | null, project?: string, force?: boolean) =>
    apiFetch<{ ok: boolean; path: string; rev: string; size: number }>(
      `/api/fs/file?${fsQuery(path, project)}`,
      {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ content, base_rev: baseRev, force: !!force }),
      }
    ),

  fsRecent: (project: string) =>
    apiFetch<{ items: import('./types').FsRecent[] }>(`/api/fs/recent?project=${encodeURIComponent(project)}`),

  fsStat: (text: string, base?: string, project?: string) =>
    apiFetch<import('./types').FsStat>(
      `/api/fs/stat?${fsQuery(text, project)}${base ? `&base=${encodeURIComponent(base)}` : ''}`
    ),

  // Prompt templates
  prompts: () =>
    apiFetch<{ prompts: import('./types').Prompt[] }>('/api/prompts'),

  createPrompt: (body: { title: string; text: string; category?: string }) =>
    apiFetch<{ prompt: import('./types').Prompt }>('/api/prompts', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),

  deletePrompt: (id: string) =>
    apiFetch<{ ok: boolean }>(`/api/prompts/${id}`, { method: 'DELETE' }),

  updatePrompt: (id: string, body: { title?: string; text?: string; category?: string }) =>
    apiFetch<{ prompt: import('./types').Prompt }>(`/api/prompts/${id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),

  // Project structure health check
  projectHealth: (id: string) =>
    apiFetch<import('./types').ProjectStructureHealth>(`/api/projects/${id}/health`),

  // Project health check (features/project_health): real ailments only, [] when healthy.
  // fresh=true bypasses the ~5 min server cache (the Tests button / Re-check).
  projectHealthCheck: (id: string, fresh = false) =>
    apiFetch<import('./types').ProjectHealthCheck>(
      `/api/projects/${id}/health-check${fresh ? '?fresh=1' : ''}`),

  ackHealthFinding: (id: string, checkId: string, sha256: string) =>
    apiFetch<import('./types').ProjectHealthCheck>(`/api/projects/${id}/health-check/ack`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ check_id: checkId, sha256 }),
    }),

  renameProject: (id: string, slug: string) =>
    apiFetch<{ ok: boolean; new_id: string; new_cwd: string; new_name?: string }>(
      `/api/projects/${id}/rename`,
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ slug }) }
    ),

  /** Change the human-readable display label only. ID and cwd are NOT changed.
   *  POST /api/projects/{id}/label  {name: string} → {ok, id, name}
   *  Errors: 400 (empty / >80 chars), 404 (not found). */
  renameLabel: (id: string, name: string) =>
    apiFetch<{ ok: boolean; id: string; name: string }>(
      `/api/projects/${id}/label`,
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }) }
    ),

  /** Send a test Web Push to all subscribed devices → {ok, sent, total}. */
  pushTest: () =>
    apiFetch<{ ok: boolean; sent: number; total: number }>('/api/push/test', { method: 'POST' }),

  auditProject: (id: string) =>
    apiFetch<{ ok: boolean; card_id: string }>(`/api/projects/${id}/audit`, { method: 'POST' }),

  upgradeProject: (id: string) =>
    apiFetch<{ ok: boolean; card_id: string }>(`/api/projects/${id}/upgrade`, { method: 'POST' }),

  // Spec 007: project secrets — values are NEVER returned, only key names
  secrets: (id: string) =>
    apiFetch<import('./types').ProjectSecrets>(`/api/projects/${id}/secrets`),

  setSecret: (id: string, key: string, value: string) =>
    apiFetch<import('./types').ProjectSecrets>(`/api/projects/${id}/secrets/${encodeURIComponent(key)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ value }),
    }),

  deleteSecret: (id: string, key: string) =>
    apiFetch<import('./types').ProjectSecrets>(`/api/projects/${id}/secrets/${encodeURIComponent(key)}`, {
      method: 'DELETE',
    }),

  // Spec 008: Timeline — project bus event history (JSONL log)
  timeline: (id: string, opts?: { limit?: number; before?: number }) => {
    const params = new URLSearchParams()
    if (opts?.limit != null) params.set('limit', String(opts.limit))
    if (opts?.before != null) params.set('before', String(opts.before))
    const qs = params.toString()
    return apiFetch<{ events: import('./types').TimelineEvent[] }>(
      `/api/projects/${id}/timeline${qs ? `?${qs}` : ''}`
    )
  },

  // Git: commit (if dirty) + push in one button
  gitSync: (id: string, message?: string) =>
    apiFetch<{ ok: boolean; committed: boolean; pushed: boolean; message: string | null; log: string }>(
      `/api/projects/${id}/git/sync`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(message ? { message } : {}),
      }
    ),

  // Settings (card f2ba02): global + per-project
  settings: () =>
    apiFetch<import('./types').GlobalSettings>(`/api/settings`),

  saveSettings: (partial: Record<string, unknown>) =>
    apiFetch<{ ok: boolean; stored: Record<string, unknown> }>(`/api/settings`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(partial),
    }),

  projectSettings: (id: string) =>
    apiFetch<import('./types').ProjectSettings>(`/api/projects/${id}/settings`),

  saveProjectSettings: (id: string, partial: Partial<import('./types').ProjectSettings>) =>
    apiFetch<{ ok: boolean; topics_updated: number; settings: import('./types').ProjectSettings }>(
      `/api/projects/${id}/settings`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(partial),
      }
    ),

  // TG error notifications — enable/disable per-project
  toggleNotifyOnError: (id: string, enabled: boolean) =>
    apiFetch<{ ok: boolean; notify_on_error: boolean; topics_updated: number }>(
      `/api/projects/${id}/notify-on-error`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
      }
    ),

  // spec-067: Autopilot — per-project mode
  setAutopilotMode: (id: string, mode: 'off' | 'propose' | 'auto') =>
    apiFetch<{ mode: 'off' | 'propose' | 'auto' }>(
      `/api/projects/${id}/autopilot`,
      {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode }),
      }
    ),

  // spec-067: Autopilot — global status + controls
  autopilotStatus: () =>
    apiFetch<import('./types').AutopilotStatus>('/api/autopilot/status'),

  setAutopilotGlobal: (enabled: boolean) =>
    apiFetch<import('./types').AutopilotStatus>('/api/autopilot/global', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    }),

  autopilotPause: () =>
    apiFetch<import('./types').AutopilotStatus>('/api/autopilot/pause', { method: 'POST' }),

  autopilotResume: () =>
    apiFetch<import('./types').AutopilotStatus>('/api/autopilot/resume', { method: 'POST' }),

  // spec-067: shadow tick + decision log
  autopilotDecisions: (limit = 20) =>
    fetch(`/api/autopilot/decisions?limit=${limit}`, { credentials: 'include' })
      .then(r => r.ok ? r.json() : { decisions: [] })
      .then((d: { decisions?: import('./types').AutopilotDecision[] }) => d.decisions ?? []),

  autopilotTick: () =>
    fetch('/api/autopilot/tick', { method: 'POST', credentials: 'include' })
      .then(r => r.ok ? r.json() : { ran: false, active: false, decisions: [] })
      .then((d: { ran: boolean; active: boolean; decisions: import('./types').AutopilotDecision[] }) => d),

  // spec-067: Director — reads project state and proposes a plan (planning cards only, no code changes)
  autopilotRunDirector: async (projectId: string): Promise<import('./types').DirectorResult> => {
    try {
      return await apiFetch<import('./types').DirectorResult>(
        `/api/autopilot/director/${encodeURIComponent(projectId)}`,
        { method: 'POST' }
      )
    } catch (e: unknown) {
      if (e instanceof Error && (e as Error & { status?: number }).status === 404) {
        return { ok: false, reason: 'Endpoint not available yet', assessment: '', priority: 'P4', focus: '', proposed_cards: [], question_for_operator: null, cards_created: 0, notebook_note: '' }
      }
      throw e
    }
  },

  // Cross-device UI layout (open tabs/active/sidebar/split) — server source of truth
  uiState: () =>
    apiFetch<{ state: Record<string, unknown> }>('/api/ui-state'),

  saveUiState: (state: Record<string, unknown>) =>
    apiFetch<{ ok: boolean }>('/api/ui-state', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ state }),
    }),

  // Spec-019: Schedules registry
  schedules: (qs = '') =>
    apiFetch<import('./tabs/SchedulesTab').SchedulesResponse>(`/api/schedules${qs}`),

  schedulesScan: () =>
    apiFetch<{ queued: boolean }>('/api/schedules/scan', { method: 'POST' }),

  schedulesInvestigate: (id: string) =>
    apiFetch<{ card_id: string }>(`/api/schedules/${encodeURIComponent(id)}/investigate`, { method: 'POST' }),

  // Spec-020: Deferred Runs
  deferredCreate: (body: Record<string, unknown>) =>
    apiFetch<{ id: string; status: string }>('/api/deferred', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),

  deferredList: (qs = '') =>
    apiFetch<unknown[]>(`/api/deferred${qs}`),

  deferredDelete: (id: string) =>
    apiFetch<{ cancelled: boolean }>(`/api/deferred/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  // spec-051: resolve an awaiting_confirmation auto-resume record
  deferredConfirm: (id: string, body: { decision: 'yes' | 'no'; remember: boolean }) =>
    apiFetch<{ ok: boolean; status: string; remembered: string | null; noop?: boolean }>(
      `/api/deferred/${encodeURIComponent(id)}/confirm`,
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) },
    ),

  deferredUpdate: (id: string, body: Record<string, unknown>) =>
    apiFetch<Record<string, unknown>>(`/api/deferred/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(body) }),

  // spec-080: plan-mode approval gate
  planGet: (projectId: string, planId: string) =>
    apiFetch<{ id: string; status: string; plan_text: string; chat_id: string | null;
               plan_file_path: string | null }>(
      `/api/projects/${projectId}/plan/${encodeURIComponent(planId)}`),

  planDecide: (projectId: string, planId: string,
               body: { decision: 'approve' | 'reject'; feedback?: string }) =>
    apiFetch<{ ok: boolean; status: string; noop?: boolean }>(
      `/api/projects/${projectId}/plan/${encodeURIComponent(planId)}/decide`,
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) },
    ),

  // spec-082 A: ask-mode per-tool approval — same store as the plan gate, kind-agnostic route
  decisionGet: (projectId: string, decisionId: string) =>
    apiFetch<{ id: string; kind: string; status: string; tool_name?: string;
               tool_preview?: string; chat_id: string | null }>(
      `/api/projects/${projectId}/decision/${encodeURIComponent(decisionId)}`),

  decisionDecide: (projectId: string, decisionId: string,
                   body: { decision: 'allow' | 'allow_always' | 'deny'; feedback?: string }) =>
    apiFetch<{ ok: boolean; status: string; noop?: boolean }>(
      `/api/projects/${projectId}/decision/${encodeURIComponent(decisionId)}/decide`,
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) },
    ),

  // Spec-023: Project Archive
  archiveProject: (id: string) =>
    apiFetch<{ archived: boolean }>(`/api/projects/${id}/archive`, { method: 'POST' }),

  unarchiveProject: (id: string) =>
    apiFetch<{ archived: boolean }>(`/api/projects/${id}/unarchive`, { method: 'POST' }),

  archivedProjects: () =>
    apiFetch<{ projects: { id: string; name: string; cwd: string }[] }>('/api/projects/archived'),

  // Spec-025: Project Delete
  deletePrecheck: (id: string) =>
    apiFetch<{ is_git: boolean; uncommitted_count: number; unpushed_count: number; branch: string | null; has_remote: boolean }>(
      `/api/projects/${id}/delete-precheck`
    ),

  deleteProject: (id: string, confirmName: string) =>
    apiFetch<{ deleted: boolean; trash_path: string; purge_at: string }>(
      `/api/projects/${id}/delete`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ confirm_name: confirmName }),
      }
    ),

  trash: () =>
    apiFetch<{ trash: Array<{ entry: string; id: string; name: string; original_cwd: string; deleted_at: string; days_left: number }> }>(
      '/api/trash'
    ),

  restoreTrash: (entry: string) =>
    apiFetch<{ restored: boolean; cwd: string }>(
      `/api/trash/${encodeURIComponent(entry)}/restore`,
      { method: 'POST' }
    ),

  // Spec-024: Project Groups
  projectGroups: () =>
    apiFetch<import('./types').ProjectGroups>('/api/project-groups'),

  setProjectGroup: (id: string, group: string | null) =>
    apiFetch<{ ok: boolean }>(`/api/projects/${id}/group`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ group }),
    }),

  manageGroups: (groups: string[]) =>
    apiFetch<{ ok: boolean }>('/api/project-groups', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ groups }),
    }),

  createGroup: (name: string) =>
    apiFetch<{ groups: string[]; assignments: Record<string, string> }>('/api/project-groups/create', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    }),

  renameGroup: (from: string, to: string) =>
    apiFetch<{ groups: string[]; assignments: Record<string, string> }>('/api/project-groups/rename', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ from, to }),
    }),

  deleteGroup: (name: string) =>
    apiFetch<{ groups: string[]; assignments: Record<string, string> }>('/api/project-groups/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    }),

  reorderGroups: (order: string[]) =>
    apiFetch<{ groups: string[]; assignments: Record<string, string> }>('/api/project-groups/reorder', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ order }),
    }),

  // Spec-031: Favorites
  setFavorite: (id: string, favorite: boolean) =>
    apiFetch<{ ok: boolean }>(`/api/projects/${id}/favorite`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ favorite }),
    }),

  // Spec-026 Phase 2: TOTP 2FA
  totpStatus: () =>
    apiFetch<{ enabled: boolean }>('/api/auth/totp/status'),

  totpEnroll: () =>
    apiFetch<{ secret: string; otpauth_uri: string; recovery_codes: string[] }>('/api/auth/totp/enroll', {
      method: 'POST',
    }),

  totpActivate: (code: string) =>
    apiFetch<{ enabled: boolean }>('/api/auth/totp/activate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ code }),
    }),

  totpDisable: () =>
    apiFetch<{ enabled: boolean }>('/api/auth/totp', { method: 'DELETE' }),

  // Spec-026 Phase 3: Global encrypted secret vault (names+categories only — no values)
  secretsList: () =>
    apiFetch<{ secrets: Array<{ name: string; category: string }> }>('/api/secrets'),

  secretReveal: (name: string) =>
    apiFetch<{ name: string; value: string; category: string; notes: string; updated_at: string }>(
      `/api/secrets/${encodeURIComponent(name)}`
    ),

  secretSet: (body: { name: string; value: string; category?: string; notes?: string }) =>
    apiFetch<{ name: string; category: string; ok: true }>('/api/secrets', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),

  secretDelete: (name: string) =>
    apiFetch<{ name: string; deleted: true }>(
      `/api/secrets/${encodeURIComponent(name)}`,
      { method: 'DELETE' }
    ),

  // Epic-lens: spec list + spec content (GET /api/projects/{id}/epic-specs)
  epicSpecs: (id: string) =>
    apiFetch<import('./types').EpicSpecsResp>(`/api/projects/${id}/epic-specs`),

  epicSpecContent: (id: string, name: string) =>
    apiFetch<{ name: string; content: string }>(`/api/projects/${id}/epic-specs/${encodeURIComponent(name)}`),

  // Spec-065: module/extension registry
  listModules: () =>
    apiFetch<{ modules: import('./types').Module[] }>('/api/modules'),

  setModule: (id: string, enabled: boolean) =>
    apiFetch<{ ok: boolean; module: import('./types').Module }>(`/api/modules/${encodeURIComponent(id)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    }),

  // spec-066: persist a module's config block (e.g. the browser backend selection).
  setModuleConfig: (id: string, config: Record<string, unknown>) =>
    apiFetch<{ ok: boolean; module: import('./types').Module }>(`/api/modules/${encodeURIComponent(id)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ config }),
    }),

  // spec-066: pluggable browser backends + Cloak Manager.
  browserBackends: () =>
    apiFetch<import('./types').BrowserBackends>('/api/browser/backends'),

  installCloak: () =>
    apiFetch<{ ok: boolean; started: boolean }>('/api/browser/install-cloak', { method: 'POST' }),

  setManagerToken: (token: string) =>
    apiFetch<{ ok: boolean; token_set: boolean }>('/api/browser/manager-token', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token }),
    }),

  browserProfiles: () =>
    apiFetch<{ profiles: import('./types').CloakProfile[]; error?: string }>('/api/browser/profiles'),

  browserProfileAction: (id: string, action: 'launch' | 'stop') =>
    apiFetch<{ ok: boolean }>(`/api/browser/profiles/${encodeURIComponent(id)}/${action}`, { method: 'POST' }),

  // Spec-074: global search (Cmd/Ctrl+K) over chat transcripts + timelines + boards.
  search: (q: string, opts?: { limit?: number; project?: string }) => {
    const p = new URLSearchParams()
    p.set('q', q)
    if (opts?.limit) p.set('limit', String(opts.limit))
    if (opts?.project) p.set('project', opts.project)
    return apiFetch<import('./types').SearchResponse>(`/api/search?${p.toString()}`)
  },

  // Manual full rebuild of the search index — normal operation relies on the
  // background incremental loop; this is the 'index looks stale' escape hatch.
  searchReindex: () =>
    apiFetch<{ ok: boolean; chat_docs: number; timeline_docs: number; board_docs: number; files_scanned: number }>(
      '/api/search/reindex', { method: 'POST' }),
}
