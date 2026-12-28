/** Which live events of the activity stream the Activity feed takes in.
 *
 *  The stream also carries what is no row of a timeline: meter readings, text deltas and
 *  compaction events (keyed by `type`, with no `kind` at all, so they drew blank rows) and UI
 *  signals that would show as a bare key. Only a kind the feed describes may enter. */

export const TIMELINE_KINDS: ReadonlySet<string> = new Set([
  'run_start', 'run_end', 'tool', 'text', 'context_pack', 'session_rotated', 'auto_rotated', 'session_compacted',
])

export function isTimelineEvent(event: object): boolean {
  const kind = (event as { kind?: unknown }).kind
  return typeof kind === 'string' && TIMELINE_KINDS.has(kind)
}
