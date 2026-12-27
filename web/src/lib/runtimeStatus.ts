/** spec-093: ONE source for "which runtime (engine x subscription) is this chat spending".
 *
 *  Before this module three widgets answered that question from three sources on three
 *  cadences: the top pill read the GLOBAL account from /api/usage every 30 s, the chat's
 *  runtime menu read /api/agent-providers ONCE at mount (so its "· default" marker went stale
 *  the moment the operator switched), and a pill next to the model showed the PROJECT pin.
 *  Every one of them could disagree with the subscription a turn actually billed.
 *
 *  Now every consumer reads one polled snapshot, keys runtimes the same way the picker PATCH
 *  does, and resolves a chat's effective runtime through ONE chain
 *  (chat -> project -> globally active -> main, see accounts.resolve), so the thing a widget
 *  highlights and the thing the engine receives cannot drift apart. */
import { useSyncExternalStore } from 'react'
import { api, type UsageLimits, type UsageLimitRow } from '../api'
import type { AgentProviderInfo, Chat, Provider } from '../types'
import {
  DEFAULT_PROVIDER, PROVIDER_IDS, isAdapterProvider, isKnownProvider, providerLabel, providerReportsLimits, providerTag,
} from './providers'

/** One selectable runtime, in the unified shape every surface renders. */
export interface RuntimeRow {
  /** `codex:<account>:` · `claude:<account>:` · `claude::<backend>` · `<provider>::` — the picker's own key scheme. */
  key: string
  /** Short letter tag: M (main), W (work), L (local Ollama), and each adapter provider's
   *  fixed tag from the provider table (C = Codex, G = Grok). */
  tag: string
  name: string
  plan: string
  provider: Provider
  /** Explicit Claude account id; null for runtimes with no account dimension. */
  account: string | null
  codexAccount?: string
  /** "" = the provider's own cloud endpoint, "ollama" = the local box. */
  backend: string
  available: boolean
  reason?: string
  /** Claude accounts only: signed out — the menu offers "Log in" for this row. */
  loginRequired?: boolean
  /** Claude accounts only: ISO time the login ends, set only while that is days away. */
  loginEnds?: string
  /** False when there is no percentage to show: a local backend (it spends no subscription)
   *  or a provider that publishes no limit windows (Grok). `limitsNote` tells them apart. */
  hasQuota: boolean
  /** Set on a `hasQuota:false` row that is NOT a local box: why there is no number
   *  ("limits not reported"). Rendered muted — an unreported limit is not a healthy one. */
  limitsNote?: string
  /** Subscription windows, or null when nothing has been read yet. */
  windows: Record<string, UsageLimitRow> | null
  /** When `windows` was read (unix sec), null if never. */
  ts: number | null
  /** The number may be old: an inactive account or Codex not read recently. Rendered dimmed with
   *  a `*` — never passed off as live. */
  stale: boolean
  /** This slot is signed in to the subscription of the row named here: one plan, one limit. Lists
   *  point at that row instead of repeating its number (`rowStats`). */
  twin?: { key: string; tag: string; name: string }
  /** True for the provider's default account. */
  isGlobalDefault: boolean
  defaultModel?: string
}

/** What the chat on screen publishes so the top pill (which lives outside the chat) can show
 *  and change THAT chat's runtime instead of the global one. */
export interface CurrentChat {
  owner: string
  projectName: string
  chatName: string
  runtimeKey: string
  /** The key an unpinned chat of this project would run on (project pin -> global -> main). */
  inheritedKey: string
  /** True when this chat carries its own pin (account, provider or backend). */
  pinned: boolean
  followsCodexDefault?: boolean
  /** Project-level account pin, if any — unpinned chats here follow it, not the global. */
  projectAccount: string | null
  /** Project-level backend pin: outranks every chat in the project. */
  projectBackend: string
  busy: boolean
  error: string
  pick: (key: string) => void
  followDefault: () => void
}

