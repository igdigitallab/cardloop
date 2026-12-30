// The pure logic of the context meter (spec-102 §7.1-7.3, acceptance A14 on the UI side).
//
//   cd web
//   npx esbuild src/lib/contextMeter.test.ts --bundle --platform=node --format=cjs \
//     --outfile=/tmp/context-meter/contextMeter.test.cjs --log-level=warning
//   node --test /tmp/context-meter/
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  bannerDismissed,
  bannerText, cacheState, cacheText, changeLine, compactDisabledReason, durationText, formatTokens,
  meterView, meterVisible, panelPlacement, type ContextReading,
} from './contextMeter'

const reading = (over: ContextReading = {}): ContextReading => ({
  context_tokens: 221_000, context_window: 258_400, context_compact_at: 244_800,
  context_early_at: 206_720, context_warn_at: 195_840, context_warn_red: 232_560,
  context_warn_basis: 'capacity', context_fixed: null, context_approx: false, ...over,
})

test('one token formatter', () => {
  const cases: [number, string][] = [
    [0, '0'], [900, '900'], [1000, '1K'], [7500, '7.5K'], [9999, '10K'], [24_000, '24K'],
    [244_800, '245K'], [258_400, '258K'], [967_000, '967K'], [999_600, '1M'],
    [1_000_000, '1M'], [1_048_576, '1M'], [1_200_000, '1.2M'],
  ]
  for (const [n, text] of cases) assert.equal(formatTokens(n), text, `${n}`)
})

test('label, short, free and notch of a measured reading', () => {
  const v = meterView(reading())
  assert.deepEqual(v, {
    known: true, tokens: 221_000, percent: 86, level: 'warn',
    label: '221K / 258K · 86%', short: '86%', free: 37_400, notch: 244_800 / 258_400,
  })
})

test('unknown size, no window, neither, an estimate, and over the window', () => {
  const unknown = meterView(reading({ context_tokens: null }))
  assert.equal(unknown.label, '— / 258K')
  assert.equal(unknown.short, '—')
  assert.equal(unknown.known, false)
  assert.equal(unknown.free, null)
  assert.equal(unknown.level, 'ok')

  const noWindow = meterView(reading({ context_window: null }))
  assert.equal(noWindow.label, '221K')
  assert.equal(noWindow.short, '221K')
  assert.equal(noWindow.notch, null)

  assert.equal(meterView({ context_tokens: null, context_window: null }).label, '—')

  const estimate = meterView(reading({ context_tokens: 24_000, context_approx: true }))
  assert.equal(estimate.label, '~24K / 258K · 9%')
  assert.equal(estimate.short, '~9%')

  const over = meterView(reading({ context_tokens: 300_000 }))
  assert.equal(over.percent, 116)
  assert.equal(over.free, 0)

  const zero = meterView(reading({ context_tokens: 0 }))
  assert.equal(zero.label, '0 / 258K · 0%')
  assert.equal(zero.known, true)
})

test('the table of spec §4.1: yellow and red start exactly at the server thresholds', () => {
  // [window, compacts at, yellow, red, early, basis]
  const rows: [number, number, number, number, number, 'cost' | 'capacity'][] = [
    [1_000_000, 967_000, 500_000, 700_000, 750_000, 'cost'],
    [400_000, 367_000, 293_600, 348_650, 311_950, 'capacity'],
    [258_400, 244_800, 195_840, 232_560, 206_720, 'capacity'],
    [256_000, 204_800, 163_840, 194_560, 174_080, 'capacity'],
    [131_072, 98_072, 78_458, 93_169, 83_361, 'capacity'],
  ]
  for (const [window, compact, warn, red, early, basis] of rows) {
    const at = (tokens: number) => meterView({
      context_tokens: tokens, context_window: window, context_compact_at: compact,
      context_early_at: early, context_warn_at: warn, context_warn_red: red, context_warn_basis: basis,
    })
    assert.equal(at(warn - 1).level, 'ok', `${window} below yellow`)
    assert.equal(at(warn).level, 'warn', `${window} yellow`)
    assert.equal(at(red - 1).level, 'warn', `${window} below red`)
    assert.equal(at(red).level, 'red', `${window} red`)
    assert.equal(at(0).notch, compact / window)
  }
})

