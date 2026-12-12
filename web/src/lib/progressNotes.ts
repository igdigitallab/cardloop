// Progress notes in the chat feed.
//
// Between tool calls the current Claude models write a sentence or two about what they found and
// what they do next. The server sends each one as a `text` event flagged `note` (a history row
// made of nothing else carries the same flag). A note is a finished block of its own, so it must
// never be merged into, or replaced by, the text block or tool call that follows it — which is
// what the streaming helpers do with an open bubble.
import type { ChatMessage } from '../types'

/**
 * Add a progress note to the feed as a sealed fragment.
 *
 * The bubble that was open is closed (an empty placeholder is dropped), the note goes in as its
 * own non-streaming fragment, and a fresh empty bubble opens after it for whatever comes next.
 * The run's tags (background run, run id) are carried over from the bubble the note follows.
 */
export function appendNote(messages: ChatMessage[], text: string, nextId: () => string): ChatMessage[] {
  const last = messages[messages.length - 1]
  const lastIsAsst = !!(last && last.role === 'assistant')
  const open = lastIsAsst && last!.streaming
  const tags = lastIsAsst
    ? { ...(last!.bgRun ? { bgRun: true } : {}), ...(last!.runId ? { runId: last!.runId } : {}) }
    : {}
  const emptyOpen = open && !last!.text && last!.tools.length === 0
  const base = emptyOpen
    ? messages.slice(0, -1)
    : open ? [...messages.slice(0, -1), { ...last!, streaming: false }] : messages
  return [
    ...base,
    { id: nextId(), role: 'assistant', text, tools: [], streaming: false, note: true, ...tags },
    { id: nextId(), role: 'assistant', text: '', tools: [], streaming: true, ...tags },
  ]
}

/** The text a "copy" on a turn should take: every fragment's text except the progress notes. */
export function answerText(fragments: ChatMessage[]): string {
  return fragments.filter(f => !f.note).map(f => f.text).filter(Boolean).join('\n\n')
}
