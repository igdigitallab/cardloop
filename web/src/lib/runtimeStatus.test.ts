// spec-093 — unit tests for the runtime store's pure logic (web/src/lib/runtimeStatus.ts):
// tag assignment, THE account chain, and which window the pill leads with.
//
// Same harness as src/tabs/quickKeys.test.ts: Node's built-in runner, no new dependency.
// The module imports React and the api client, so it is bundled first (esbuild ships with
// vite) rather than compiled file-by-file:
//
//   cd web
//   npx esbuild src/lib/runtimeStatus.test.ts --bundle --platform=node --format=cjs \
//     --outfile=/tmp/runtime-status-test/runtimeStatus.test.cjs --log-level=warning
//   node --test /tmp/runtime-status-test/
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  buildRuntimeRows, effectiveRuntimeKey, fallbackRuntimeRow, inheritedRuntimeKey, chatIsPinned, leadWindow, leadPlanWindow,
  globalDefaultAccount, unusableAccounts, publishCurrentChat, claimCurrentChat, clearCurrentChat,
  getRuntimeSnapshot, serverNow, windowKeys, type CurrentChat,
} from './runtimeStatus'
import { runtimeStats, rowStats } from '../components/RuntimeTag'
import type { AgentProviderInfo } from '../types'
import type { UsageLimits, UsageLimitRow } from '../api'

const NOW = 1_790_000_000

function win(utilization: number, resetsIn = 3600, status = 'allowed'): UsageLimitRow {
  return { status, resets_at: NOW + resetsIn, utilization, ts: NOW }
}

function claude(accounts: { id: string; label: string; active?: boolean; available?: boolean; same_login_as?: string }[],
  backends: { id: string; label: string; available: boolean }[] = []): AgentProviderInfo {
  return {
    provider: 'claude', enabled: true, available: true, authenticated: true,
    models: [{ value: 'opus', label: 'Opus', default: true } as never],
    reasoning_levels: [], capabilities: {},
    accounts: accounts.map(a => ({ id: a.id, label: a.label, active: !!a.active,
      available: a.available ?? true, same_login_as: a.same_login_as })),
    backends: [{ id: '', label: 'Claude subscription', available: true, models: [] },
      ...backends.map(b => ({ ...b, models: [{ value: 'qwen', label: 'qwen' }] }))],
  }
}

const CODEX: AgentProviderInfo = {
  provider: 'codex', enabled: true, available: true, authenticated: true,
  models: [{ value: 'gpt', label: 'gpt' } as never], reasoning_levels: [], capabilities: {},
  accounts: [], backends: [],
}

const LIVE = [
  claude([{ id: 'main', label: 'Main', active: true }, { id: 'work', label: 'work' }],
    [{ id: 'ollama', label: 'Ollama (local)', available: false }]),
  CODEX,
]

test('tags: main=M, work=W, Codex=C, local Ollama=L', () => {
  const rows = buildRuntimeRows(LIVE, null)
  assert.deepEqual(rows.map(r => [r.key, r.tag]), [
    ['claude:main:', 'M'], ['claude:work:', 'W'], ['claude::ollama', 'L'], ['codex::', 'C'],
  ])
})

test('tags: an account clashing with a fixed tag widens; the fixed tag never moves', () => {
  const rows = buildRuntimeRows([claude([{ id: 'main', label: 'Main' }, { id: 'c2', label: 'client' }]), CODEX], null)
  const tag = (k: string) => rows.find(r => r.key === k)!.tag
  assert.equal(tag('codex::'), 'C')
  assert.equal(tag('claude:c2:'), 'Cl')
  assert.equal(tag('claude:main:'), 'M')
})

test('tags: two accounts with the same initial never share a tag', () => {
  const rows = buildRuntimeRows([claude([{ id: 'a', label: 'Main' }, { id: 'b', label: 'Max' }])], null)
  const tags = rows.map(r => r.tag)
  assert.equal(new Set(tags).size, tags.length)
})

test('chain: an unpinned chat follows the GLOBAL account, not a hardcoded main', () => {
  assert.equal(effectiveRuntimeKey({ provider: 'claude' }, {}, 'work'), 'claude:work:')
  assert.equal(inheritedRuntimeKey({}, 'work'), 'claude:work:')
})

test('chain: project pin outranks global; chat pin outranks project', () => {
  assert.equal(effectiveRuntimeKey({ provider: 'claude' }, { account: 'work' }, 'main'), 'claude:work:')
  assert.equal(effectiveRuntimeKey({ provider: 'claude', account: 'main' }, { account: 'work' }, 'work'), 'claude:main:')
})

