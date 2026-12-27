// Cockpit sign-in helpers + the runtime row flag. Run: cd web && npm test
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { cleanLoginCode, loginRequiredAccount, loginEndsText } from './accountLogin'
import { buildRuntimeRows, effectiveRuntimeKey, unusableAccounts } from './runtimeStatus'
import type { AgentProviderInfo } from '../types'

test('a refused send names the account only when the server says a login fixes it', () => {
  assert.equal(loginRequiredAccount({ error: 'x', login_required: true, account: 'work' }), 'work')
  assert.equal(loginRequiredAccount({ error: 'busy', busy: true }), null)
  assert.equal(loginRequiredAccount({ error: 'x', login_required: 'yes', account: 'work' }), null)
  assert.equal(loginRequiredAccount({ error: 'x', login_required: true }), null)
  assert.equal(loginRequiredAccount(null), null)
  assert.equal(loginRequiredAccount('not json'), null)
})

test('the pasted code loses copy artefacts at the ends, nothing inside', () => {
  assert.equal(cleanLoginCode('  abc#def \n'), 'abc#def')
  assert.equal(cleanLoginCode('ab c'), 'ab c')     // the server refuses it with a reason
  assert.equal(cleanLoginCode('   '), '')
})

test('runtime rows carry login_required so the menu can offer "Log in"', () => {
  const claude: AgentProviderInfo = {
    provider: 'claude', enabled: true, available: true, authenticated: true,
    models: [{ value: 'opus', label: 'Opus', default: true } as never], reasoning_levels: [], capabilities: {},
    accounts: [
      { id: 'main', label: 'Main', active: true, available: false, reason: 'signed out — log in', login_required: true },
      { id: 'work', label: 'work', active: false, available: true },
    ],
    backends: [{ id: '', label: 'Claude subscription', available: true, models: [] }],
  }
  const rows = buildRuntimeRows([claude], null)
  const main = rows.find(r => r.key === 'claude:main:')!
  const work = rows.find(r => r.key === 'claude:work:')!
  assert.equal(main.loginRequired, true)
  assert.equal(main.available, false)
  assert.equal(main.reason, 'signed out — log in')
  assert.equal(work.loginRequired, false)
})

test('a signed-out main is greyed but NOT swapped: the pill names what the server will try', () => {
  // accounts.resolve() keeps `main` (its file check always passes) and the turn is refused with
  // a Log in button. Treating "greyed" as "swapped" made the pill say W for a main-pinned project.
  const providers: AgentProviderInfo[] = [{
    provider: 'claude', enabled: true, available: true, authenticated: true,
    models: [], reasoning_levels: [], capabilities: {},
    accounts: [
      { id: 'main', label: 'Main', active: false, available: false, login_required: true, falls_back: false },
      { id: 'work', label: 'work', active: true, available: true, falls_back: false },
      { id: 'gone', label: 'gone', active: false, available: false, login_required: true, falls_back: true },
    ],
    backends: [],
  }]
  const unusable = unusableAccounts(providers)
  assert.deepEqual([...unusable], ['gone'])
  assert.equal(effectiveRuntimeKey(null, { account: 'main' }, 'work', unusable), 'claude:main:')
  assert.equal(effectiveRuntimeKey(null, { account: 'gone' }, 'work', unusable), 'claude:work:')
})

test('loginEndsText: counts calendar days, like the date printed next to it', () => {
  const now = new Date(2026, 11, 27, 20, 0).getTime()   // local time, as the operator reads it
  const at = (day: number, hour: number) => loginEndsText(new Date(2026, 11, day, hour).toISOString(), now)
  assert.equal(at(27, 19), 'has ended')
  assert.equal(at(27, 23), 'ends today')
  assert.equal(at(28, 1), 'ends tomorrow')
  assert.equal(at(28, 19), 'ends tomorrow')
  assert.equal(at(29, 19), 'ends in 2 days')
})
