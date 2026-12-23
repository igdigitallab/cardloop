import { useEffect, useState, type KeyboardEvent, type MouseEvent } from 'react'
import { t } from '../i18n'
import {
  FEED_STATUSES, exactTime, filterRecords, filterScope, isHttpUrl, isProblem, limitLevel,
  relativeTime, sortRecords,
  type FeedFilters, type FeedRecord, type FeedResponse, type FeedStatus, type FeedSummary,
} from '../lib/schedulesFeed'
import { readLS, writeLS } from '../lib/storage'

const LS_AI_ONLY = 'cops.schedulesAiOnly'
const RELOAD_MS = 60_000
const DASH = '—'

const STATUS_LABEL: Record<FeedStatus, string> = {
  ok: t['schedules.status_ok'],
  error: t['schedules.status_error'],
  late: t['schedules.status_late'],
  unknown: t['schedules.status_unknown'],
  off: t['schedules.status_off'],
}

interface Props {
  data: FeedResponse
  loadError: string | null
  investigatingId: string | null
  cancellingId: string | null
  onReload: () => Promise<void>
  onInvestigate: (id: string) => void
  onCancel: (id: string, deferredId: string) => void
  onToast: (message: string) => void
}

/** Relative time; the exact one on hover, or on tap where there is no hover. */
function Time({ iso, now }: { iso: string | null; now: number }) {
  const [exact, setExact] = useState(false)
  const relative = relativeTime(iso, now)
  if (relative === null) return <span className="sched-dim">{DASH}</span>
  const toggle = (e: MouseEvent) => { e.stopPropagation(); setExact(v => !v) }
  return (
    <button type="button" className="sched-time" title={exactTime(iso)} onClick={toggle}>
      {exact ? exactTime(iso) : relative}
    </button>
  )
}

