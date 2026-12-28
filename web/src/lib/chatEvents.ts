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