interface Snapshot {
  usage: UsageLimits | null
  /** Browser clock (unix sec) when `usage` arrived — `usage.now` is frozen between polls. */
  usageAt: number
  providers: AgentProviderInfo[]
  providersLoaded: boolean
  current: CurrentChat | null
}

/** The backend re-reads an inactive account and Codex every 5 minutes while a cockpit polls it. */
const LIMITS_STALE_AFTER_SEC = 900
const USAGE_POLL_MS = 30_000
const PROVIDERS_POLL_MS = 60_000

let snap: Snapshot = { usage: null, usageAt: 0, providers: [], providersLoaded: false, current: null }
const listeners = new Set<() => void>()
let timers: ReturnType<typeof setInterval>[] = []

function emit(next: Partial<Snapshot>) {
  snap = { ...snap, ...next }
  listeners.forEach(l => l())
}

// Ignore a slow poll if a later manager action already requested a fresh snapshot.
let usageRequest = 0
let registryRequest = 0

async function loadUsage() {
  const request = ++usageRequest
  try {
    const usage = await api.usage()
    if (request !== usageRequest) return
    emit({ usage, usageAt: Date.now() / 1000 })
  } catch { /* keep the last good reading */ }
}

/** The server's clock NOW: `usage.now` advanced by the time since it arrived, so countdowns
 *  and "has this window already reset" keep moving between polls and across a failed poll. */
export function serverNow(s: Pick<Snapshot, 'usage' | 'usageAt'>): number {
  const local = Date.now() / 1000
  return s.usage ? s.usage.now + (local - s.usageAt) : local
}

// The registry changes a few times a day, but it is polled every minute. Re-emitting an
// identical payload would hand every subscriber a new array reference — and ChatTab (one per
// open project) re-renders on it. Emit only on a real change.
let providersSig = ''

async function loadProviders() {
  const request = ++registryRequest
  try {
    const res = await api.agentProviders()
    if (request !== registryRequest) return
    const sig = JSON.stringify(res.providers)
    if (sig === providersSig && snap.providersLoaded) return
    providersSig = sig
    emit({ providers: res.providers, providersLoaded: true })
  } catch { if (!snap.providersLoaded) emit({ providersLoaded: true }) }
}

/** Refetch both halves now — call after anything that changes a runtime or the default. */
export function refreshRuntimeStatus() {
  void loadUsage()
  void loadProviders()
}

function onWake() { if (!document.hidden) refreshRuntimeStatus() }

function start() {
  refreshRuntimeStatus()
  timers = [
    setInterval(() => { if (!document.hidden) void loadUsage() }, USAGE_POLL_MS),
    setInterval(() => { if (!document.hidden) void loadProviders() }, PROVIDERS_POLL_MS),
  ]
  window.addEventListener('focus', onWake)
  document.addEventListener('visibilitychange', onWake)
}

function stop() {
  timers.forEach(clearInterval)
  timers = []
  window.removeEventListener('focus', onWake)
  document.removeEventListener('visibilitychange', onWake)
}

function subscribe(l: () => void) {
  listeners.add(l)
  if (listeners.size === 1) start()
  return () => {
    listeners.delete(l)
    if (listeners.size === 0) stop()
  }
}

/** The current snapshot, outside React (tests, event handlers). */
export function getRuntimeSnapshot(): Readonly<Snapshot> {
  return snap
}

/** Everything, re-rendering on every poll — for the small widgets that show percentages. */
export function useRuntimeStatus(): Snapshot {
  return useSyncExternalStore(subscribe, () => snap)
}

/** Only the provider registry: a stable reference until it really changes. ChatTab uses this
 *  so a 30 s usage poll does not re-render every open project's chat. */
export function useRuntimeProviders(): AgentProviderInfo[] {
  return useSyncExternalStore(subscribe, () => snap.providers)
}

/** Removing a subscription or turning one off may change saved chat pins. */
export function useSubscriptionIds(): string {
  return useSyncExternalStore(subscribe, () => snap.providers
    .map(p => `${p.provider}:${(p.accounts ?? []).map(a => a.id).join(',')}`).join(' '))
}