test('chain: Codex is its own runtime; a project backend pin wins over the chat on Claude', () => {
  assert.equal(effectiveRuntimeKey({ provider: 'codex', account: 'main' }, {}, 'main'), 'codex::')
  assert.equal(effectiveRuntimeKey({ provider: 'claude', account: 'main' }, { backend: 'ollama' }, 'main'), 'claude::ollama')
  assert.equal(effectiveRuntimeKey({ provider: 'claude', backend: 'ollama' }, {}, 'main'), 'claude::ollama')
})

test('pinned: any own account/provider/backend is a pin; nothing is not', () => {
  assert.equal(chatIsPinned({ provider: 'claude' }), false)
  assert.equal(chatIsPinned({ provider: 'claude', account: null, backend: '' }), false)
  assert.equal(chatIsPinned({ provider: 'claude', account: 'main' }), true)
  assert.equal(chatIsPinned({ provider: 'codex' }), true)
  assert.equal(chatIsPinned({ provider: 'claude', backend: 'ollama' }), true)
})

function mainRow(limits: Record<string, UsageLimitRow>) {
  return buildRuntimeRows([claude([{ id: 'main', label: 'Main', active: true }])], {
    limits, now: NOW, account: 'main', accounts: null,
  })[0]
}

test('pill: always the 5-hour window — even when the weekly is higher', () => {
  assert.equal(leadWindow(mainRow({ five_hour: win(0.03), seven_day: win(0.18, 500_000) }), NOW)?.key, 'five_hour')
  assert.equal(leadWindow(mainRow({ five_hour: win(0.18), seven_day_fable: win(0.99, 500_000) }), NOW)?.key, 'five_hour')
})

test('pill: a SPENT weekly limit overrides the 5-hour window (the runtime is cut off)', () => {
  const row = mainRow({ five_hour: win(0.03), seven_day: win(1.0, 500_000, 'rejected') })
  assert.equal(leadWindow(row, NOW)?.key, 'seven_day')
  assert.equal(runtimeStats(row, NOW).cls, 'usage-red')
  // A spent per-model bucket does not — it only bites when that model runs.
  assert.equal(leadWindow(mainRow({ five_hour: win(0.03), seven_day_fable: win(1.0, 500_000, 'rejected') }), NOW)?.key, 'five_hour')
})

test('pill: a 5-hour window that already reset says nothing about now — no number', () => {
  const row = mainRow({ five_hour: win(0.99, -10), seven_day: win(0.2, 500_000) })
  assert.equal(leadWindow(row, NOW), null)
  assert.equal(runtimeStats(row, NOW).pct, '—')
})

test('pill: an account with NO 5-hour window at all leads with the weekly one', () => {
  // Max 20x became Ultra on 2026-10-30 and verified accounts lost the 5-hour limit: the usage
  // API answers `five_hour: null` and the inference headers carry only the weekly window.
  const row = mainRow({ seven_day: win(0.16, 500_000), seven_day_fable: win(0.99, 500_000) })
  assert.equal(leadWindow(row, NOW)?.key, 'seven_day')
  assert.equal(runtimeStats(row, NOW).pct, '16%')
  // Only a MISSING short window falls back — a present one that has reset still says nothing.
  assert.equal(leadWindow(mainRow({ five_hour: win(0.5, -10), seven_day: win(0.16, 500_000) }), NOW), null)
  // A per-model bucket never stands in for the plan's own windows.
  assert.equal(leadWindow(mainRow({ seven_day_fable: win(0.4, 500_000) }), NOW), null)
})

test('pill: a plan window this build has never heard of is used, by its period', () => {
  const daily: UsageLimitRow = { ...win(0.3, 20_000), scope: 'plan', period: 86400, label: 'Daily all' }
  const monthly: UsageLimitRow = { ...win(0.7, 900_000), scope: 'plan', period: 30 * 86400, label: 'Monthly all' }
  assert.equal(leadWindow(mainRow({ seven_day: win(0.16, 500_000), daily_all: daily }), NOW)?.key, 'daily_all')
  assert.equal(leadWindow(mainRow({ monthly_all: monthly }), NOW)?.key, 'monthly_all')
  assert.equal(leadWindow(mainRow({ five_hour: win(0.1), monthly_all: monthly }), NOW)?.key, 'five_hour')
  // The server's own tag wins over the key: a model-scoped bucket never leads.
  assert.equal(leadWindow(mainRow({ odd_bucket: { ...win(0.9, 500_000), scope: 'model' } }), NOW), null)
})

