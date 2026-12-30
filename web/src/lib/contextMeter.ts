/** spec-102 §7.1: all pure logic of the context meter — what the chip, the panel, the banner and
 *  the dialog say about a `ContextReading`. No React, no fetches, and nothing that depends on which
 *  engine runs the chat: the engine's display name is passed in where a sentence needs it. */
import { t } from '../i18n'

/** The contract of spec-102 §4.1: flat fields, identical for every engine. Sent in each `context`
 *  event and in every `session-history` response. `null` / absent = not known. */
export interface ContextReading {
  /** Size of the last request of this conversation. `null` = not measured, `0` = no session yet. */
  context_tokens?: number | null
  /** Usable window, as the engine reports it. */
  context_window?: number | null
  /** Where the engine compacts by itself. */
  context_compact_at?: number | null
  /** Where "Compact early" acts. */
  context_early_at?: number | null
  context_warn_at?: number | null
  context_warn_red?: number | null
  /** Why yellow starts there. */
  context_warn_basis?: 'capacity' | 'cost' | null
  /** The part compaction cannot remove. */
  context_fixed?: number | null
  /** `context_tokens` is an estimate. */
  context_approx?: boolean
}

export type MeterLevel = 'ok' | 'warn' | 'red'

export interface MeterView {
  /** The size is measured (or estimated); false = nothing to show but the window. */
  known: boolean
  tokens: number | null
  /** Of the window, rounded. Not capped at 100: the bar caps, the number does not. */
  percent: number | null
  level: MeterLevel
  /** `221K / 258K · 86%` */
  label: string
  /** The phone's text: `86%`, else `221K`, else `—`. */
  short: string
  free: number | null
  /** Where the notch sits, 0..1 of the window. */
  notch: number | null
}

/** A token count from the wire: a finite number that is not negative, else unknown. */
function count(v: unknown): number | null {
  return typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null
}

/** A size that only means something above zero (window, thresholds, fixed part). */
function positive(v: unknown): number | null {
  const n = count(v)
  return n ? n : null
}

/** Put values into an i18n template. A function replacer: an error text holding `$&` stays text. */
export function fill(template: string, vars: Record<string, string>): string {
  return template.replace(/\{(\w+)\}/g, (whole, key: string) => vars[key] ?? whole)
}

const oneDecimal = (n: number) => n.toFixed(1).replace(/\.0$/, '')

/** The one token formatter of the feature: `900`, `7.5K`, `221K`, `1M`, `1.2M`. */
export function formatTokens(n: number): string {
  const v = Math.max(0, Math.round(n))
  if (v < 1000) return `${v}`
  if (v < 10_000) return `${oneDecimal(v / 1000)}K`
  const k = Math.round(v / 1000)
  return k < 1000 ? `${k}K` : `${oneDecimal(v / 1_000_000)}M`
}

/** An estimate is marked wherever it is shown. */
const tilde = (approx: unknown) => (approx === true ? '~' : '')

export function meterView(reading: ContextReading | null | undefined): MeterView {
  const tokens = count(reading?.context_tokens)
  const window = positive(reading?.context_window)
  const compactAt = positive(reading?.context_compact_at)
  const warnAt = positive(reading?.context_warn_at)
  const redAt = positive(reading?.context_warn_red)
  const mark = tilde(reading?.context_approx)

  const percent = tokens != null && window != null ? Math.round((tokens / window) * 100) : null
  const level: MeterLevel = tokens == null ? 'ok'
    : redAt != null && tokens >= redAt ? 'red'
    : warnAt != null && tokens >= warnAt ? 'warn' : 'ok'

  const size = tokens == null ? '—' : `${mark}${formatTokens(tokens)}`
  const label = window == null ? size
    : `${size} / ${formatTokens(window)}${percent == null ? '' : ` · ${percent}%`}`

  return {
    known: tokens != null,
    tokens,
    percent,
    level,
    label,
    short: percent != null ? `${mark}${percent}%` : size,
    free: tokens != null && window != null ? Math.max(0, window - tokens) : null,
    notch: compactAt != null && window != null ? Math.min(1, compactAt / window) : null,
  }
}

/** Whether a chat has a meter at all; one rule for desktop and phone. A chat with no session (`0`)
 *  has none, and neither does an empty chat whose size nobody has measured. */
export function meterVisible(reading: ContextReading | null | undefined, hasMessages: boolean): boolean {
  const tokens = count(reading?.context_tokens)
  if (tokens === 0) return false
  return tokens != null || hasMessages
}

/** `245K → 24K · freed 90%`. "freed" only when the context really shrank; an estimated size
 *  carries `~` on the size and on the percent. Null when neither size is known. */
export function changeLine(
  pre: number | null | undefined, post: number | null | undefined, approx?: boolean, showFreed = true,
): string | null {
  const before = count(pre)
  const after = count(post)
  const mark = tilde(approx)
  if (before == null) {
    return after == null ? null : fill(t['context.change_now'], { size: mark + formatTokens(after) })
  }
  if (after == null) return fill(t['context.change_was'], { size: formatTokens(before) })
  const line = `${formatTokens(before)} → ${mark}${formatTokens(after)}`
  if (!showFreed || after >= before) return line
  // Never "freed 100%" while something is left.
  const freed = Math.min(after > 0 ? 99 : 100, Math.round(((before - after) / before) * 100))
  return freed > 0 ? `${line} · ${fill(t['context.freed'], { pct: `${mark}${freed}%` })}` : line
}

