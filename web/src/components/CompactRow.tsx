import { useState, type ReactNode } from 'react'
import { t } from '../i18n'
import type { CompactionInfo } from '../lib/compaction'
import { changeLine, durationText, fill } from '../lib/contextMeter'

/** The feed's record of one compaction (spec-102 §7.4). */
export interface CompactRowProps {
  /** `ChatMessage.compaction`; absent for a row nothing is known about. */
  info?: CompactionInfo | null
  /** The model's summary, when history has it; '' = none. */
  summary: string
  /** The row's time, already formatted like the other stamps of the feed; null = unknown. */
  when: string | null
  /** How to draw the summary (the chat passes its markdown renderer); plain text otherwise. */
  renderSummary?: (summary: string) => ReactNode
}

// A commanded one carries no label: a transcript cannot always tell an early one from one by hand
// after a reload, and "by hand" would then be false.
const TRIGGERS = { auto: 'context.trigger_auto', early: 'context.trigger_early' } as const

/** "Compaction failed: {error}. Nothing was changed." without a doubled full stop. */
function failureText(info: CompactionInfo): string {
  if (info.cancelled) return t['context.row_stopped']
  const error = info.error?.trim().replace(/[.\s]+$/, '')
  return error ? fill(t['context.row_failed'], { error }) : t['context.row_failed_unknown']
}

export function CompactRow({ info, summary, when, renderSummary }: CompactRowProps) {
  const [open, setOpen] = useState(false)

  if (info?.failed || info?.cancelled) {
    const status = info.cancelled ? 'cancelled' : 'failed'
    return (
      <div className={`chat-session-break chat-compact-row ctx-row-${status}`}
           data-testid="compact-row" data-status={status}>
        <div className="chat-session-break-body">
          {/* One run of text: the time follows the last word, also when a long error wraps. The
              no-break space keeps it from ending up alone on a line. */}
          <span>
            <span className="ctx-outcome-text">{failureText(info)}</span>
            {when && <>{'\u00a0'}<span className="ctx-outcome-time">{when}</span></>}
          </span>
        </div>
      </div>
    )
  }

  const key = info?.trigger && info.trigger !== 'manual' ? TRIGGERS[info.trigger] : null
  const details = [
    key && t[key],
    info && changeLine(info.pre, info.post, info.approx),
    info && durationText(info.ms),
    t['context.same_session'],
  ].filter(Boolean).join(' · ')

  return (
    <div className="chat-session-break chat-compact-row" data-testid="compact-row" data-status="done">
      <div className="chat-day-sep chat-session-break-line">
        <span>{t['context.row_title']}{when ? ` · ${when}` : ''}</span>
      </div>
      <div className="chat-session-break-body">
        <span>{details}</span>
        {summary && (
          <button type="button" className="chat-board-event-btn" onClick={() => setOpen(o => !o)} aria-expanded={open}>
            {open ? t['context.hide_summary'] : t['context.show_summary']}
          </button>
        )}
      </div>
      {open && summary && (
        <div className="chat-session-break-handoff">
          {renderSummary ? renderSummary(summary) : <div className="ctx-summary-text">{summary}</div>}
        </div>
      )}
    </div>
  )
}