test('pill: a spent plan window leads — the one that resets LAST keeps the account cut off', () => {
  const row = mainRow({
    five_hour: win(1.0, 3000, 'rejected'),
    seven_day: win(1.0, 400_000, 'rejected'),
  })
  assert.equal(leadWindow(row, NOW)?.key, 'seven_day')
})

test('billing: an API-key install shows no bar and says why', () => {
  const rows = buildRuntimeRows([claude([{ id: 'main', label: 'Main', active: true }])], {
    limits: {}, now: NOW, account: 'main', accounts: null, billing: 'api_key',
  })
  assert.equal(rows[0].hasQuota, false)
  const s = runtimeStats(rows[0], NOW)
  assert.equal(s.pct, '—')
  assert.match(s.title, /API key/)
})

test('reset target: the same window the pill leads with, for any plan', () => {
  assert.equal(leadPlanWindow({ five_hour: win(0.5), seven_day: win(0.2, 500_000) }, NOW)?.key, 'five_hour')
  assert.equal(leadPlanWindow({ seven_day: win(0.2, 500_000) }, NOW)?.key, 'seven_day')
  assert.equal(leadPlanWindow({}, NOW), null)
})

test('limits: multi-account block feeds each row; an aged inactive reading is stale', () => {
  const usage: UsageLimits = {
    limits: { five_hour: win(0.22) }, now: NOW, account: 'main',
    accounts: [
      { id: 'main', label: 'Main', is_main: true, active: true, ok: true, reason: '', email: '',
        plan: 'max', shared_ok: true, shared_broken: [], limits: { five_hour: win(0.22) }, limits_ts: NOW - 30 },
      { id: 'work', label: 'work', is_main: false, active: false, ok: true, reason: '', email: '',
        plan: 'team', shared_ok: true, shared_broken: [], limits: { five_hour: win(0.98) }, limits_ts: NOW - 2000 },
    ],
  }
  const rows = buildRuntimeRows(LIVE, usage)
  const main = rows.find(r => r.key === 'claude:main:')!
  const work = rows.find(r => r.key === 'claude:work:')!
  assert.equal(main.windows?.five_hour.utilization, 0.22)
  assert.equal(main.stale, false)
  assert.equal(work.windows?.five_hour.utilization, 0.98)
  assert.equal(work.stale, true)
  assert.equal(rows.find(r => r.key === 'claude::ollama')!.hasQuota, false)
})

test('global default: usage wins, registry next, main last', () => {
  assert.equal(globalDefaultAccount(LIVE, { limits: {}, now: NOW, account: 'work' }), 'work')
  assert.equal(globalDefaultAccount(LIVE, null), 'main')
  assert.equal(globalDefaultAccount([], null), 'main')
})

test('chain: a project pinned to a logged-out account shows the global one (server degrades)', () => {
  const providers = [claude([{ id: 'main', label: 'Main', active: true },
    { id: 'work', label: 'work', available: false }])]
  const bad = unusableAccounts(providers)
  assert.deepEqual([...bad], ['work'])
  assert.equal(effectiveRuntimeKey({ provider: 'claude' }, { account: 'work' }, 'main', bad), 'claude:main:')
  assert.equal(inheritedRuntimeKey({ account: 'work' }, 'main', bad), 'claude:main:')
  // A CHAT pin is strict server-side (the turn is refused) — it is shown as-is, not masked.
  assert.equal(effectiveRuntimeKey({ provider: 'claude', account: 'work' }, {}, 'main', bad), 'claude:work:')
})

test('stats: an empty Codex WALLET never leads — it is reported "rejected" on healthy plans too', () => {
  const rows = buildRuntimeRows([CODEX], {
    limits: {}, now: NOW, account: 'main',
    codex: { ts: NOW - 60, plan_type: 'plus', limit_name: null, limits: {
      primary: win(0.4), credits: { status: 'rejected', resets_at: null, utilization: null, ts: NOW },
    } },
  })
  assert.equal(leadWindow(rows[0], NOW)?.key, 'primary')
  const s = runtimeStats(rows[0], NOW)
  assert.equal(s.pct, '40%')
  assert.equal(s.cls, 'usage-green')
  // …but a rate-limited primary window (the real block) does lead, red.
  const blocked = buildRuntimeRows([CODEX], {
    limits: {}, now: NOW, account: 'main',
    codex: { ts: NOW - 60, plan_type: 'plus', limit_name: null, limits: {
      primary: win(1.0, 600, 'rejected'), secondary: win(0.2, 90_000) } },
  })
  assert.equal(runtimeStats(blocked[0], NOW).cls, 'usage-red')
})

