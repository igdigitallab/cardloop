// Scrolling a chat back past the hydrated window (GET session-history: `idx`, `before`, `since`,
// `prev_session`).
//
// The feed shows the last 100 messages of a session; pages above them are fetched by message
// position and kept APART from the chat's `messages`, because every hydrate (mount, tab switch,
// reconnect, end of a turn) replaces `messages` wholesale. Once pages are loaded, a hydrate asks
// for `since` = the message right after them, so the window grows instead of sliding away and
// leaving a gap between the pages and the live tail.
//
// Past a session's first message the feed carries on into the session it continued from after a
// context reset: a `session_break` row marks the reset, the previous session's pages go above it,
// and so on back. Every scroll-back row carries the session it came from (`sid`); the rows after
// the last break belong to the window's own session.
import type { ChatMessage, HistoryMessage, PrevSession, SessionHistoryResponse } from '../types'
import { compactionFromHistory, isCompactCommand } from './compaction'
import { continuityId, providerShort } from './providers'

/** Codex writes commentary and compactions before its turn ends. Return the history to keep
 *  below the live replay, or null if there is no matching, unfinished turn. */
export function beforeCodexReplay(history: readonly HistoryMessage[], prompt: string,
                                  events: readonly Record<string, unknown>[]): readonly HistoryMessage[] | null {
  const user = history.findLastIndex(m => m.role === 'user' && !m.steered)
  if (!prompt || user < 0 || history[user].text.trim() !== prompt || user === history.length - 1) return null
  const tail = history.slice(user + 1)
  if (tail.some(m => m.note === false)) return null  // explicit final_answer
  const rows = events.filter(e => e.type === 'text' || e.type === 'compact' || e.kind === 'steer')
  const matches = (m: HistoryMessage, row: Record<string, unknown>) => {
    if (m.role === 'compact') return !!m.uuid && row.type === 'compact' && row.item_id === m.uuid
    if (m.role === 'user') return row.kind === 'steer' && row.text === m.text
    return row.type === 'text' && row.text === m.text
  }
  // A long turn can roll the start out of the ring buffer. Retain its earlier known notes.
  let keep = 0
  if (events[0]?.kind !== 'run_start') {
    const first = rows.length ? tail.findIndex(m => matches(m, rows[0])) : -1
    keep = first < 0 ? tail.length : first
    if (tail.slice(0, keep).some(m => m.role === 'assistant' && !m.note)) return null
  }
  // History may be ahead of /live. The stream will deliver a pending note after the cursor.
  // An unmarked message from an older server needs an exact match to rule out a final answer.
  const covered = tail.slice(keep).every((m, i) => rows[i] ? matches(m, rows[i]) : m.note || m.steered)
  return covered ? history.slice(0, user + 1 + keep) : null
}

/** History rows as feed rows. Rows of an earlier session (scrolled back past a reset) carry its
 *  id so positions cannot collide. */
export function historyToMessages(items: readonly HistoryMessage[], otherSession?: string): ChatMessage[] {
  const out: ChatMessage[] = []
  const prefix = otherSession ? `hist-${otherSession.slice(0, 12)}-` : 'hist-'
  // Inside the output of a `/compact` turn, whose prompt is not drawn.
  let compactTurn = false
  items.forEach((m, i) => {
    if (m.role === 'user') {
      compactTurn = isCompactCommand(m.text)
      if (compactTurn) return
    }
    const msg: ChatMessage = {
      // The feed position keeps an id stable across hydrates and unique across pages.
      id: `${prefix}${m.idx ?? i}`, role: m.role, text: m.text, tools: m.tools, streaming: false,
      ...(m.idx != null ? { idx: m.idx } : {}),
      ...(m.uuid ? { uuid: m.uuid } : {}),
      ...(m.ts != null ? { ts: m.ts } : {}),
      ...(m.note ? { note: true } : {}),
      ...(m.role === 'compact' ? { compaction: compactionFromHistory(m) } : {}),
      ...(compactTurn && m.role === 'assistant' ? { compactTurn: true } : {}),
    }
    // The transcript logs one line per raw model turn, so a no-narration tool chain
    // (call → result → call, with no text in between) becomes several adjacent
    // assistant lines here. Live streaming already folds those into one bubble
    // (appendChunk keeps appending to the open bubble while its text is empty) —
    // mirror that same rule here so a reload doesn't fragment the identical chain
    // into several single-tool bubbles the tool-group spoiler can't collapse.
    // Requiring the previous bubble to already carry a tool (not just text) keeps
    // this from swallowing an unrelated tool call that follows a narrated remark.
    const prev = out[out.length - 1]
    if (prev && prev.role === 'assistant' && msg.role === 'assistant' &&
        msg.text === '' && msg.tools.length > 0 && prev.tools.length > 0) {
      prev.tools = [...prev.tools, ...msg.tools]
      return
    }
    out.push(msg)
  })
  return out
}

/** The session and reader (`feed_id`) of the last adopted history window. */
export interface FeedSource { sid: string | null; feed: string | null }

/** The server reads the SAME session from another source now (a compacted Grok session): row ids
 *  and positions changed, so pages loaded from the old one no longer fit. */
export function feedSwitched(before: FeedSource, sid: string | null, feed: string | null | undefined): boolean {
  return !!feed && !!before.feed && before.sid === sid && before.feed !== feed
}

/** Each history reader returns its own id. An adapter's session_id is always null. */
export function historyId(res: SessionHistoryResponse): string | null {
  return continuityId({ ...res })
}

