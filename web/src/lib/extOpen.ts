/**
 * Deep link for an outside system (a CRM): `/?open=<key>[&archetype=][&slug=][&name=][&embed=1]`.
 *
 * After sign-in the page asks `POST /api/projects/open` for the project bound to <key> (creating
 * it on first use), then swaps its own address for `/?popout=<id>[&embed=1]` so a reload does not
 * send the request again. The address is NOT touched before that succeeds: it has to survive the
 * sign-in screen (not signed in -> sign in -> the open request still runs).
 */
import { parseEmbed, popoutUrl } from './popout'

export const OPEN_PARAM = 'open'

export interface OpenParams {
  key: string
  archetype: string | null
  slug: string | null
  name: string | null
  embed: boolean
}

/** Parse `location.search`; null when this is not an open link (a blank key is not one). */
export function parseOpenParams(search: string): OpenParams | null {
  const p = new URLSearchParams(search)
  const key = (p.get(OPEN_PARAM) || '').trim()
  if (!key) return null
  const opt = (name: string) => (p.get(name) || '').trim() || null
  return { key, archetype: opt('archetype'), slug: opt('slug'), name: opt('name'), embed: parseEmbed(search) }
}

/** JSON body for POST /api/projects/open — only the fields the link actually carried. */
export function openRequestBody(o: OpenParams): Record<string, string> {
  const body: Record<string, string> = { key: o.key }
  if (o.archetype) body.archetype = o.archetype
  if (o.slug) body.slug = o.slug
  if (o.name) body.name = o.name
  return body
}

/** The address that replaces the open link once the project is known. */
export function openedUrl(projectId: string, embed: boolean): string {
  return popoutUrl(projectId, null, embed)
}

/** Address of the same project in the full (not embedded) view — the "Open in cockpit" link. */
export function cockpitUrl(projectId: string): string {
  return popoutUrl(projectId)
}

/** Group to assign after the open call: only for a project that was just created. */
export function groupToAssign(res: { created: boolean; group?: string | null }): string | null {
  return res.created && res.group ? res.group : null
}
