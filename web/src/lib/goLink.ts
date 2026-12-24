/**
 * Deep link into the cockpit: `/?go=<projectId>[&session=<Claude session id or its beginning>]`.
 *
 * Meant for messages other tools send (an alert in a messenger): one tap lands on the project,
 * and with `session` on a chat that continues exactly that conversation. The link reaches the
 * page two ways — as its address (a browser, or the app's first load) and as a `cops:intent`
 * event of kind `link` from the Android app (native MainActivity), which must not reload a
 * cockpit that is already open.
 *
 * Unlike `/?open=` (lib/extOpen.ts) it opens the full cockpit and never creates a project.
 */
export const GO_PARAM = 'go'
const SESSION_PARAM = 'session'

export interface GoTarget {
  projectId: string
  sessionId: string | null
}

/** Parse `location.search`; null when this is not a go link. */
export function parseGo(search: string): GoTarget | null {
  const p = new URLSearchParams(search)
  const projectId = (p.get(GO_PARAM) || '').trim()
  if (!projectId) return null
  return { projectId, sessionId: (p.get(SESSION_PARAM) || '').trim() || null }
}

/** Same, from a whole address (what the Android app hands over). */
export function parseGoUrl(url: string): GoTarget | null {
  try { return parseGo(new URL(url).search) } catch { return null }
}

/** The address without the link's own parameters, so a reload does not open it again. */
export function stripGo(path: string, search: string, hash: string): string {
  const p = new URLSearchParams(search)
  p.delete(GO_PARAM)
  p.delete(SESSION_PARAM)
  const rest = p.toString()
  return `${path}${rest ? `?${rest}` : ''}${hash}`
}

/**
 * Run `fn`, again after a pause when the network or the server failed (never when the server
 * answered "no"). A tap on a message wakes the phone's app and its connection at the same moment,
 * so the very first request is the one most likely to fail.
 */
export async function withRetry<T>(fn: () => Promise<T>, pauses: readonly number[] = [700, 2000]): Promise<T> {
  for (const ms of pauses) {
    try {
      return await fn()
    } catch (e) {
      const status = (e as { status?: number } | null)?.status
      if (status !== undefined && status < 500) throw e
    }
    await new Promise(resolve => setTimeout(resolve, ms))
  }
  return fn()
}