export const OLDER_PAGE = 100

/** Start loading the next page when the feed is scrolled this close to its top (px). */
export const OLDER_TRIGGER_PX = 600

/** What to fetch next above everything loaded. */
export type OlderStep =
  | { kind: 'page'; sid: string; before: number }
  | { kind: 'prev'; from: string | null; prev: PrevSession }
  | null

/** `prev_session` as far as it is known: undefined = not asked yet, null = nothing above. */
export type PrevOf = (sid: string | null) => PrevSession | null | undefined

function lastBreak(older: ChatMessage[]): number {
  for (let i = older.length - 1; i >= 0; i--) if (older[i].role === 'session_break') return i
  return -1
}

function crossInto(from: string | null, older: ChatMessage[], prevOf: PrevOf): OlderStep {
  const prev = prevOf(from)
  if (!prev || prev.session_id === from) return null
  // A link back into a session already on screen would loop forever.
  if (older.some(m => m.sid === prev.session_id || m.sessionBreak?.prev.session_id === prev.session_id
    || m.sessionBreak?.next === prev.session_id)) return null
  return { kind: 'prev', from, prev }
}

/**
 * The next thing to fetch above everything shown: a page of the topmost session, or — at a
 * session's first message — the session before it. `windowStart` is the first position of the
 * hydrated window: 0 when that window is empty, null when its positions are unknown.
 */
export function nextOlder(older: ChatMessage[], windowSid: string | null, windowStart: number | null,
                          prevOf: PrevOf): OlderStep {
  const top = older[0]
  if (top) {
    if (top.role === 'session_break') {
      const prev = top.sessionBreak?.prev
      // An unreadable previous session ends the feed; an empty one is crossed straight away.
      return prev && prev.available ? crossInto(prev.session_id, older, prevOf) : null
    }
    if (top.idx == null || !top.sid) return null
    return top.idx > 0 ? { kind: 'page', sid: top.sid, before: top.idx } : crossInto(top.sid, older, prevOf)
  }
  if (windowStart == null) return null
  if (windowStart > 0) return windowSid ? { kind: 'page', sid: windowSid, before: windowStart } : null
  return crossInto(windowSid, older, prevOf)
}

/** `since` for a hydrate: the position right after the loaded pages of the window's own session,
 *  or its first message when only earlier sessions are loaded above it. */
export function sinceFor(older: ChatMessage[]): number | undefined {
  if (!older.length) return undefined
  const b = lastBreak(older)
  if (b === older.length - 1) return 0
  const last = older[older.length - 1].idx
  return last != null ? last + 1 : undefined
}

/**
 * The loaded rows that still sit directly above a freshly hydrated window that starts at
 * `windowStart`. Another session, a window without positions or a gap (the server
 * fell back to the tail) drops them all; an overlap keeps only what is above the window. Earlier
 * sessions stay only while the window's own rows reach its first message.
 */
export function olderAfterHydrate(older: ChatMessage[], windowStart: number | null,
                                  sameSession: boolean): ChatMessage[] {
  if (!older.length) return older
  if (!sameSession || windowStart == null) return []
  const b = lastBreak(older)
  const own = older.slice(b + 1)
  if (!own.length) return windowStart === 0 ? older : []
  const last = own[own.length - 1].idx
  if (last == null) return []
  if (last + 1 === windowStart) return older
  if (last + 1 > windowStart) {
    const kept = own.filter(m => m.idx != null && m.idx < windowStart)
    return kept.length || windowStart === 0 ? [...older.slice(0, b + 1), ...kept] : []
  }
  return []
}

/**
 * Does a hydrate with no session before (`priorSid` null: the chat had just been reset) continue
 * the same feed? Yes when the new session names the same predecessor as the break the pages end
 * on — the first turn after a reset must not throw away the session shown above it.
 */
export function continuesAfterReset(older: ChatMessage[], priorSid: string | null,
                                    prev: PrevSession | null | undefined): boolean {
  if (priorSid != null || !prev || !older.length) return false
  const tail = older[older.length - 1]
  return tail.role === 'session_break' && tail.sessionBreak?.prev.session_id === prev.session_id
}

/** The row that marks a context reset between `prev` and the session after it. */
export function breakRow(from: string | null, prev: PrevSession): ChatMessage {
  return {
    id: `break-${prev.session_id}`, role: 'session_break', text: '', tools: [], streaming: false,
    sessionBreak: { prev, next: from },
    ...(prev.at != null ? { ts: Math.round(prev.at * 1000) } : {}),
  }
}

/** One line on what reset the context, e.g. "Auto-rotation at 752K tokens". */
export function breakReason(prev: PrevSession): string {
  if (prev.provider && prev.next_provider && prev.provider !== prev.next_provider) {
    const change = `${providerShort(prev.provider)} → ${providerShort(prev.next_provider)}`
    return prev.trigger === 'switch' ? change : `${change} · ${resetReason(prev)}`
  }
  return resetReason(prev)
}

function resetReason(prev: PrevSession): string {
  if (prev.trigger === 'auto') {
    return prev.context_tokens
      ? `Auto-rotation at ${Math.round(prev.context_tokens / 1000)}K tokens`
      : 'Auto-rotation'
  }
  if (prev.trigger === 'subscription') return 'Subscription changed'
  if (prev.trigger === 'manual') return 'Session reset by hand'
  if (prev.trigger === 'new') return 'New session started from the session menu'
  return 'Context reset'
}