test('limits: a single-account install with an unnamed active account keeps its numbers', () => {
  const [row] = buildRuntimeRows([claude([{ id: 'main', label: 'Main', active: true }])], {
    limits: { five_hour: win(0.33) }, now: NOW, accounts: null,
  })
  assert.equal(row.windows?.five_hour.utilization, 0.33)
})

test('reason: a row disabled by its PROVIDER says so (not "needs a login")', () => {
  const off = { ...CODEX, enabled: false }
  assert.match(buildRuntimeRows([off], null)[0].reason || '', /switched off/)
  const down = { ...claude([{ id: 'main', label: 'Main', active: true }]), available: false, error: 'CLI missing' }
  assert.equal(buildRuntimeRows([down], null)[0].reason, 'CLI missing')
})

test('rows: a duplicated key renders once with one tag', () => {
  const rows = buildRuntimeRows([claude([{ id: 'main', label: 'Main' }, { id: 'main', label: 'Main' }])], null)
  assert.equal(rows.length, 1)
  assert.equal(rows[0].tag, 'M')
})

test('stats: allowed_warning is yellow; a stale reading is dimmed with a star', () => {
  const [row] = buildRuntimeRows([claude([{ id: 'main', label: 'Main', active: true }])], {
    limits: { five_hour: win(0.3, 3600, 'allowed_warning') }, now: NOW, account: 'main', accounts: null,
  })
  assert.equal(runtimeStats(row, NOW).cls, 'usage-yellow')
  const s = runtimeStats({ ...row, stale: true }, NOW)
  assert.equal(s.pct, '30%*')
  assert.equal(s.cls, 'usage-dim')
  assert.equal(runtimeStats(row, NOW).reset, '1h 0m')
  assert.equal(runtimeStats(row, NOW, true).reset, '1h')
})

test('stats: a local backend has no quota — "local" / "off", never a percentage', () => {
  const rows = buildRuntimeRows(LIVE, null)
  const l = rows.find(r => r.key === 'claude::ollama')!
  assert.equal(runtimeStats(l, NOW).pct, 'off')
  assert.equal(runtimeStats({ ...l, available: true }, NOW).pct, 'local')
})

function cur(owner: string, runtimeKey: string): CurrentChat {
  return { owner, projectName: owner, chatName: 'Main', runtimeKey, inheritedKey: 'claude:main:',
    pinned: false, projectAccount: null, projectBackend: '', busy: false, error: '',
    pick: () => {}, followDefault: () => {} }
}

test('split: the pill follows the pane last TOUCHED, and a data update never steals it', () => {
  const owner = () => getRuntimeSnapshot().current?.owner ?? null
  const seen: (string | null)[] = []
  publishCurrentChat(cur('left', 'claude:main:'));                    seen.push(owner())
  publishCurrentChat(cur('right', 'codex::'));                        seen.push(owner()) // mounted 2nd
  publishCurrentChat({ ...cur('right', 'codex::'), busy: true });     seen.push(owner()) // streams
  claimCurrentChat('right');                                          seen.push(owner()) // clicked in
  publishCurrentChat(cur('left', 'claude:work:'));                    seen.push(owner()) // left updates
  assert.equal(getRuntimeSnapshot().current?.runtimeKey, 'codex::')
  clearCurrentChat('right');                                          seen.push(owner()) // right closed
  assert.equal(getRuntimeSnapshot().current?.runtimeKey, 'claude:work:', 'fallback shows the latest data')
  clearCurrentChat('left');                                           seen.push(owner())
  assert.deepEqual(seen, ['left', 'left', 'left', 'right', 'right', 'left', null])
})

test('publish: an identical payload with a new closure does not replace the slot', () => {
  const a = cur('solo', 'claude:main:')
  publishCurrentChat(a)
  const before = getRuntimeSnapshot().current
  publishCurrentChat({ ...a, pick: () => {}, followDefault: () => {} })
  assert.equal(getRuntimeSnapshot().current, before)
  clearCurrentChat('solo')
  assert.equal(getRuntimeSnapshot().current, null)
})

