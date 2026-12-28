/** Small rules of the chat's event handling, kept out of the component so they can be tested. */

/** `run_id` of the artificial `run_end` the activity bus sends when a hidden tab comes back
 *  (hooks/useProjectActivity): "re-read, events were missed". No run ended. */
export const SSE_CATCH_UP_RUN_ID = 'sse-catch-up'

/** While this tab streams its own turn the nudge is ignored: handled as a real `run_end` it would
 *  remove the run bar and end the compaction state for good. */
export function isDroppedCatchUp(evt: object, streaming: boolean): boolean {
  return streaming && (evt as { run_id?: unknown }).run_id === SSE_CATCH_UP_RUN_ID
}

/** The queue strip with `item` in it once: a queue read may have fetched it before the send's
 *  own answer arrived. */
export function addQueueItem<T extends { id: string }>(items: T[], item: T): T[] {
  return items.some(other => other.id === item.id) ? items : [...items, item]
}

/** Which queued messages Stop drops: the ones of this chat. The strip lists the whole project's
 *  queue, and a message another chat waits with is not part of what is being stopped. An item that
 *  names no chat runs on the one in view. */
export function queueAfterStop<T extends { chat_id?: string }>(
  items: T[], chatId: string,
): { dropped: T[]; kept: T[] } {
  const mine = (item: T) => !item.chat_id || item.chat_id === chatId
  return { dropped: items.filter(mine), kept: items.filter(item => !mine(item)) }
}

/** What `openQueuedTurn` reads of a feed row. */
export interface BubbleRow {
  id: string
  role: string
  text: string
  /** The id the client gave this send (`msg_id` on the wire). */
  msgId?: string
  runId?: string
  queued?: boolean
  streaming?: boolean
  tools?: readonly unknown[]
}

/** `run_start` of a message this tab already shows as a bubble, found by its id wherever it is and
 *  whatever its mark: the bubble goes right above its answer. A direct send's own pair only learns
 *  its run; a queued one that the running answer has flowed past moves to the end. Null = no id or
 *  no such bubble (the caller falls back to matching by text). */
export function openQueuedTurn<T extends BubbleRow>(
  rows: T[], run: { msgId?: string | null; prompt?: string; runId?: string },
  opts: { ownPlaceholderId: string | null; close: (rows: T[]) => T[]; answer: () => T },
): T[] | null {
  if (!run.msgId) return null
  const at = rows.findIndex(r => r.role === 'user' && r.msgId === run.msgId)
  if (at < 0) return null
  const bubble = rows[at]
  if (run.runId && bubble.runId === run.runId) return rows
  const tag = run.runId ? { runId: run.runId } : {}
  // an edited queued message runs with the edited text
  const opened: T = { ...bubble, ...tag, queued: false, text: run.prompt || bubble.text }
  const next = rows[at + 1]
  const own = next && at + 2 === rows.length && next.role === 'assistant'
    && (next.id === opts.ownPlaceholderId || (!!next.streaming && !next.text && !next.tools?.length))
  if (own) return [...rows.slice(0, at), opened, { ...next, ...tag }]
  return [...opts.close([...rows.slice(0, at), ...rows.slice(at + 1)]), opened, { ...opts.answer(), ...tag }]
}

/** Is this user bubble of `chatId` still waiting in the queue? By its id where both sides have one.
 *  The queue is the project's: another chat's "continue" says nothing about this one's. */
export function isStillQueued(
  row: { text: string; msgId?: string }, items: readonly { text: string; msg_id?: string; chat_id?: string }[],
  chatId = '',
): boolean {
  return items.some(item => (!item.chat_id || !chatId || item.chat_id === chatId)
    && (row.msgId && item.msg_id ? item.msg_id === row.msgId : item.text === row.text))
}

/** The "carried over from previous session" summary to show in `chatId`: the project has one slot
 *  and it belongs to one chat. An owner nobody recorded is shown everywhere, as before. */
export function handoffCard(
  live: { pending_handoff?: string | null; pending_handoff_chat_id?: string | null }, chatId: string,
): string | null {
  const owner = live.pending_handoff_chat_id
  return owner && chatId && owner !== chatId ? null : live.pending_handoff ?? null
}
