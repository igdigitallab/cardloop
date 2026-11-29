/** "Log in to this Claude subscription" from anywhere in the cockpit.
 *
 *  The runtime menu, a refused chat send and anything else that knows an account is signed out
 *  call `openAccountLogin(id)`; ONE `AccountLoginHost` (mounted by App and PopoutApp) owns the
 *  dialog. Without a single host, two surfaces could run two sign-ins for the same account and
 *  the server would cancel the first one under the operator. */

export const ACCOUNT_LOGIN_OPEN = 'cops:account-login'
export const ACCOUNT_LOGIN_DONE = 'cops:account-login-done'

export interface AccountLoginRequest {
  account: string
  label?: string
}

export function openAccountLogin(account: string, label?: string): void {
  window.dispatchEvent(new CustomEvent<AccountLoginRequest>(ACCOUNT_LOGIN_OPEN, { detail: { account, label } }))
}

/** Fired after a successful sign-in, so surfaces that showed "signed out" can refetch. */
export function announceAccountLogin(account: string): void {
  window.dispatchEvent(new CustomEvent<AccountLoginRequest>(ACCOUNT_LOGIN_DONE, { detail: { account } }))
}

/** A refused chat send (409) that a sign-in fixes: `{error, login_required: true, account}`. */
export function loginRequiredAccount(body: unknown): string | null {
  const b = body as { login_required?: unknown; account?: unknown } | null
  if (!b || b.login_required !== true) return null
  return typeof b.account === 'string' && b.account ? b.account : null
}

/** What the operator pasted, as the CLI wants it: the browser shows the code with a copy
 *  button, but a hand-selected copy picks up spaces or a line break at the ends. Whitespace
 *  INSIDE is not trimmed away — that is not a code, and the server says so. */
export function cleanLoginCode(raw: string): string {
  return raw.trim()
}
