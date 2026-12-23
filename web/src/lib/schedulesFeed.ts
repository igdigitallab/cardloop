// The Schedules screen in feed mode (SCHEDULES_FEED): response types and the pure logic —
// sorting, filtering, relative time. Contract: docs/API.md "External feed".
import { t } from '../i18n'

export type FeedStatus = 'ok' | 'error' | 'late' | 'unknown' | 'off'

export interface FeedAi {
  does: string | null
  model: string | null
  via: string | null
  calls_24h: number | null
  last_call: string | null
}

export interface FeedRecord {
  id: string
  title: string
  project: string | null
  host: string | null
  kind: 'schedule' | 'event'
  runner: string | null
  enabled: boolean | null
  when: string | null
  next_run: string | null
  last_run: string | null
  status: FeedStatus
  status_note: string | null
  ai: FeedAi[]
  manage_url: string | null
  logs: string | null
  /** Set on the cockpit's own pending deferred runs, which are listed next to the feed. */
  deferred_id?: string
}

export interface FeedSummary {
  account: string | null
  limits: Array<{ label: string | null; pct: number | null; resets_at: string | null }>
  models: Array<{ tier: string | null; label: string | null }>
  note: string | null
}

export interface FeedResponse {
  mode: 'feed'
  generated_at: string | null
  stale: boolean
  error: string | null
  ai_summary: FeedSummary | null
  dropped: number
  records: FeedRecord[]
}

export interface FeedFilters {
  query: string
  aiOnly: boolean
  project: string
  status: FeedStatus | ''
  problemsOnly: boolean
}

export const FEED_STATUSES: FeedStatus[] = ['ok', 'error', 'late', 'unknown', 'off']

export const isProblem = (r: FeedRecord): boolean => r.status === 'error' || r.status === 'late'

/** A deferred run is a prompt handed to an agent, so it counts as AI without an `ai` entry. */
export const isAi = (r: FeedRecord): boolean => r.ai.length > 0 || !!r.deferred_id

function timeOf(iso: string | null): number {
  const ms = iso ? Date.parse(iso) : NaN
  return Number.isNaN(ms) ? Infinity : ms
}

/** Problems first, then schedules by next run, event-driven records last. */
export function sortRecords(records: FeedRecord[]): FeedRecord[] {
  const group = (r: FeedRecord) => (isProblem(r) ? 0 : r.kind === 'event' ? 2 : 1)
  return [...records].sort((a, b) => {
    const byGroup = group(a) - group(b)
    if (byGroup) return byGroup
    const na = timeOf(a.next_run)
    const nb = timeOf(b.next_run)
    if (na !== nb) return na < nb ? -1 : 1
    // Nothing to order by time: switched-off jobs sink below the rest.
    const byOff = Number(a.status === 'off') - Number(b.status === 'off')
    return byOff || a.title.localeCompare(b.title)
  })
}

function matchesQuery(r: FeedRecord, query: string): boolean {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean)
  if (words.length === 0) return true
  const text = [
    r.id, r.title, r.project, r.host, r.runner, r.when, r.status_note,
    ...r.ai.flatMap(a => [a.does, a.model, a.via]),
  ].filter(Boolean).join('\n').toLowerCase()
  return words.every(w => text.includes(w))
}

/** Every filter except the status/problems pair — what the "Problems (n)" count is taken over. */
export function filterScope(records: FeedRecord[], f: FeedFilters): FeedRecord[] {
  return records.filter(r =>
    (!f.aiOnly || isAi(r)) &&
    (!f.project || r.project === f.project) &&
    matchesQuery(r, f.query))
}

export function filterRecords(records: FeedRecord[], f: FeedFilters): FeedRecord[] {
  return filterScope(records, f).filter(r =>
    (!f.status || r.status === f.status) &&
    (!f.problemsOnly || isProblem(r)))
}

function duration(ms: number): string {
  const min = Math.floor(ms / 60_000)
  if (min < 60) return `${min} ${t['schedules.unit_min']}`
  const h = Math.floor(min / 60)
  if (h < 24) {
    const rest = min % 60
    return `${h} ${t['schedules.unit_hour']}${rest ? ` ${rest} ${t['schedules.unit_min']}` : ''}`
  }
  const d = Math.floor(h / 24)
  const rest = h % 24
  return `${d} ${t['schedules.unit_day']}${rest && d < 7 ? ` ${rest} ${t['schedules.unit_hour']}` : ''}`
}

/** "5 min ago" / "in 3 h 20 min" / "just now"; null when there is no usable time. */
export function relativeTime(iso: string | null, now: number): string | null {
  const ms = iso ? Date.parse(iso) : NaN
  if (Number.isNaN(ms)) return null
  const diff = ms - now
  if (Math.abs(diff) < 60_000) return t['schedules.just_now']
  const template = diff < 0 ? t['schedules.ago'] : t['schedules.in']
  return template.replace('{d}', duration(Math.abs(diff)))
}

export function exactTime(iso: string | null): string {
  const ms = iso ? Date.parse(iso) : NaN
  return Number.isNaN(ms) ? '' : new Date(ms).toLocaleString()
}

export function limitLevel(pct: number | null): 'ok' | 'warn' | 'crit' | 'none' {
  if (pct === null) return 'none'
  return pct >= 90 ? 'crit' : pct >= 70 ? 'warn' : 'ok'
}

export const isHttpUrl = (s: string): boolean => /^https?:\/\/\S+$/i.test(s)
