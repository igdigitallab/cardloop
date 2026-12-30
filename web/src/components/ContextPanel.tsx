import { useEffect, useId, useState, type ReactNode } from 'react'
import { t } from '../i18n'
import { triggerText, type CompactionInfo } from '../lib/compaction'
import {
  cacheState, cacheText, changeLine, compactDisabledReason, fill, formatTokens, meterView,
  type ContextReading, type MeterView,
} from '../lib/contextMeter'

/** The bar of the meter: fill to the measured size, a notch where the engine compacts by itself.
 *  Decorative — the same facts are always written next to it. */
export function MeterBar({ view, wide = false }: { view: MeterView; wide?: boolean }) {
  return (
    <span className={`ctx-bar${wide ? ' ctx-bar-wide' : ''}`} aria-hidden="true">
      <span className="ctx-fill" style={{ width: `${Math.min(100, view.percent ?? 0)}%` }} />
      {view.notch != null && <span className="ctx-notch" style={{ left: `${view.notch * 100}%` }} />}
    </span>
  )
}

/** Data and callbacks of the context panel (spec-102 §7.2). Nothing here is fetched. */
export interface ContextPanelProps {
  /** The chat's current reading. */
  reading: ContextReading
  /** Last completed compaction visible in this session's history. */
  lastCompact?: CompactionInfo | null
  /** Display name of the engine, only ever used inside sentences. */
  engine: string
  /** Current size minus the size stored at `run_start`, signed; null = nothing stored (row absent). */
  sinceLastAnswer: number | null
  /** Epoch ms of the last answer, or null. */
  lastAnswerAt: number | null
  /** Prompt-cache TTL the engine reported, in seconds; null = it never said (row absent). */
  cacheTtlSec: number | null
  /** A turn (or a compaction) is running. */
  running: boolean
  /** The engine's `compact` capability. */
  compactSupported: boolean
  /** The engine's `early_compact` capability. */
  earlySupported: boolean
  /** State of this chat's "Compact early" switch. */
  earlyCompact: boolean
  onCompactNow: () => void
  onEarlyCompactChange: (on: boolean) => void
  onRecap: () => void
  /** Open the session dialog. */
  onNewSession: () => void
  /** Epoch ms for the cache countdown; defaults to the device clock. For tests. */
  now?: number
}

/** One action: the whole block is the button, its name is the accessible name, the hint (which
 *  carries the reason when disabled) is its description. */
function Action({ testId, name, hint, disabled = false, onClick, checked }: {
  testId: string
  name: string
  hint?: ReactNode
  disabled?: boolean
  onClick: () => void
  /** Set = the action is a switch in this position. */
  checked?: boolean
}) {
  const id = useId()
  return (
    <button
      type="button"
      className="ctx-act"
      data-testid={testId}
      disabled={disabled}
      onClick={onClick}
      {...(checked === undefined ? {} : { role: 'switch', 'aria-checked': checked })}
      aria-labelledby={`${id}-name`}
      aria-describedby={hint ? `${id}-hint` : undefined}
    >
      <span className="ctx-act-name" id={`${id}-name`}>{name}</span>
      {checked !== undefined && <span className="ctx-switch" aria-hidden="true" />}
      {hint && <span className="ctx-act-hint" id={`${id}-hint`}>{hint}</span>}
    </button>
  )
}

export function ContextPanel({
  reading, lastCompact, engine, sinceLastAnswer, lastAnswerAt, cacheTtlSec, running, compactSupported,
  earlySupported, earlyCompact, onCompactNow, onEarlyCompactChange, onRecap, onNewSession, now,
}: ContextPanelProps) {
  // The cache countdown moves while the panel stays open.
  const [, setTick] = useState(0)
  useEffect(() => {
    const id = setInterval(() => setTick(n => n + 1), 15_000)
    return () => clearInterval(id)
  }, [])

  const view = meterView(reading)
  const mark = reading.context_approx === true ? '~' : ''
  const compactAt = reading.context_compact_at || null
  const earlyAt = reading.context_early_at || null
  const fixed = reading.context_fixed || null
  const cache = cacheState({ lastAnswerAt, ttlSec: cacheTtlSec, running, now: now ?? Date.now() })
  const threshold = (at: number) => reading.context_window
    ? `${formatTokens(at)} (${Math.round(at / reading.context_window * 100)}%)`
    : formatTokens(at)

  const rows: [string, string][] = []
  if (view.free != null) rows.push([t['context.free'], mark + formatTokens(view.free)])
  rows.push([t['context.compacts_at_label'], compactAt
    ? fill(t['context.compacts_at'], { at: threshold(compactAt) })
    : t['context.nearly_full']])
  if (compactAt && view.tokens != null) {
    const left = compactAt - view.tokens
    rows.push([t['context.until_auto'], left > 0
      ? fill(t['context.until_auto_tokens'], { size: formatTokens(left) }) : t['context.at_threshold']])
  }
  if (lastCompact) {
    const detail = [triggerText(lastCompact.trigger),
      changeLine(lastCompact.pre, lastCompact.post, lastCompact.approx, false)].filter(Boolean).join(' · ')
    if (detail) rows.push([t['context.last_compact'], detail])
  }
  if (fixed) rows.push([t['context.fixed_label'], fill(t['context.fixed'], { size: formatTokens(fixed) })])
  if (sinceLastAnswer) {
    rows.push([t['context.since_label'],
      `${mark}${sinceLastAnswer > 0 ? '+' : '−'}${formatTokens(Math.abs(sinceLastAnswer))}`])
  }
  if (cache) rows.push([t['context.cache_label'], cacheText(cache)])

  const reason = compactDisabledReason({ running, tokens: view.tokens, supported: compactSupported })
  const little = view.percent != null && view.percent < 20
  const compactHint = reason
    ?? (little ? t['context.compact_little'] : fill(t['context.compact_now_hint'], { engine }))
  const earlyHint = !earlySupported ? t['context.early_unsupported']
    : compactAt && earlyAt ? fill(t['context.early_hint'], { at: threshold(earlyAt) })
    : t['context.early_hint_nearly_full']

  return (
    <div className={`ctx-panel ctx-${view.level}`} data-testid="context-panel" role="dialog" aria-label={t['context.title']}>
      <div className="ctx-head">
        <span className="ctx-title">{t['context.title']}</span>
        <span className="ctx-head-value">{view.label}</span>
      </div>
      <MeterBar view={view} wide />
      <dl className="ctx-rows">
        {rows.map(([label, value]) => (
          <div className="ctx-row" key={label}>
            <dt>{label}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
      <div className="ctx-actions">
        <Action testId="context-compact-now" name={t['context.compact_now']} hint={compactHint}
                disabled={reason != null} onClick={onCompactNow} />
        <Action testId="context-compact-early" name={t['context.early']} hint={earlyHint}
                disabled={!earlySupported} checked={earlySupported && earlyCompact}
                onClick={() => onEarlyCompactChange(!earlyCompact)} />
        <Action testId="context-recap" name={t['context.recap']} hint={t['context.recap_hint']} onClick={onRecap} />
        <Action testId="context-new-session" name={t['context.new_session']} onClick={onNewSession} />
      </div>
      <p className="ctx-foot">{t['context.footer']}</p>
    </div>
  )
}