/** `<1s`, `34s`, `1m 34s`, `1h 5m`. */
export function durationText(ms: number | null | undefined): string | null {
  const v = count(ms)
  if (v == null) return null
  if (v < 1000) return t['context.under_second']
  const sec = Math.round(v / 1000)
  if (sec < 60) return `${sec}s`
  const min = Math.floor(sec / 60)
  if (min < 60) return sec % 60 ? `${min}m ${sec % 60}s` : `${min}m`
  return `${Math.floor(min / 60)}h ${min % 60}m`
}

/** The one warning banner (§7.3), or null when there is nothing to warn about. `local` chats show
 *  colour only (spec-099); while a compaction runs there is nothing left to advise. */
export function bannerText(
  reading: ContextReading | null | undefined, engine: string,
  opts: { local?: boolean; compacting?: boolean } = {},
): string | null {
  const view = meterView(reading)
  if (opts.local || opts.compacting || view.tokens == null || view.level === 'ok') return null
  const mark = tilde(reading?.context_approx)
  const size = mark + formatTokens(view.tokens)
  const red = view.level === 'red'
  if (reading?.context_warn_basis === 'cost') {
    return fill(red ? t['context.banner_cost_red'] : t['context.banner_cost'], { size })
  }
  const head = view.percent == null
    ? fill(t['context.banner_size_head'], { size })
    : fill(t['context.banner_capacity_head'], { pct: `${mark}${view.percent}%` })
  if (red) return fill(t['context.banner_capacity_red'], { head })
  const at = positive(reading?.context_compact_at)
  return at == null
    ? fill(t['context.banner_capacity_nearly_full'], { head, engine })
    : fill(t['context.banner_capacity'], { head, engine, at: formatTokens(at) })
}

/** Tokens a dismissed banner has to grow by before it comes back. */
const BANNER_REGROW = 20_000

/** Whether the ✕ still holds: until the context grows materially, or turns red for the first time
 *  since it was dismissed (in yellow). `dismissedAt` = the size when it was pressed. */
export function bannerDismissed(
  reading: ContextReading | null | undefined, dismissedAt: number | null,
): boolean {
  const tokens = count(reading?.context_tokens)
  if (dismissedAt == null || tokens == null) return false
  if (tokens >= dismissedAt + BANNER_REGROW) return false
  const redAt = positive(reading?.context_warn_red)
  return !(redAt != null && tokens >= redAt && dismissedAt < redAt)
}

/** Why "Compact now" is disabled, or null when it can run. Shared by the panel, the dialog and the
 *  banner so they cannot disagree. No session = `tokens === 0`; an unmeasured size is allowed. */
export function compactDisabledReason(
  { running, tokens, supported }: { running: boolean; tokens: number | null | undefined; supported: boolean },
): string | null {
  if (!supported) return t['context.disabled_unsupported']
  if (tokens === 0) return t['context.disabled_no_session']
  if (running) return t['context.disabled_running']
  return null
}

/** `secondsLeft` is null while a turn runs: every request of it rewrites the cache. */
export type CacheState = { warm: true; secondsLeft: number | null } | { warm: false }

/** Prompt cache of this chat, from the TTL the engine reported. Null = the engine never said, or
 *  there has been no answer: the row is absent rather than guessed. The hit rate of the last turn
 *  is deliberately not an input — a turn that missed the cache has just written it.
 *  `lastAnswerAt` and `now` are epoch milliseconds. */
export function cacheState(input: {
  lastAnswerAt: number | null | undefined
  ttlSec: number | null | undefined
  running: boolean
  now: number
}): CacheState | null {
  const ttl = positive(input.ttlSec)
  if (ttl == null) return null
  if (input.running) return { warm: true, secondsLeft: null }
  const at = positive(input.lastAnswerAt)
  if (at == null) return null
  // Capped at the TTL: the answer's stamp comes from the server's clock, `now` from this device's.
  const left = Math.min(ttl, ttl - (input.now - at) / 1000)
  return left > 0 ? { warm: true, secondsLeft: left } : { warm: false }
}

export function cacheText(state: CacheState): string {
  if (!state.warm) return t['context.cache_cold']
  if (state.secondsLeft == null) return t['context.cache_warm']
  const min = Math.floor(state.secondsLeft / 60)
  return min < 1 ? t['context.cache_warm_soon'] : fill(t['context.cache_warm_left'], { n: `${min}` })
}

export interface PanelPlacement {
  top: number | 'auto'
  bottom: number | 'auto'
  left: number | 'auto'
  right: number
  maxHeight: number
}

export const PANEL_WIDTH = 320

/** Where the `position: fixed` panel goes. `anchor` is the chip's rect. On a phone it is a
 *  full-width sheet above the chip (the composer); elsewhere it hangs under the chip, right edges
 *  aligned, and flips above it when there is clearly more room there. Never leaves the viewport. */
export function panelPlacement(
  anchor: { top: number; bottom: number; right: number },
  viewport: { width: number; height: number },
  phone: boolean,
): PanelPlacement {
  if (phone) {
    const bottom = Math.max(8, Math.min(viewport.height - 230, viewport.height - anchor.top + 6))
    return { top: 'auto', bottom, left: 8, right: 8, maxHeight: viewport.height - bottom - 8 }
  }
  const width = Math.min(PANEL_WIDTH, viewport.width - 16)
  const right = Math.max(8, Math.min(viewport.width - anchor.right, viewport.width - width - 8))
  const below = viewport.height - anchor.bottom - 14
  const above = anchor.top - 14
  return below < 380 && above > below
    ? { top: 'auto', bottom: viewport.height - anchor.top + 6, left: 'auto', right, maxHeight: above }
    : { top: anchor.bottom + 6, bottom: 'auto', left: 'auto', right, maxHeight: below }
}
