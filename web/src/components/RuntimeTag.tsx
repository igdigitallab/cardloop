/* eslint-disable react-refresh/only-export-components -- `runtimeStats`/`rowStats` are pure helpers shared with the other spec-093 surfaces; they stay next to the chip they format */
/** spec-093: the ONE visual vocabulary for a runtime — `M 18% — 1h 9m`.
 *  Used by the top pill, the mobile composer pill, the pill's dropdown, the chat's model
 *  menu and the chat tabs, so the same subscription never looks two different ways. */
import { providerShort } from '../lib/providers'
import { Check } from 'lucide-react'
import { fmtPct, fmtReset, fmtResetShort, limitLabel, pickClass } from './usageFormat'
import { leadWindow, runtimeName, windowKeys, type RuntimeRow } from '../lib/runtimeStatus'

export function RuntimeTagChip({ tag, title, className = '' }: { tag: string; title?: string; className?: string }) {
  return <span className={`rt-tag ${className}`} title={title}>{tag}</span>
}

export interface RuntimeStats {
  /** "18%" (+ "*" when the reading is old), "local", "off" or "—". */
  pct: string
  /** "1h 9m" / "6d 2h" (compact: "1h" / "6d"); "" when there is nothing to count down to. */
  reset: string
  /** Colour class shared with the old badge: usage-green / -yellow / -red / -dim. */
  cls: string
  title: string
}

/** Everything a surface needs to print a runtime's status, derived one way for all of them. */
export function runtimeStats(row: RuntimeRow, now: number, compact = false): RuntimeStats {
  if (!row.hasQuota && row.limitsNote) {
    // A provider that publishes no limit windows (Grok): muted, never a bar and never green -
    // "no number" is not "plenty left". Unavailable reads as off, with the registry's reason.
    return {
      pct: row.available ? '—' : 'off', reset: '', cls: 'usage-dim',
      title: row.available
        ? `${row.name} · ${row.limitsNote}`
        : `${row.name}: ${row.reason || 'not answering'}`,
    }
  }
  if (!row.hasQuota) {
    return {
      pct: row.available ? 'local' : 'off', reset: '',
      cls: row.available ? 'usage-green' : 'usage-dim',
      title: row.available
        ? `${row.name}: local model on your own GPU — spends no subscription`
        : `${row.name}: ${row.reason || 'not answering'}`,
    }
  }
  const lead = leadWindow(row, now)
  if (!lead) {
    const why = !row.available ? row.reason || 'unavailable'
      : row.windows ? 'its window has just reset, the new number is not read yet' : 'limits not read yet'
    return { pct: '—', reset: '', cls: 'usage-dim', title: `${row.name}: ${why}` }
  }
  const base = fmtPct(lead.d.utilization) || (lead.d.status === 'rejected' ? 'limit' : '—')
  const pct = row.stale ? `${base}*` : base
  const reset = compact ? fmtResetShort(lead.d.resets_at, now) : (lead.d.resets_at ? fmtReset(lead.d.resets_at, now) : '')
  const window = lead.d.label || (lead.key === 'five_hour' ? '5-hour window'
    : lead.key === 'seven_day' ? 'weekly window' : lead.key)
  const age = row.ts != null ? Math.max(0, now - row.ts) : null
  const ageTxt = age == null ? '' : age < 3600 ? `${Math.max(1, Math.round(age / 60))}m` : `${Math.round(age / 3600)}h`
  return {
    pct, reset,
    // An unknown reading is not "0 %, all good": grey, not green.
    cls: row.stale || (lead.d.utilization == null && lead.d.status !== 'rejected')
      ? 'usage-dim' : pickClass(lead.d),
    title: `${row.name}${row.plan ? ` ${row.plan}` : ''}: ${base} of the ${window} used`
      + (lead.d.resets_at ? `, resets in ${fmtReset(lead.d.resets_at, now)}` : '')
      + (row.stale && ageTxt ? ` — reading is ${ageTxt} old` : ''),
  }
}

/** `runtimeStats` for a place that shows several runtimes side by side. A slot on another slot's
 *  login points at it (`= M`): the same number twice reads as two subscriptions, each that full. */
export function rowStats(row: RuntimeRow, now: number, compact = false): RuntimeStats {
  if (!row.twin) return runtimeStats(row, now, compact)
  return {
    pct: `= ${row.twin.tag}`, reset: '', cls: 'usage-yellow',
    title: `${row.name} uses the same ${providerShort(row.provider)} account as ${row.twin.name} and shares its limits`,
  }
}

/** All reported windows belong directly under the subscription they measure. */
function Windows({ row, now }: { row: RuntimeRow; now: number }) {
  if (row.twin) return <span className="rt-note">Shared limits with {row.twin.name}</span>
  if (!row.hasQuota) return <span className="rt-note">{row.limitsNote || 'No subscription used'}</span>
  if (!row.windows) return row.available ? <span className="rt-note">Limits not read yet</span> : null
  return <>
    {windowKeys(row).map(key => {
      const d = row.windows![key]
      const reset = d.resets_at != null && d.resets_at <= now
      const unknown = d.utilization == null
      const color = row.stale || reset || (unknown && d.status !== 'rejected') ? 'usage-dim' : pickClass(d)
      const label = limitLabel(key, d).replace(/^5-hour window$/, '5 hours').replace(/^Week( \(all\))?$/, 'Weekly')
      return (
        <span key={key} className={`rt-window ${color}`}>
          <span className="rt-window-name">{label}</span>
          <span className="rt-track" aria-hidden="true">
            {!reset && d.utilization != null && d.utilization > 0 && <span style={{ width: `${Math.min(100, d.utilization * 100)}%` }} />}
          </span>
          <span className="rt-used">{reset ? '—' : fmtPct(d.utilization) || (d.status === 'rejected' ? 'Limit' : '—')}</span>
          <span className="rt-reset">{reset ? 'Reset' : fmtReset(d.resets_at, now)}</span>
        </span>
      )
    })}
    {row.stale && row.ts && <span className="rt-note">Last read {fmtReset(now, row.ts)} ago</span>}
  </>
}

export function RuntimeLine({
  row, now, selected, pinnable, disabled, onPick,
}: {
  row: RuntimeRow
  now: number
  selected: boolean
  pinnable: boolean
  disabled: boolean
  onPick: () => void
}) {
  const s = rowStats(row, now)
  const inert = disabled || (selected && !pinnable)
  return (
    <button
      type="button"
      role="option"
      data-provider={row.provider}
      data-runtime-key={row.key}
      aria-selected={selected}
      aria-disabled={inert}
      className={`rt-line${selected ? ' selected' : ''}`}
      title={!row.available ? row.reason : selected && pinnable ? `${s.title}. Click to pin this chat here.` : s.title}
      onMouseDown={e => {
        if (e.button !== 0) return
        e.preventDefault()
        if (!inert) onPick()
      }}
      onClick={e => { if (e.detail === 0 && !inert) onPick() }}
    >
      <span className="rt-line-top">
        <RuntimeTagChip tag={row.tag} />
        <span className="rt-line-name">{runtimeName(row)}</span>
        {selected && <Check className="rt-selected" size={15} strokeWidth={2.6} aria-label="Selected" />}
        {row.plan && <span className="rt-line-plan">{row.plan}</span>}
        {!row.hasQuota && row.limitsNote && <span className="rt-line-stat usage-dim">{s.pct}</span>}
      </span>
      <Windows row={row} now={now} />
      {!row.available && !row.loginRequired && <span className="rt-note rt-unavailable">{row.reason || 'Unavailable'}</span>}
    </button>
  )
}