test('clock: serverNow advances the frozen server time by local elapsed time', () => {
  const realNow = Date.now
  try {
    Date.now = () => 1_000_000 * 1000
    const t = serverNow({ usage: { limits: {}, now: 5000, account: 'main' }, usageAt: 1_000_000 - 90 })
    assert.equal(Math.round(t), 5090)
  } finally {
    Date.now = realNow
  }
})

// ─── spec-095: Grok as the third runtime ─────────────────────────────────────

const GROK: AgentProviderInfo = {
  provider: 'grok', enabled: true, available: true, authenticated: true,
  models: [{ value: 'grok-build', label: 'Grok Build', default: true } as never],
  reasoning_levels: [], capabilities: {}, accounts: [], backends: [],
}

const WITH_GROK = [...LIVE, GROK]

test('grok: tag G, no account, its own runtime key; Codex keeps C', () => {
  const rows = buildRuntimeRows(WITH_GROK, null)
  const g = rows.find(r => r.key === 'grok::')!
  assert.equal(g.tag, 'G')
  assert.equal(g.name, 'Grok')
  assert.equal(g.provider, 'grok')
  assert.equal(g.account, null)
  assert.equal(g.backend, '')
  assert.equal(g.defaultModel, 'grok-build')
  assert.equal(rows.find(r => r.key === 'codex::')!.tag, 'C')
})

test('grok: the fixed tag never moves - an account that wants G widens instead', () => {
  const rows = buildRuntimeRows([claude([{ id: 'main', label: 'Main' }, { id: 'gam', label: 'Gamma' }]), GROK], null)
  assert.equal(rows.find(r => r.key === 'grok::')!.tag, 'G')
  assert.equal(rows.find(r => r.key === 'claude:gam:')!.tag, 'Ga')
})

test('grok: NO quota - muted "limits not reported", never a number, never green', () => {
  // Even with a live Codex block in the payload the Grok row must not borrow a window.
  const usage: UsageLimits = {
    limits: { five_hour: win(0.1) }, now: NOW, account: 'main',
    codex: { ts: NOW - 5, plan_type: 'plus', limit_name: null, limits: { primary: win(0.2) } },
  }
  const g = buildRuntimeRows(WITH_GROK, usage).find(r => r.key === 'grok::')!
  assert.equal(g.hasQuota, false)
  assert.equal(g.windows, null)
  assert.equal(g.limitsNote, 'limits not reported')
  assert.equal(g.stale, false)
  const s = runtimeStats(g, NOW)
  assert.equal(s.pct, '—')
  assert.equal(s.cls, 'usage-dim')
  assert.equal(s.reset, '')
  assert.match(s.title, /Grok · limits not reported/)
  assert.doesNotMatch(s.title, /local model|spends no subscription/)
  assert.equal(leadWindow(g, NOW), null)
  assert.deepEqual(windowKeys(g), [])
})

test('grok: a row with no quota never leads, even if a stray payload put windows on it', () => {
  const g = buildRuntimeRows(WITH_GROK, null).find(r => r.key === 'grok::')!
  const forged = { ...g, windows: { primary: win(0.1), five_hour: win(0.1) } }
  assert.equal(leadWindow(forged, NOW), null)
  const s = runtimeStats(forged, NOW)
  assert.equal(s.pct, '—')
  assert.equal(s.cls, 'usage-dim')
})

test('grok: a local Ollama backend is still "local" (no quota, but NOT "limits not reported")', () => {
  const l = buildRuntimeRows(LIVE, null).find(r => r.key === 'claude::ollama')!
  assert.equal(l.hasQuota, false)
  assert.equal(l.limitsNote, undefined)
  assert.equal(runtimeStats({ ...l, available: true }, NOW).pct, 'local')
})

test('grok: unavailable reads "off" with the registry\'s own reason; switched-off names itself', () => {
  const down = { ...GROK, available: false, error: 'grok login expired' }
  const g = buildRuntimeRows([down], null)[0]
  assert.equal(g.available, false)
  assert.equal(g.reason, 'grok login expired')
  assert.equal(runtimeStats(g, NOW).pct, 'off')
  assert.match(runtimeStats(g, NOW).title, /grok login expired/)
  const off = buildRuntimeRows([{ ...GROK, enabled: false }], null)[0]
  assert.match(off.reason || '', /Grok is switched off/)
  assert.equal(off.available, false)
})

test('grok: a plan type the registry reports is shown upper-cased', () => {
  const g = buildRuntimeRows([{ ...GROK, plan_type: 'supergrok' }], null)[0]
  assert.equal(g.plan, 'SUPERGROK')
})