/** Only the globally active account id (a string — equal values never re-render). */
export function useGlobalAccountId(): string {
  return useSyncExternalStore(subscribe, () => globalDefaultAccount(snap.providers, snap.usage))
}

const CURRENT_FIELDS: (keyof CurrentChat)[] = [
  'owner', 'projectName', 'chatName', 'runtimeKey', 'inheritedKey', 'pinned', 'followsCodexDefault', 'projectAccount',
  'projectBackend', 'busy', 'error',
]

// Every visible chat keeps its latest payload here; the pill follows ONE of them. A free-chat
// split shows two chats at once, both active — a single last-writer-wins slot let the pill
// describe (and re-pin!) the pane the operator was not using. The slot now follows the pane
// the operator last touched (claimCurrentChat), and a data update never steals it.
const payloads = new Map<string, CurrentChat>()
let focusOwner: string | null = null

function recomputeCurrent() {
  let cur: CurrentChat | null = focusOwner ? payloads.get(focusOwner) ?? null : null
  if (!cur) {
    // Focus holder gone: fall back to the most recently registered visible chat.
    for (const v of payloads.values()) cur = v
    focusOwner = cur?.owner ?? null
  }
  if (cur !== snap.current) emit({ current: cur })
}

/** A visible ChatTab announces (or refreshes) itself. `pick`/`followDefault` must be stable
 *  (ref-backed): only the data fields are compared, so a new closure alone never emits. */
export function publishCurrentChat(cur: CurrentChat) {
  const prev = payloads.get(cur.owner)
  if (prev && CURRENT_FIELDS.every(f => prev[f] === cur[f])) return
  payloads.set(cur.owner, cur)
  recomputeCurrent()
}

/** The operator touched this chat — the pill follows it from now on. */
export function claimCurrentChat(owner: string) {
  if (!payloads.has(owner) || focusOwner === owner) return
  focusOwner = owner
  recomputeCurrent()
}

/** Withdraw a chat that went hidden or unmounted. */
export function clearCurrentChat(owner: string) {
  if (!payloads.delete(owner)) return
  if (focusOwner === owner) focusOwner = null
  recomputeCurrent()
}

// ─── Tags ────────────────────────────────────────────────────────────────────

/** Tags that never move: every provider with a fixed one in the table (Codex C, Grok G) plus
 *  the local Ollama backend (a backend, not a provider, so it is not in that table). */
const FIXED_TAGS: Record<string, string> = {
  ...Object.fromEntries(
    PROVIDER_IDS.flatMap(id => { const tag = providerTag(id); return tag ? [[id, tag]] : [] }),
  ),
  ollama: 'L',
}

function alnum(s: string): string {
  return s.replace(/[^\p{L}\p{N}]/gu, '')
}

/** Assign short tags: first letter of the account label; fixed tags (C, G, L) never move. A clash
 *  widens the account tags involved to two letters (fixed tags never move), then numbers. */
function assignTags(rows: { key: string; seed: string; fixed: boolean }[]): Record<string, string> {
  const out: Record<string, string> = {}
  const taken = new Set<string>()
  for (const r of rows) if (r.fixed) { out[r.key] = r.seed; taken.add(r.seed) }
  const free = rows.filter(r => !r.fixed)
  const first = (r: { seed: string }) => (alnum(r.seed)[0] || '?').toUpperCase()
  const counts: Record<string, number> = {}
  for (const r of free) counts[first(r)] = (counts[first(r)] || 0) + 1
  for (const r of free) {
    const a = alnum(r.seed)
    let tag = first(r)
    if (counts[tag] > 1 || taken.has(tag)) tag = (a[0] || '?').toUpperCase() + (a[1] || '').toLowerCase()
    let n = 2
    const base = tag
    while (taken.has(tag)) tag = `${base}${n++}`
    out[r.key] = tag
    taken.add(tag)
  }
  return out
}

// ─── Rows ────────────────────────────────────────────────────────────────────

