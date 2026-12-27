/** spec-099 A2: the context meter of a chat that runs on the local backend. */

type BackendModel = { value: string; context_window?: number }

/** Meter colours for a local chat, as fractions of the window. The cloud thresholds are COST
 *  thresholds (absolute token counts) and mean nothing where a token is free; these say how close
 *  the model is to compacting its own history. */
export const LOCAL_WARN_AT = 0.6
export const LOCAL_WARN_RED = 0.75

/** Windows seen so far on this page. The box leaving (its GPU goes to another stack) empties the
 *  registry row, which is a normal state; the chat's window does not change because of it. */
const seen = new Map<string, number>()

/** The window of the local model a chat runs on. `undefined` = not a local chat (no backend row);
 *  `null` = local, but nobody has stated its window yet — shown as unknown, never as a guess. */
export function localContextWindow(
  isLocal: boolean, models: readonly BackendModel[] | undefined, model: string,
): number | null | undefined {
  if (!isLocal) return undefined
  const w = models?.find(m => m.value === model)?.context_window
  if (typeof w === 'number' && w > 0) seen.set(model, w)
  return seen.get(model) ?? null
}