test('garbage from the wire is unknown, never a number', () => {
  const junk = [true, '221000', -1, NaN, Infinity, {}, []]
  for (const bad of junk) {
    const v = meterView({
      context_tokens: bad, context_window: bad, context_compact_at: bad,
      context_warn_at: bad, context_warn_red: bad,
    } as unknown as ContextReading)
    assert.equal(v.label, '—', String(bad))
    assert.equal(v.level, 'ok')
    assert.equal(v.notch, null)
  }
  for (const empty of [null, undefined, {}]) assert.equal(meterView(empty).label, '—')
  // A window of 0 must not divide.
  assert.equal(meterView({ context_tokens: 5, context_window: 0 }).label, '5')
})

test('the chip is hidden with no session, and in an empty chat that was not measured', () => {
  assert.equal(meterVisible({ context_tokens: 0 }, true), false)
  assert.equal(meterVisible({ context_tokens: null }, false), false)
  assert.equal(meterVisible(null, false), false)
  assert.equal(meterVisible({ context_tokens: null }, true), true)
  assert.equal(meterVisible({ context_tokens: 10 }, false), true)
})

test('the change of a compaction', () => {
  assert.equal(changeLine(245_000, 24_000), '245K → 24K · freed 90%')
  assert.equal(changeLine(25_000, 7_500, true), '25K → ~7.5K · freed ~70%')
  assert.equal(changeLine(12_384, 15_398), '12K → 15K')
  assert.equal(changeLine(12_000, 12_000), '12K → 12K')
  assert.equal(changeLine(100_000, 99_900), '100K → 100K')            // 0.1% is not "freed"
  assert.equal(changeLine(967_000, 200), '967K → 200 · freed 99%')     // never 100% with something left
  assert.equal(changeLine(245_000, null), 'was 245K')
  assert.equal(changeLine(null, 24_000, true), 'now ~24K')
  assert.equal(changeLine(null, null), null)
})

test('durations', () => {
  assert.equal(durationText(400), '<1s')
  assert.equal(durationText(2800), '3s')
  assert.equal(durationText(59_600), '1m')
  assert.equal(durationText(94_000), '1m 34s')
  assert.equal(durationText(263_000), '4m 23s')
  assert.equal(durationText(3_900_000), '1h 5m')
  for (const bad of [null, undefined, -1, NaN]) assert.equal(durationText(bad as number), null)
})

test('capacity banner: the point where the engine compacts, or "nearly full"', () => {
  assert.equal(bannerText(reading(), 'Engine X'),
    '86% of context used. Engine X compacts automatically around 245K. The chat stays.')
  assert.equal(bannerText(reading({ context_compact_at: null }), 'Engine X'),
    '86% of context used. Engine X compacts it by itself when it is nearly full; the chat stays.')
  assert.equal(bannerText(reading({ context_tokens: 240_000 }), 'Engine X'),
    '93% of context used. Automatic compaction is close and can interrupt an answer. Compact now to pick the moment.')
})

test('cost banner has its own red text', () => {
  const cost = (tokens: number) => reading({
    context_tokens: tokens, context_window: 1_000_000, context_compact_at: 967_000,
    context_warn_at: 500_000, context_warn_red: 700_000, context_warn_basis: 'cost',
  })
  assert.equal(bannerText(cost(612_000), 'Engine X'),
    '612K in context. Every step re-reads all of it and uses up your limit faster. Compact when you reach a stopping point.')
  assert.equal(bannerText(cost(712_000), 'Engine X'),
    '712K in context. Each step is now expensive. Compact now, or start a new session for a different task.')
})

test('no banner below yellow, for a local chat, or without a measurement', () => {
  assert.equal(bannerText(reading({ context_tokens: 100_000 }), 'E'), null)
  assert.equal(bannerText(reading(), 'E', { local: true }), null)
  assert.equal(bannerText(reading({ context_tokens: null }), 'E'), null)
})