/** Build the unified runtime list from the two halves of the snapshot. */
/** Why a per-token Claude install shows no bar (`/api/usage` → `billing`). */
const BILLING_NOTE: Record<string, string> = {
  api_key: 'API key — billed per token, no plan limits',
  bedrock: 'Amazon Bedrock — billed per token, no plan limits',
  vertex: 'Google Vertex — billed per token, no plan limits',
}

export function buildRuntimeRows(providers: AgentProviderInfo[], usage: UsageLimits | null): RuntimeRow[] {
  const now = usage?.now ?? Date.now() / 1000
  const rows: Omit<RuntimeRow, 'tag'>[] = []
  const seeds: { key: string; seed: string; fixed: boolean }[] = []
  const twinKeys: Record<string, string> = {}   // slot -> the slot that speaks for their shared login
  const perToken = !!usage?.billing && usage.billing !== 'subscription'
  for (const p of providers) {
    const defaultModel = p.models.find(m => m.default)?.value || p.models[0]?.value
    if (p.provider === 'claude') {
      const accounts = p.accounts ?? []
      // Slots on one login: the first that can run speaks for all of them.
      const speaker = (loginOf: string) =>
        accounts.find(o => (o.same_login_as || o.id) === loginOf && o.available && p.available)
      for (const a of accounts) {
        const key = `claude:${a.id}:`
        const spokenBy = speaker(a.same_login_as || a.id)
        const silent = !!spokenBy && spokenBy.id !== a.id
        // Limits: the multi-account block carries every account; a single-account install
        // only has the top-level `limits`, which then belongs to that one account.
        const acctRow = usage?.accounts?.find(r => r.id === a.id)
        // An unnamed active account (server omitted it) on a single-account install is still
        // the one those limits belong to.
        const soleAccount = !usage?.accounts?.length && (!usage?.account || usage.account === a.id)
        // A slot that cannot run shows no copy of the number its login-mate shows.
        const windows = silent && !a.available ? null
          : acctRow ? acctRow.limits : (usage && soleAccount ? usage.limits : null)
        const ts = acctRow ? acctRow.limits_ts : (windows ? now : null)
        rows.push({
          key, name: a.label, plan: (a.plan || '').toUpperCase(), provider: 'claude',
          account: a.id, backend: '', available: p.available && a.available,
          reason: !p.available ? (p.error || 'Claude is not available')
            : a.available ? undefined : (a.reason || 'this subscription cannot run'),
          loginRequired: !!a.login_required,
          ...(!perToken && a.login_ends_soon && a.login_expires_at ? { loginEnds: a.login_expires_at } : {}),
          // An API key / cloud provider bills per token: the plan windows do not apply, and an
          // empty bar would read as "limits not read yet" forever.
          hasQuota: !perToken,
          ...(perToken ? { limitsNote: BILLING_NOTE[usage!.billing!] || 'billed per token, no plan limits' } : {}),
          windows: !perToken && windows && Object.keys(windows).length ? windows : null,
          ts, stale: !a.active && ts != null && now - ts > LIMITS_STALE_AFTER_SEC,
          isGlobalDefault: !!a.active, defaultModel,
        })
        seeds.push({ key, seed: a.label || a.id, fixed: false })
        if (silent && a.available) twinKeys[key] = `claude:${spokenBy.id}:`
      }
      for (const b of p.backends ?? []) {
        if (!b.id) continue
        const key = `claude::${b.id}`
        rows.push({
          key, name: b.label.replace(/\s*\(local\)\s*/i, '') || b.id, plan: 'LOCAL',
          provider: 'claude', account: null, backend: b.id, available: b.available,
          reason: b.available ? undefined : (b.error || `${b.label} is not answering`),
          hasQuota: false, windows: null, ts: null, stale: false, isGlobalDefault: false,
          defaultModel: b.models?.[0]?.value,
        })
        seeds.push({ key, seed: FIXED_TAGS[b.id] || b.id, fixed: !!FIXED_TAGS[b.id] })
      }
    } else {
      const reports = providerReportsLimits(p.provider)
      const slots = p.provider === 'codex' && p.accounts?.length ? p.accounts : [null]
      const tag = FIXED_TAGS[p.provider] || p.provider
      slots.forEach((slot, i) => {
        const key = `${p.provider}:${slot?.id ?? ''}:`
        const label = slot?.label || p.subscription_label
        const base = providerLabel(p.provider)
        const name = label && label !== base ? `${base} · ${label}` : base
        // Join by id, never by position or display name. The two requests can finish
        // on opposite sides of a switch, rename, addition or removal.
        const reading = p.provider !== 'codex' || (slot && !slot.available) ? null
          : slot && usage?.codex_accounts ? usage.codex_accounts.find(a => a.id === slot.id)
          : !slot || (slot.active && (!usage?.codex_account || usage.codex_account === slot.id)) ? usage?.codex : null
        const ts = reading?.ts ?? null
        const twin = slot?.same_login_as
        if (twin && slot.available && p.accounts?.some(a => a.id === twin && a.available)) {
          twinKeys[key] = `${p.provider}:${twin}:`
        }
        const plan = reading?.plan_type || slot?.plan || ((!slot || slot.active) && p.plan_type) || ''
        rows.push({
          key, name, plan: plan.toUpperCase().replace(/^PROLITE$/, 'PRO LITE'),
          provider: p.provider, account: null, codexAccount: slot?.id, backend: '',
          available: p.available && p.enabled && (!slot || slot.available),
          reason: !p.enabled ? `${base} is switched off in this install`
            : slot && !slot.available ? slot.reason || 'Signed out'
            : p.available ? undefined : (p.error || `${base} is not available`),
          hasQuota: reports,
          ...(reports ? {} : { limitsNote: 'limits not reported' }),
          windows: reading?.limits && Object.keys(reading.limits).length ? reading.limits : null,
          ts, stale: ts != null && now - ts > LIMITS_STALE_AFTER_SEC,
          isGlobalDefault: !!slot?.active, defaultModel,
        })
        seeds.push({ key, seed: slots.length > 1 ? `${tag}${i + 1}` : tag, fixed: !!FIXED_TAGS[p.provider] })
      })
    }
  }
  // Two registry entries with one key (a duplicated account id) would render as one React key
  // and share a tag — keep the first.
  const seen = new Set<string>()
  const unique = rows.filter(r => !seen.has(r.key) && !!seen.add(r.key))
  const tags = assignTags(seeds.filter((sd, i) => seeds.findIndex(o => o.key === sd.key) === i))
  return unique.map(r => {
    const twin = unique.find(o => o.key === twinKeys[r.key])
    return { ...r, tag: tags[r.key], ...(twin ? { twin: { key: twin.key, tag: tags[twin.key], name: twin.name } } : {}) }
  })
}

