/** Sign a Claude subscription in without a terminal.
 *
 *  The server runs the CLI's own `claude auth login` in that account's config dir; this dialog
 *  is only its screen: (1) open the sign-in page it printed, (2) paste back the code the
 *  browser shows. The CLI exchanges the code and writes the credentials exactly where a
 *  terminal login would. A wrong or reused code ends that CLI run, so "Try again" asks the
 *  server for a FRESH link — re-submitting to the old one could never succeed. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { api, apiErrorMessage, type AccountLoginSession } from '../api'
import { Modal, ModalHead } from './Modal'
import {
  ACCOUNT_LOGIN_OPEN, announceAccountLogin, cleanLoginCode, openSubscriptions, type AccountLoginRequest,
} from '../lib/accountLogin'
import { refreshRuntimeStatus, useRuntimeProviders } from '../lib/runtimeStatus'

type Phase = 'starting' | 'waiting' | 'exchanging' | 'done' | 'failed'

export function AccountLoginDialog({ account, label, onClose }: {
  account: string
  label?: string
  onClose: () => void
}) {
  const [phase, setPhase] = useState<Phase>('starting')
  const [session, setSession] = useState<AccountLoginSession | null>(null)
  const [code, setCode] = useState('')
  const [error, setError] = useState('')
  const [email, setEmail] = useState('')
  const [sharedWith, setSharedWith] = useState('')
  const [opened, setOpened] = useState(false)
  const [copied, setCopied] = useState(false)
  const loginIdRef = useRef<string | null>(null)
  const phaseRef = useRef<Phase>('starting')
  phaseRef.current = phase
  const codeRef = useRef<HTMLInputElement>(null)
  const name = label || account
  const severalAccounts = (useRuntimeProviders().find(p => p.provider === 'claude')?.accounts?.length ?? 0) > 1

  const start = useCallback(async () => {
    setPhase('starting'); setError(''); setCode(''); setOpened(false); setSession(null)
    try {
      const s = await api.accountLoginStart(account)
      loginIdRef.current = s.login_id
      setSession(s)
      setPhase('waiting')
    } catch (e) {
      setError(apiErrorMessage(e))
      setPhase('failed')
    }
  }, [account])

  useEffect(() => { void start() }, [start])

  // Leaving the dialog mid-way kills the CLI waiting on the server (it would otherwise sit
  // there until its 10-minute timeout).
  useEffect(() => () => {
    const id = loginIdRef.current
    if (id && (phaseRef.current === 'waiting' || phaseRef.current === 'starting')) {
      void api.accountLoginCancel(id).catch(() => {})
    }
  }, [])

  function openPage() {
    if (!session?.url) return
    window.open(session.url, '_blank', 'noopener,noreferrer')
    setOpened(true)
    setTimeout(() => codeRef.current?.focus(), 50)
  }

  async function copyLink() {
    if (!session?.url) return
    try {
      await navigator.clipboard.writeText(session.url)
      setCopied(true)
      setTimeout(() => setCopied(false), 2000)
    } catch { /* clipboard blocked (plain HTTP) — the link is selectable below */ }
  }

  async function submit() {
    const c = cleanLoginCode(code)
    if (!c || !session) return
    setPhase('exchanging'); setError('')
    try {
      const r = await api.accountLoginCode(session.login_id, c)
      loginIdRef.current = null
      setEmail(r.email || '')
      setSharedWith(r.shares_login_with || '')
      setPhase('done')
      announceAccountLogin(account)
      refreshRuntimeStatus()
    } catch (e) {
      loginIdRef.current = null
      setError(apiErrorMessage(e))
      setPhase('failed')
    }
  }

  return (
    <Modal onClose={onClose} className="acct-login-modal">
      <ModalHead title={`Log in · ${name}`} onClose={onClose} />
      <div className="run-modal-body acct-login-body" data-testid="account-login">
        {phase === 'starting' && <div className="acct-login-note">Asking Claude for a sign-in link…</div>}

        {(phase === 'waiting' || phase === 'exchanging') && session && (
          <>
            <div className="acct-login-step">
              <span className="acct-login-num">1</span>
              <div className="acct-login-step-body">
                <div>Open the Claude sign-in page and approve with the <b>{name}</b> account.</div>
                <div className="acct-login-actions">
                  <button className="btn btn-secondary" onClick={openPage} data-testid="account-login-open">
                    Open sign-in page ↗
                  </button>
                  <button className="btn btn-ghost acct-login-copy" onClick={copyLink}>
                    {copied ? 'Copied ✓' : 'Copy link'}
                  </button>
                </div>
                <div className="acct-login-url" title={session.url}>{session.url}</div>
                {/* The page never asks which account: it approves the one the browser is signed in to. */}
                {severalAccounts && (
                  <div className="acct-login-note" data-testid="account-login-whose">
                    The page signs in whoever is logged in to claude.ai in that browser. If that is another
                    account, copy the link into a private window.
                  </div>
                )}
              </div>
            </div>
            <div className={`acct-login-step${opened ? '' : ' acct-login-step-dim'}`}>
              <span className="acct-login-num">2</span>
              <div className="acct-login-step-body">
                <div>Copy the code the page shows and paste it here.</div>
                <form className="acct-login-actions" onSubmit={e => { e.preventDefault(); void submit() }}>
                  <input
                    ref={codeRef}
                    className="rename-input acct-login-code"
                    placeholder="Paste the code"
                    value={code}
                    onChange={e => setCode(e.target.value)}
                    autoComplete="off"
                    autoCapitalize="off"
                    spellCheck={false}
                    disabled={phase === 'exchanging'}
                    data-testid="account-login-code"
                  />
                  <button
                    type="submit"
                    className="btn btn-primary acct-login-submit"
                    disabled={!cleanLoginCode(code) || phase === 'exchanging'}
                    data-testid="account-login-submit"
                  >
                    {phase === 'exchanging' ? 'Checking…' : 'Log in'}
                  </button>
                </form>
              </div>
            </div>
          </>
        )}

        {phase === 'done' && (
          <div className="acct-login-ok" data-testid="account-login-done">
            ✓ {name} is logged in{email ? <> as <b>{email}</b></> : ''}. Send your message again.
          </div>
        )}
        {phase === 'done' && sharedWith && (
          <div className="acct-login-shared" data-testid="account-login-shared">
            ⚠ This is the same Claude account as <b>{sharedWith}</b>: both now spend one limit. To use another
            subscription, log in again and open the link in a private window.
          </div>
        )}

        {phase === 'failed' && (
          <div className="acct-login-fail" data-testid="account-login-error">
            <div className="rt-error">⚠ {error || 'The sign-in did not finish.'}</div>
            <div className="acct-login-note">A sign-in link works once — try again for a fresh one.</div>
          </div>
        )}

        <div className="acct-login-foot">
          {(phase === 'failed' || (phase === 'done' && sharedWith)) && (
            <button className="btn btn-secondary" onClick={() => void start()} data-testid="account-login-retry">
              {phase === 'failed' ? 'Try again' : 'Log in again'}
            </button>
          )}
          <button className="btn btn-ghost" onClick={onClose}>{phase === 'done' ? 'Close' : 'Cancel'}</button>
        </div>
      </div>
    </Modal>
  )
}

/** The ONE place the dialog lives (see lib/accountLogin). */
export function AccountLoginHost() {
  const [req, setReq] = useState<AccountLoginRequest | null>(null)
  useEffect(() => {
    function onOpen(e: Event) {
      const d = (e as CustomEvent<AccountLoginRequest>).detail
      if (d?.account) setReq(d)
    }
    window.addEventListener(ACCOUNT_LOGIN_OPEN, onOpen)
    return () => window.removeEventListener(ACCOUNT_LOGIN_OPEN, onOpen)
  }, [])
  if (!req) return null
  // keyed by account: a second request for another account restarts cleanly.
  return <AccountLoginDialog key={req.account} account={req.account} label={req.label} 
    onClose={() => { setReq(null); if (req.back) openSubscriptions() }} />
}