test('compact now: one reason, shared', () => {
  const ok = { running: false, tokens: 5, supported: true }
  assert.equal(compactDisabledReason(ok), null)
  assert.equal(compactDisabledReason({ ...ok, tokens: null }), null)       // unmeasured is not "no session"
  assert.match(compactDisabledReason({ ...ok, tokens: 0 })!, /no session/)
  assert.match(compactDisabledReason({ ...ok, running: true })!, /current turn/)
  assert.match(compactDisabledReason({ ...ok, supported: false, running: true })!, /cannot compact/)
})

test('cache: warm for the TTL the engine reported, absent when it reported none', () => {
  const now = 10_000_000_000
  const at = (agoSec: number, ttlSec: number | null = 3600, running = false) =>
    cacheState({ lastAnswerAt: now - agoSec * 1000, ttlSec, running, now })
  assert.equal(cacheText(at(17 * 60)!), 'warm, 43 min left')
  assert.equal(cacheText(at(3560)!), 'warm, under a minute left')
  assert.equal(cacheText(at(3600)!), 'cold: the next answer re-reads everything')
  assert.equal(cacheText(at(301, 300)!), 'cold: the next answer re-reads everything')
  assert.equal(cacheText(at(-120)!), 'warm, 60 min left')                  // server clock ahead
  assert.equal(cacheText(at(9999, 3600, true)!), 'warm')
  assert.equal(at(1, null), null)
  assert.equal(cacheState({ lastAnswerAt: null, ttlSec: 3600, running: false, now }), null)
  assert.equal(cacheState({ lastAnswerAt: null, ttlSec: null, running: true, now }), null)
})

test('the panel stays inside the viewport, on both layouts', () => {
  // Desktop, chip in the top bar: under it, right edges aligned.
  assert.deepEqual(panelPlacement({ top: 40, bottom: 66, right: 1100 }, { width: 1280, height: 800 }, false),
    { top: 72, bottom: 'auto', left: 'auto', right: 180, maxHeight: 720 })
  // A chip near the left edge of a narrow window must not push the panel out on the left.
  const narrow = panelPlacement({ top: 40, bottom: 66, right: 120 }, { width: 400, height: 800 }, false)
  assert.equal(400 - (narrow.right as number) - 320, 8)
  // Low on the screen: it opens upwards.
  const low = panelPlacement({ top: 700, bottom: 726, right: 600 }, { width: 800, height: 750 }, false)
  assert.equal(low.top, 'auto')
  assert.equal(low.bottom, 56)
  // Phone: full width, above the chip.
  assert.deepEqual(panelPlacement({ top: 700, bottom: 728, right: 90 }, { width: 360, height: 760 }, true),
    { top: 'auto', bottom: 66, left: 8, right: 8, maxHeight: 686 })
})

test('a dismissed banner returns after 20K more, or on turning red', () => {
  const at = (tokens: number) => ({ context_tokens: tokens, context_warn_at: 200, context_warn_red: 30_000 })
  assert.equal(bannerDismissed(at(1_000), null), false)
  assert.equal(bannerDismissed(at(1_000), 1_000), true)
  assert.equal(bannerDismissed(at(20_999), 1_000), true)
  assert.equal(bannerDismissed(at(21_000), 1_000), false)
  assert.equal(bannerDismissed(at(30_000), 29_000), false)   // first time red since the ✕
  assert.equal(bannerDismissed(at(31_000), 30_000), true)    // dismissed in red stays
  assert.equal(bannerDismissed({ context_tokens: null }, 1_000), false)
})

test('no banner while a compaction is running', () => {
  const full = reading({ context_tokens: 612_000, context_warn_at: 500_000, context_warn_basis: 'cost' })
  assert.notEqual(bannerText(full, 'Engine'), null)
  assert.equal(bannerText(full, 'Engine', { compacting: true }), null)
})