export function runtimeName(row: RuntimeRow): string {
  return row.account && row.provider === 'claude' ? `Claude · ${row.name}` : row.name
}

export function defaultCodexAccount(providers: AgentProviderInfo[]): string {
  return providers.find(p => p.provider === 'codex')?.accounts?.find(a => a.active)?.id ?? ''
}

/** The row to show when the registry does not list the runtime on screen (first paint, a
 *  failed /api/agent-providers, a provider switched off, an account removed). Only the GLOBAL
 *  account's own limits are known without the registry, and they are attached ONLY when that
 *  is the runtime being shown - pinning them on a Codex or local chat would claim a quota that
 *  chat does not spend, the exact drift the pill exists to remove. */
export function fallbackRuntimeRow(key: string, globalKey: string, usage: UsageLimits | null, now: number): RuntimeRow {
  const [provider, account, backend] = key.split(':')
  const own = key === globalKey && !!usage
  const tag = providerTag(provider) ?? (backend === 'ollama' ? 'L'
    : ((account || provider || '?')[0] || '?').toUpperCase())
  // A missing registry entry gets no assumed quota.
  const native = !provider || (isKnownProvider(provider) && !isAdapterProvider(provider))
  const local = backend === 'ollama'
  const hasQuota = !local && providerReportsLimits(provider || DEFAULT_PROVIDER)
  return {
    key, tag, name: native ? account || backend || provider || key : providerLabel(provider), plan: '',
    provider: (provider || DEFAULT_PROVIDER) as RuntimeRow['provider'], account: account || null,
    backend: backend || '', available: own,
    reason: own ? undefined : 'not listed by the server right now',
    hasQuota, ...(!local && !hasQuota ? { limitsNote: 'limits not reported' } : {}),
    windows: own ? usage!.limits : null,
    ts: own ? now : null, stale: false, isGlobalDefault: own,
  }
}

