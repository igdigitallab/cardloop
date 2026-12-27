/** The body of a project-settings save.
 *
 *  The server validates `context_pack_enabled` as a strict boolean and has no stored "inherit"
 *  (null) — yet `GET .../settings` returns null for every project that never chose, and the
 *  Settings tab posts the whole record back. An untouched project therefore 400'd the WHOLE save
 *  ("context_pack_enabled: expected bool"), so nothing on the page could be saved on a default
 *  project.
 *
 *  A null the operator did not touch is left out. A null they DID choose (On/Off -> Inherit) is
 *  still sent, so the server's answer tells them it cannot be stored rather than the choice being
 *  dropped silently. `saved` = the settings as the server last returned them.
 *
 *  The subscription pin is sent only when it was changed here. A pin on a subscription that is turned
 *  off reads as null, and the switch can flip in another window while this page is open: posting the
 *  old value back would erase the pin, or fail the whole save with "account: turned off". */
import type { ProjectSettings } from '../types'

export function projectSettingsPayload(
  next: ProjectSettings,
  saved: Readonly<Pick<ProjectSettings, 'context_pack_enabled' | 'account'>> | null,
): ProjectSettings {
  const out = { ...next }
  const savedNull = saved == null || saved.context_pack_enabled == null
  if (out.context_pack_enabled == null && savedNull) delete out.context_pack_enabled
  if (saved && (out.account ?? null) === (saved.account ?? null)) delete out.account
  return out
}