test('chain: a Grok chat is its own runtime whatever account it carries; and it is a pin', () => {
  assert.equal(effectiveRuntimeKey({ provider: 'grok' }, {}, 'main'), 'grok::')
  assert.equal(effectiveRuntimeKey({ provider: 'grok', account: 'work' }, { account: 'main' }, 'main'), 'grok::')
  assert.equal(chatIsPinned({ provider: 'grok' }), true)
  // the row the key points at exists in the unified list
  assert.ok(buildRuntimeRows(WITH_GROK, null).some(r => r.key === effectiveRuntimeKey({ provider: 'grok' }, {}, 'main')))
})

test('unknown provider: a muted row under its own id - never green, never mislabelled Claude', () => {
  const mystery = { ...GROK, provider: 'gemini' as never, models: [] }
  const r = buildRuntimeRows([mystery], null)[0]
  assert.equal(r.name, 'gemini')
  assert.equal(r.hasQuota, false)
  assert.equal(runtimeStats(r, NOW).cls, 'usage-dim')
  assert.equal(r.key, 'gemini::')
})

test('codex still reports windows: only providers that publish them get a quota', () => {
  const [c] = buildRuntimeRows([CODEX], {
    limits: {}, now: NOW, account: 'main',
    codex: { ts: NOW - 60, plan_type: 'plus', limit_name: null, limits: { primary: win(0.4) } },
  })
  assert.equal(c.hasQuota, true)
  assert.equal(c.limitsNote, undefined)
  assert.equal(c.plan, 'PLUS')
  assert.equal(leadWindow(c, NOW)?.key, 'primary')
})

test('fallback row (registry does not list the runtime): Grok stays muted, named from the table', () => {
  const usage: UsageLimits = { limits: { five_hour: win(0.5) }, now: NOW, account: 'main' }
  const g = fallbackRuntimeRow('grok::', 'claude:main:', usage, NOW)
  assert.equal(g.tag, 'G')
  assert.equal(g.name, 'Grok')
  assert.equal(g.hasQuota, false)
  assert.equal(g.windows, null)
  assert.equal(g.limitsNote, 'limits not reported')
  assert.equal(g.available, false)
  assert.equal(runtimeStats(g, NOW).cls, 'usage-dim')
  // an unknown provider is just as muted and shows its raw id
  const u = fallbackRuntimeRow('gemini::', 'claude:main:', usage, NOW)
  assert.equal(u.name, 'gemini')
  assert.equal(u.hasQuota, false)
  assert.equal(u.windows, null)
})

test('fallback row: only the global Claude account inherits the global limits; Codex and local do not', () => {
  const usage: UsageLimits = { limits: { five_hour: win(0.5) }, now: NOW, account: 'main' }
  const own = fallbackRuntimeRow('claude:main:', 'claude:main:', usage, NOW)
  assert.equal(own.windows?.five_hour.utilization, 0.5)
  assert.equal(own.hasQuota, true)
  assert.equal(own.name, 'main')
  assert.equal(own.available, true)
  const other = fallbackRuntimeRow('claude:work:', 'claude:main:', usage, NOW)
  assert.equal(other.windows, null)
  assert.equal(other.available, false)
  const codex = fallbackRuntimeRow('codex::', 'claude:main:', usage, NOW)
  assert.equal(codex.tag, 'C')
  assert.equal(codex.name, 'Codex')
  assert.equal(codex.hasQuota, true)
  assert.equal(codex.limitsNote, undefined)
  assert.equal(codex.windows, null)
  const local = fallbackRuntimeRow('claude::ollama', 'claude:main:', usage, NOW)
  assert.equal(local.tag, 'L')
  assert.equal(local.hasQuota, false)
  assert.equal(local.limitsNote, undefined)
})

test('pill: a row with no quota never leads - even a Claude-keyed local row with stray windows', () => {
  // Claude has a lead-window rule (five_hour); a LOCAL backend row is provider "claude" with
  // hasQuota:false. Only the no-quota guard stops a stray payload from growing a bar on it.
  const l = buildRuntimeRows(LIVE, null).find(r => r.key === 'claude::ollama')!
  assert.equal(l.hasQuota, false)
  assert.equal(leadWindow({ ...l, windows: { five_hour: win(0.2) } }, NOW), null)
  // …while the same windows on a row that HAS a quota do lead
  assert.equal(leadWindow({ ...l, hasQuota: true, windows: { five_hour: win(0.2) } }, NOW)?.key, 'five_hour')
})