function Summary({ summary, now }: { summary: FeedSummary; now: number }) {
  return (
    <section className="sched-summary">
      {summary.account && (
        <div className="sched-account">
          <span className="sched-dim">{t['schedules.ai_runs_on']}</span> <strong>{summary.account}</strong>
        </div>
      )}
      {summary.limits.length > 0 && (
        <div className="sched-limits">
          {summary.limits.map((limit, i) => (
            <div key={i} className={`sched-limit is-${limitLevel(limit.pct)}`}>
              <div className="sched-limit-line">
                <span>{limit.label ?? DASH}</span>
                <strong>{limit.pct === null ? DASH : `${Math.round(limit.pct)}%`}</strong>
              </div>
              <div className="sched-limit-bar">
                <div style={{ width: `${Math.min(100, Math.max(0, limit.pct ?? 0))}%` }} />
              </div>
              {limit.resets_at && (
                <div className="sched-limit-reset" title={exactTime(limit.resets_at)}>
                  {t['schedules.resets']} {relativeTime(limit.resets_at, now)}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
      {summary.models.length > 0 && (
        <div className="sched-models">
          {summary.models.map((model, i) => (
            <span key={i} className="sched-chip">
              {model.tier && <span className="sched-dim">{model.tier} </span>}
              {model.label ?? DASH}
            </span>
          ))}
        </div>
      )}
      {summary.note && <div className="sched-summary-note">{summary.note}</div>}
    </section>
  )
}

function Details({ record, now, props }: { record: FeedRecord; now: number; props: Props }) {
  const { logs } = record
  const copyLogs = async () => {
    try {
      await navigator.clipboard.writeText(logs ?? '')
      props.onToast(t['schedules.copied'])
    } catch {
      props.onToast(t['schedules.copy_failed'])
    }
  }
  return (
    <div className="sched-details" onClick={e => e.stopPropagation()}>
      {record.ai.length > 0 && (
        <ul className="sched-ai-detail">
          {record.ai.map((a, i) => (
            <li key={i}>
              <div>{a.does ?? DASH}</div>
              <div className="sched-dim">
                {[a.model, a.via].filter(Boolean).join(' · ')}
                {a.calls_24h !== null && ` · ${a.calls_24h} ${t['schedules.calls_24h']}`}
                {a.last_call && <> · {t['schedules.last_call']} <Time iso={a.last_call} now={now} /></>}
              </div>
            </li>
          ))}
        </ul>
      )}
      <dl>
        <dt>{t['schedules.runner']}</dt><dd>{record.runner ?? DASH}</dd>
        <dt>{t['schedules.host']}</dt><dd>{record.host ?? DASH}</dd>
        <dt>{t['schedules.col_last_run']}</dt><dd>{exactTime(record.last_run) || DASH}</dd>
        <dt>{t['schedules.col_next_run']}</dt><dd>{exactTime(record.next_run) || DASH}</dd>
        <dt>ID</dt><dd><code>{record.id}</code></dd>
        {logs && (
          <>
            <dt>{t['schedules.logs']}</dt>
            <dd className="sched-logs">
              {isHttpUrl(logs)
                ? <a href={logs} target="_blank" rel="noopener noreferrer">{logs}</a>
                : <code>{logs}</code>}
              <button type="button" className="btn btn-secondary sched-btn" onClick={copyLogs}>
                {t['schedules.copy']}
              </button>
            </dd>
          </>
        )}
      </dl>
      {!record.deferred_id && (
        <div className="sched-actions">
          {record.manage_url && (
            <a className="btn btn-secondary sched-btn" href={record.manage_url}
               target="_blank" rel="noopener noreferrer">
              {t['schedules.open_scheduler']}
            </a>
          )}
          <button
            type="button"
            className="btn btn-secondary sched-btn"
            disabled={props.investigatingId === record.id}
            title={t['schedules.investigate_title']}
            onClick={() => props.onInvestigate(record.id)}
          >
            {props.investigatingId === record.id ? t['schedules.investigating'] : t['schedules.investigate']}
          </button>
        </div>
      )}
    </div>
  )
}

function Row({ record, now, open, onToggle, props }: {
  record: FeedRecord; now: number; open: boolean; onToggle: () => void; props: Props
}) {
  const { deferred_id: deferredId } = record
  const stop = (e: MouseEvent | KeyboardEvent) => e.stopPropagation()
  const classes = [
    'sched-row',
    open ? 'is-open' : '',
    isProblem(record) ? `is-${record.status}` : '',
    record.status === 'off' ? 'is-off' : '',
  ].filter(Boolean).join(' ')
  return (
    <div className={classes} onClick={onToggle}>
      <div className="sched-cols">
        <div className="sched-c-title">
          {/* The keyboard way in: the click bubbles to the row. */}
          <button type="button" className="sched-title" aria-expanded={open}>{record.title}</button>
          {record.project && <span className="sched-project">{record.project}</span>}
          {deferredId && (
            <button
              type="button"
              className="btn btn-secondary sched-btn sched-cancel"
              disabled={props.cancellingId === record.id}
              title={t['schedules.deferred_cancel_title']}
              onClick={e => { stop(e); props.onCancel(record.id, deferredId) }}
            >
              {props.cancellingId === record.id
                ? t['schedules.deferred_cancelling']
                : t['schedules.deferred_cancel']}
            </button>
          )}
        </div>
        <div className="sched-c-when">{record.when ?? <span className="sched-dim">{DASH}</span>}</div>
        <div className="sched-c-ai">
          {record.ai.map((a, i) => (
            <div key={i} className="sched-ai">
              <span className="sched-ai-model">{a.model ?? t['schedules.ai_unnamed']}</span>
              {a.via && <span className="sched-dim"> {a.via}</span>}
              {a.calls_24h !== null && (
                <span className="sched-calls">{a.calls_24h} {t['schedules.calls_24h']}</span>
              )}
            </div>
          ))}
          {record.ai.length === 0 && (
            deferredId
              ? <span className="sched-ai-model">{t['schedules.ai_deferred']}</span>
              : <span className="sched-dim sched-no-ai">{DASH}</span>
          )}
        </div>
        <div className="sched-c-last" data-label={t['schedules.col_last_run']}>
          <Time iso={record.last_run} now={now} />
        </div>
        <div className="sched-c-next" data-label={t['schedules.col_next_run']}>
          <Time iso={record.next_run} now={now} />
        </div>
        <div className="sched-c-status">
          <span className={`sched-badge is-${record.status}`}>{STATUS_LABEL[record.status]}</span>
          {record.status_note && <span className="sched-note">{record.status_note}</span>}
        </div>
      </div>
      {open && <Details record={record} now={now} props={props} />}
    </div>
  )
}

export function SchedulesFeed(props: Props) {
  const { data, loadError, onReload } = props
  const [now, setNow] = useState(() => Date.now())
  const [openId, setOpenId] = useState<string | null>(null)
  const [refreshing, setRefreshing] = useState(false)
  const [filters, setFilters] = useState<FeedFilters>(() => ({
    query: '', aiOnly: readLS(LS_AI_ONLY, false), project: '', status: '', problemsOnly: false,
  }))
  const patch = (p: Partial<FeedFilters>) => setFilters(f => ({ ...f, ...p }))

  // The writer refreshes the file every few minutes: keep up with it, and keep "ago" honest.
  useEffect(() => {
    const tick = () => {
      if (document.hidden) return
      setNow(Date.now())
      void onReload()
    }
    const timer = setInterval(tick, RELOAD_MS)
    document.addEventListener('visibilitychange', tick)
    return () => {
      clearInterval(timer)
      document.removeEventListener('visibilitychange', tick)
    }
  }, [onReload])
  useEffect(() => { setNow(Date.now()) }, [data])

  const refresh = () => {
    setRefreshing(true)
    void onReload().finally(() => setRefreshing(false))
  }

  const rows = sortRecords(filterRecords(data.records, filters))
  const problemCount = filterScope(data.records, filters).filter(isProblem).length
  const projects = Array.from(new Set(
    [...data.records.map(r => r.project), filters.project].filter(Boolean) as string[],
  )).sort()

  return (
    <div className="sched">
      <header className="sched-head">
        <h2>{t['schedules.title']}</h2>
        {data.generated_at && (
          <span className="sched-dim" title={exactTime(data.generated_at)}>
            {t['schedules.updated']} {relativeTime(data.generated_at, now)}
          </span>
        )}
        <button type="button" className="btn btn-secondary sched-btn" onClick={refresh} disabled={refreshing}>
          {t['schedules.refresh']}
        </button>
      </header>

      <div className="sched-scroll">
        {loadError && <div className="sched-banner is-error" role="alert">{loadError}</div>}
        {data.error && (
          <div className="sched-banner is-error" role="alert">
            {t['schedules.feed_unreadable']}: {data.error}
          </div>
        )}
        {data.stale && (
          <div className="sched-banner is-warn" role="alert">
            {data.generated_at
              ? t['schedules.feed_stale'].replace('{ago}', relativeTime(data.generated_at, now) ?? DASH)
              : t['schedules.feed_undated']}
          </div>
        )}
        {data.dropped > 0 && (
          <div className="sched-banner is-warn">
            {t['schedules.feed_dropped'].replace('{n}', String(data.dropped))}
          </div>
        )}

        {data.ai_summary && <Summary summary={data.ai_summary} now={now} />}

        <div className="sched-filters">
          <input
            type="search"
            className="sched-search"
            placeholder={t['schedules.search']}
            aria-label={t['schedules.search']}
            value={filters.query}
            onChange={e => patch({ query: e.target.value })}
          />
          <button
            type="button"
            className={`sched-toggle${filters.aiOnly ? ' active' : ''}`}
            aria-pressed={filters.aiOnly}
            onClick={() => { writeLS(LS_AI_ONLY, !filters.aiOnly); patch({ aiOnly: !filters.aiOnly }) }}
          >
            {t['schedules.ai_only']}
          </button>
          <button
            type="button"
            className={`sched-toggle${filters.problemsOnly ? ' active' : ''}${problemCount ? ' has-problems' : ''}`}
            aria-pressed={filters.problemsOnly}
            onClick={() => patch({ problemsOnly: !filters.problemsOnly, status: '' })}
          >
            {t['schedules.problems']} <span className="sched-count">{problemCount}</span>
          </button>
          <select
            value={filters.project}
            aria-label={t['schedules.col_project']}
            onChange={e => patch({ project: e.target.value })}
          >
            <option value="">{t['schedules.filter_all_projects']}</option>
            {projects.map(p => <option key={p} value={p}>{p}</option>)}
          </select>
          <select
            value={filters.status}
            aria-label={t['schedules.col_status']}
            onChange={e => patch({ status: e.target.value as FeedStatus | '', problemsOnly: false })}
          >
            <option value="">{t['schedules.filter_all_statuses']}</option>
            {FEED_STATUSES.map(s => <option key={s} value={s}>{STATUS_LABEL[s]}</option>)}
          </select>
          <span className="sched-dim sched-total">{t['schedules.shown'].replace('{n}', String(rows.length))}</span>
        </div>

        {rows.length === 0 ? (
          <div className="sched-empty">
            {data.records.length === 0 ? t['schedules.empty'] : t['schedules.no_match']}
          </div>
        ) : (
          <div className="sched-list">
            <div className="sched-cols sched-colhead">
              <div>{t['schedules.col_title']}</div>
              <div>{t['schedules.col_when']}</div>
              <div>{t['schedules.col_ai']}</div>
              <div>{t['schedules.col_last_run']}</div>
              <div>{t['schedules.col_next_run']}</div>
              <div>{t['schedules.col_status']}</div>
            </div>
            {rows.map(record => (
              <Row
                key={record.id}
                record={record}
                now={now}
                open={openId === record.id}
                onToggle={() => setOpenId(id => (id === record.id ? null : record.id))}
                props={props}
              />
            ))}
          </div>
        )}
      </div>
    </div>
  )
}