/** The id of the globally active Claude account, from whichever half has it. */
export function globalDefaultAccount(providers: AgentProviderInfo[], usage: UsageLimits | null): string {
  return usage?.account
    || providers.find(p => p.provider === 'claude')?.accounts?.find(a => a.active)?.id
    || 'main'
}

/** THE chain. The runtime a chat actually runs on: Codex resolves chat -> Codex default;
 *  on Claude a project backend pin outranks the chat's (webapp `_resolve_run_backend`), and
 *  the account resolves chat -> project -> global -> main. Every surface that shows or
 *  highlights a chat's runtime must come through here. */
export function effectiveRuntimeKey(
  chat: Pick<Chat, 'provider' | 'account' | 'codex_account' | 'backend'> | null | undefined,
  project: { account?: string | null; backend?: string | null },
  globalAccount: string,
  /** Accounts that cannot run right now. The server treats a PROJECT pin on one of them as
   *  soft and silently runs the global account instead (accounts.resolve), so showing the
   *  project's account there would name a subscription nobody is spending. A CHAT pin is
   *  strict server-side (the turn is refused), so it is still shown as-is. */
  unusable?: ReadonlySet<string>,
  codexDefault = '',
): string {
  const provider = chat?.provider ?? 'claude'
  if (provider === 'codex') return `codex:${chat?.codex_account || codexDefault}:`
  if (provider !== 'claude') return `${provider}::`
  const backend = project.backend || chat?.backend || ''
  if (backend) return `claude::${backend}`
  const projectAccount = project.account && !unusable?.has(project.account) ? project.account : ''
  return `claude:${chat?.account || projectAccount || globalAccount || 'main'}:`
}

/** Ids of Claude accounts the server swaps out of an INHERITED pin (its `accounts.resolve` rule). */
export function unusableAccounts(providers: AgentProviderInfo[]): Set<string> {
  const out = new Set<string>()
  for (const a of providers.find(p => p.provider === 'claude')?.accounts ?? []) {
    // `falls_back` is the server's own swap rule (accounts.resolve); a signed-out account is
    // greyed in the menu but NOT swapped, so it must not leave this set's caller guessing.
    if (a.falls_back ?? !a.available) out.add(a.id)
  }
  return out
}

/** What an unpinned chat of this project inherits (no chat-level pin at all). */
export function inheritedRuntimeKey(
  project: { account?: string | null; backend?: string | null },
  globalAccount: string,
  unusable?: ReadonlySet<string>,
): string {
  return effectiveRuntimeKey(null, project, globalAccount, unusable)
}

/** Does this chat carry its own pin (anything that stops it from following the default)? */
export function chatIsPinned(chat: Pick<Chat, 'provider' | 'account' | 'backend'> | null | undefined): boolean {
  if (!chat) return false
  return !!chat.account || (chat.provider ?? 'claude') !== 'claude' || !!chat.backend
}

// ─── Lead window ─────────────────────────────────────────────────────────────

/** The pill's window: the SHORTEST window the plan actually has — the operator reads the pill
 *  as "how much of this window is gone and when does it roll over" (decision 2026-09-22).
 *  Plans differ: Pro/Max have a 5-hour + a weekly window, Ultra (Max 20x renamed 2026-10-30)
 *  has only the weekly one, a future plan may report a kind this build has never seen. So no
 *  key is assumed: every window says what it gates (`scope`, from the server or inferred from
 *  the key) and how long it lasts (`period`). Mirrors webapp.py `_lead_plan_window`.
 *  Codex names its pair `primary` (short) / `secondary` (weekly); a plan may have only one. */