test('fallback row: an unknown provider has no account dimension - it is named by its own id', () => {
  const u = fallbackRuntimeRow('gemini:acct:', 'claude:main:', null, NOW)
  assert.equal(u.name, 'gemini')
  assert.equal(u.provider, 'gemini')
})

// ── Two slots on one login (2026-12-27) ─────────────────────────────────────
// The work slot had been signed in with the personal account: two rows, two tokens, one
// subscription. The menu showed "83%" twice, and nothing said the second plan was not in use.

const TWINS = [claude([
  { id: 'main', label: 'Main' }, { id: 'work', label: 'work', active: true, same_login_as: 'main' },
]), CODEX]

const TWIN_USAGE: UsageLimits = {
  limits: { seven_day: win(0.83, 100_000) }, now: NOW, account: 'work',
  accounts: ['main', 'work'].map(id => ({
    id, label: id, is_main: id === 'main', active: id === 'work', ok: true, reason: '', email: '', plan: 'max',
    shared_ok: true, shared_broken: [], limits: { seven_day: win(0.83, 100_000) }, limits_ts: NOW - 30,
  })),
}

test('twin: in a list the second slot points at the first instead of repeating its number', () => {
  const rows = buildRuntimeRows(TWINS, TWIN_USAGE)
  const work = rows.find(r => r.key === 'claude:work:')!
  assert.deepEqual(work.twin, { key: 'claude:main:', tag: 'M', name: 'Main' })
  assert.equal(rows.find(r => r.key === 'claude:main:')!.twin, undefined)
  const s = rowStats(work, NOW)
  assert.equal(s.pct, '= M')
  assert.equal(s.reset, '')
  assert.equal(s.cls, 'usage-yellow')
  assert.match(s.title, /same Claude account as Main/)
})

test('twin: the pill of a chat that runs on that slot still shows what is spent', () => {
  const work = buildRuntimeRows(TWINS, TWIN_USAGE).find(r => r.key === 'claude:work:')!
  assert.equal(runtimeStats(work, NOW).pct, '83%')
})

test('twin: a signed-out slot reads as signed out, not as a twin', () => {
  const rows = buildRuntimeRows([claude([
    { id: 'main', label: 'Main', active: true },
    { id: 'work', label: 'work', available: false, same_login_as: 'main' }])], null)
  assert.equal(rows.find(r => r.key === 'claude:work:')!.twin, undefined)
})

test('twin: a slot keeps its own number while the one it points at is signed out', () => {
  const rows = buildRuntimeRows([claude([
    { id: 'main', label: 'Main', available: false },
    { id: 'work', label: 'work', active: true, same_login_as: 'main' }])], TWIN_USAGE)
  const work = rows.find(r => r.key === 'claude:work:')!
  assert.equal(work.twin, undefined)
  assert.equal(rowStats(work, NOW).pct, '83%')
  // …and it is the only row with that number: one subscription, one 83 %.
  assert.equal(rows.find(r => r.key === 'claude:main:')!.windows, null)
})

test('twin: with the first slot signed out, the others point at the first one that works', () => {
  const rows = buildRuntimeRows([claude([
    { id: 'main', label: 'Main', available: false },
    { id: 'alpha', label: 'alpha', active: true, same_login_as: 'main' },
    { id: 'beta', label: 'beta', same_login_as: 'main' }])], null)
  assert.equal(rows.find(r => r.key === 'claude:alpha:')!.twin, undefined)
  assert.equal(rows.find(r => r.key === 'claude:beta:')!.twin?.name, 'alpha')
})

test('twin: a pointer at a slot the registry does not list is ignored', () => {
  const rows = buildRuntimeRows([claude([{ id: 'work', label: 'work', active: true, same_login_as: 'gone' }])], null)
  assert.equal(rows[0].twin, undefined)
})

// ── Codex limits are read on request, not only during a turn ────────────────

test('codex: both windows have a number; a reading older than 15 minutes is dimmed', () => {
  const usage = (age: number): UsageLimits => ({
    limits: {}, now: NOW, account: 'main',
    codex: { ts: NOW - age, plan_type: 'team', limit_name: null, limits: {
      primary: { ...win(0, 18_000), label: '5-hour window' }, secondary: { ...win(0.16, 500_000), label: 'Week' } } },
  })
  const fresh = buildRuntimeRows([CODEX], usage(60))[0]
  assert.equal(runtimeStats(fresh, NOW).pct, '0%')
  assert.equal(runtimeStats(fresh, NOW).cls, 'usage-green')
  assert.deepEqual(windowKeys(fresh), ['primary', 'secondary'])
  assert.equal(runtimeStats(buildRuntimeRows([CODEX], usage(1000))[0], NOW).pct, '0%*')
})

test('codex: a plan with only a weekly window leads with it', () => {
  const row = buildRuntimeRows([CODEX], { limits: {}, now: NOW, account: 'main',
    codex: { ts: NOW - 60, plan_type: 'pro', limit_name: null, limits: { secondary: win(0.16, 500_000) } } })[0]
  assert.equal(runtimeStats(row, NOW).pct, '16%')
})

test('codex: a window that just rolled over is not "never read"', () => {
  const row = buildRuntimeRows([CODEX], { limits: {}, now: NOW, account: 'main',
    codex: { ts: NOW - 60, plan_type: 'team', limit_name: null, limits: { primary: win(0.9, -5) } } })[0]
  const s = runtimeStats(row, NOW)
  assert.equal(s.pct, '—')
  assert.match(s.title, /has just reset/)
})

test('codex: nothing read yet says exactly that', () => {
  const s = runtimeStats(buildRuntimeRows([CODEX], null)[0], NOW)
  assert.equal(s.pct, '—')
  assert.match(s.title, /limits not read yet/)
})

test('a login that ends within days is on the row; a far one is not', () => {
  const p = claude([{ id: 'main', label: 'Main', active: true }, { id: 'work', label: 'work' }])
  Object.assign(p.accounts![0], { login_expires_at: '2027-01-24T18:49:05Z', login_ends_soon: false })
  Object.assign(p.accounts![1], { login_expires_at: '2026-12-29T12:55:35Z', login_ends_soon: true })
  assert.deepEqual(buildRuntimeRows([p], null).map(r => r.loginEnds), [undefined, '2026-12-29T12:55:35Z'])
})

test('Codex picks and quota follow ids through a rename, a changed default and removal', () => {
  const accounts = [
    { id: 'main', label: 'Personal', active: false, available: true },
    { id: 'extra', label: 'Work', active: true, available: true },
  ]
  const usage: UsageLimits = { now: NOW, limits: {}, codex_accounts: [
    { id: 'extra', label: 'Old', active: false, plan_type: 'prolite', ts: NOW, limits: { secondary: win(.01) } },
    { id: 'main', label: 'Main', active: true, plan_type: 'team', ts: NOW, limits: { primary: win(0), secondary: win(.16) } },
  ] }
  const rows = buildRuntimeRows([{ ...CODEX, accounts }], usage)
  assert.deepEqual(rows.map(r => [r.key, r.name, r.plan, r.tag, windowKeys(r), runtimeStats(r, NOW).pct]), [
    ['codex:main:', 'Codex · Personal', 'TEAM', 'C1', ['primary', 'secondary'], '0%'],
    ['codex:extra:', 'Codex · Work', 'PRO LITE', 'C2', ['secondary'], '1%'],
  ])
  assert.equal(effectiveRuntimeKey({ provider: 'codex', codex_account: 'main' }, {}, 'other', undefined, 'extra'), rows[0].key)
  assert.equal(effectiveRuntimeKey({ provider: 'codex' }, {}, 'other', undefined, 'extra'), rows[1].key)
  const remaining = buildRuntimeRows([{ ...CODEX, accounts: accounts.slice(1) }], usage)
  assert.equal(remaining.length, 1)
  assert.equal(remaining[0].tag, 'C')
  assert.equal(runtimeStats(remaining[0], NOW).pct, '1%')
})

test('Codex never borrows a number from another login while a changed default refreshes', () => {
  const accounts = [{ id: 'new', label: 'New', active: true, available: true }]
  const [row] = buildRuntimeRows([{ ...CODEX, accounts }], { now: NOW, limits: {}, codex_account: 'old',
    codex: { limits: { primary: win(.83) }, ts: NOW, plan_type: 'team', limit_name: null } })
  assert.equal(row.windows, null)
  assert.equal(row.plan, '')
})

test('two Codex slots on one login share the same limit, and Grok keeps its custom label', () => {
  const accounts = [
    { id: 'main', label: 'Personal', active: false, available: true },
    { id: 'other', label: 'Other', active: true, available: true, same_login_as: 'main' },
  ]
  const [main, twin, grok] = buildRuntimeRows([{ ...CODEX, accounts }, { ...GROK, subscription_label: 'Studio' }], null)
  assert.equal(twin.twin?.key, main.key)
  assert.equal(grok.name, 'Grok · Studio')
})