const KNOWN_PERIOD: Record<string, number> = { five_hour: 5 * 3600, seven_day: 7 * 86400 }

/** plan | model | credits — the server's tag first, else inferred from the key. */
export function windowScope(key: string, d: UsageLimitRow | undefined): 'plan' | 'model' | 'credits' {
  if (d?.scope) return d.scope
  if (key === 'overage' || key === 'seven_day_overage_included') return 'credits'
  if (key in KNOWN_PERIOD) return 'plan'
  return key.startsWith('seven_day_') ? 'model' : 'plan'
}

function windowPeriod(key: string, d: UsageLimitRow): number {
  if (d.period && d.period > 0) return d.period
  return KNOWN_PERIOD[key] ?? (key.startsWith('seven_day_') ? 7 * 86400 : Infinity)
}

export interface Lead { key: string; d: UsageLimitRow }

/** The Claude plan window that matters now: a spent one first (the one that resets LAST —
 *  the account stays cut off until then), else the shortest window the plan has, even if
 *  its reset already passed (it rolled over; the caller decides what a past reset means).
 *  Per-model buckets and credits never lead. */
export function leadPlanWindow(windows: Record<string, UsageLimitRow> | null | undefined, now: number): Lead | null {
  if (!windows) return null
  const plan = Object.entries(windows)
    .filter(([k, d]) => d && windowScope(k, d) === 'plan')
    .map(([key, d]) => ({ key, d }))
  if (!plan.length) return null
  const spent = plan.filter(w => w.d.status === 'rejected' && !(w.d.resets_at != null && w.d.resets_at <= now))
  if (spent.length) {
    return spent.reduce((a, b) => ((b.d.resets_at ?? Infinity) > (a.d.resets_at ?? Infinity) ? b : a))
  }
  return plan.reduce((a, b) => {
    const pa = windowPeriod(a.key, a.d), pb = windowPeriod(b.key, b.d)
    if (pb !== pa) return pb < pa ? b : a
    return (b.d.resets_at ?? Infinity) < (a.d.resets_at ?? Infinity) ? b : a
  })
}

/** Windows whose rejection actually blocks a Codex turn. Not Codex `credits` (the prepaid
 *  wallet, reported "rejected" whenever it is empty, also on a healthy subscription). */
const BLOCKING_KEYS: Record<string, string[]> = {
  codex: ['primary', 'secondary'],
}

/** Display order of a runtime's windows in the breakdown: the lead windows first. */
export function windowKeys(row: RuntimeRow): string[] {
  if (!row.windows) return []
  const known = row.provider === 'claude'
    ? ['five_hour', 'seven_day', 'seven_day_opus', 'seven_day_sonnet', 'overage']
    : BLOCKING_KEYS[row.provider] || []
  const rest = Object.keys(row.windows).filter(k => !known.includes(k)).sort()
  return [...known, ...rest].filter(k => row.windows![k])
}

/** What the pill shows: the plan's short window — unless another window has actually cut the
 *  runtime off, which then leads (a green "3%" on a subscription whose weekly limit is spent
 *  would be the lie this pill exists to prevent). A window whose reset has passed has rolled
 *  over and says nothing about now. */
export function leadWindow(row: RuntimeRow, now: number): Lead | null {
  // No quota = no lead, whatever `windows` holds: a row the server says has no limits must
  // never grow a bar from a stray payload (spec-094: unknown is never green).
  if (!row.hasQuota || !row.windows) return null
  const live = (k: string) => {
    const d = row.windows![k]
    return d && !(d.resets_at != null && d.resets_at <= now) ? d : null
  }
  if (row.provider === 'claude') {
    const lead = leadPlanWindow(row.windows, now)
    return lead && live(lead.key) ? lead : null
  }
  for (const k of BLOCKING_KEYS[row.provider] || []) {
    const d = live(k)
    if (d && d.status === 'rejected') return { key: k, d }
  }
  const key = (BLOCKING_KEYS[row.provider] || []).find(k => row.windows![k])
  const d = key ? live(key) : null
  return key && d ? { key, d } : null
}
