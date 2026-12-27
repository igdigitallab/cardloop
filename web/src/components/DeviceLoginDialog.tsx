/** Sign Codex or Grok in: the page opens on any device, the code goes from here to there, and the server
 *  notices by itself (device_login.py). Codex has a second way for accounts where OpenAI's code page is
 *  not allowed: sign in by an ordinary link and paste back the address the browser got stuck on. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { api, apiErrorMessage, type DeviceLogin } from '../api'
import { Modal, ModalHead } from './Modal'
import { providerLabel } from '../lib/providers'
import { refreshRuntimeStatus } from '../lib/runtimeStatus'

const POLL_MS = 2000

export interface DeviceLoginTarget { provider: 'codex' | 'grok'; id: string; label: string }

function Copy({ text, label }: { text: string; label: string }) {
  const [copied, setCopied] = useState(false)
  return (
    <button className="btn btn-ghost" onClick={() => {
      navigator.clipboard?.writeText(text)
        .then(() => { setCopied(true); setTimeout(() => setCopied(false), 2000) })
        .catch(() => { /* clipboard blocked (plain HTTP) — the text is selectable */ })
    }}>{copied ? 'Copied ✓' : label}</button>
  )
}

export function DeviceLoginDialog({ provider, id, label, onClose }: DeviceLoginTarget & { onClose: () => void }) {
  const [login, setLogin] = useState<DeviceLogin | null>(null)
  const [error, setError] = useState('')
  const [address, setAddress] = useState('')
  const [sending, setSending] = useState(false)
  const active = useRef<string | null>(null)       // the sign-in this dialog waits for, null once it ended
  const gone = useRef(false)
  const name = providerLabel(provider)

  const start = useCallback(async (mode: 'code' | 'link') => {
    setLogin(null); setError(''); setAddress('')
    try {
      const l = await api.deviceLoginStart(provider, id, mode)
      if (gone.current) { void api.deviceLoginCancel(l.login_id).catch(() => {}); return }
      active.current = l.login_id
      setLogin(l)
    } catch (e) { if (!gone.current) setError(apiErrorMessage(e)) }
  }, [provider, id])

  useEffect(() => {
    gone.current = false
    void start('code')
    return () => {
      gone.current = true
      if (active.current) void api.deviceLoginCancel(active.current).catch(() => {})
      active.current = null
    }
  }, [start])

  const waiting = login?.state === 'waiting' ? login.login_id : null
  useEffect(() => {
    if (!waiting) return
    const timer = setInterval(() => {
      api.deviceLogin(waiting).then(l => {
        if (active.current !== waiting || l.state === 'waiting') return
        active.current = null
        setLogin(l)
        if (l.state === 'done') refreshRuntimeStatus()
        else setError(l.error || 'The sign-in did not finish.')
      }).catch(e => {
        // A lost poll is the phone waking up or a restart; only the server's own "no such sign-in" ends it.
        if ((e as { status?: number }).status !== 400 || active.current !== waiting) return
        active.current = null
        setLogin(null); setError(apiErrorMessage(e))
      })
    }, POLL_MS)
    return () => clearInterval(timer)
  }, [waiting])

  async function sendAddress() {
    if (!login || !address.trim()) return
    setSending(true); setError('')
    try { await api.deviceLoginLink(login.login_id, address) }
    catch (e) { setError(apiErrorMessage(e)) }
    finally { setSending(false) }
  }

  const done = login?.state === 'done'
  return (
    <Modal onClose={onClose} className="acct-login-modal">
      <ModalHead title={`Log in · ${name}${label && label !== name ? ` · ${label}` : ''}`} onClose={onClose} />
      <div className="run-modal-body acct-login-body" data-testid="device-login">
        {!login && !error && <div className="acct-login-note">Asking {name} for a sign-in page…</div>}

        {login?.state === 'waiting' && <>
          <div className="acct-login-step">
            <span className="acct-login-num">1</span>
            <div className="acct-login-step-body">
              <div>Open the {name} sign-in page and sign in with the account you want here.</div>
              <div className="acct-login-actions">
                <button className="btn btn-secondary" data-testid="device-login-open"
                        onClick={() => window.open(login.url, '_blank', 'noopener,noreferrer')}>Open sign-in page ↗</button>
                <Copy text={login.url} label="Copy link" />
              </div>
              <div className="acct-login-note">It takes whoever is signed in in that browser. For another account, use a private window.</div>
            </div>
          </div>
          <div className="acct-login-step">
            <span className="acct-login-num">2</span>
            <div className="acct-login-step-body">
              {login.mode === 'code' ? <>
                <div>Enter this code there:</div>
                <div className="acct-login-actions">
                  <span className="device-code" data-testid="device-login-code">{login.user_code}</span>
                  <Copy text={login.user_code} label="Copy" />
                </div>
                <div className="acct-login-note">This window notices by itself when you are done.</div>
              </> : <>
                <div>In the end the browser shows a page that does not open. Copy its address and paste it here:</div>
                <form className="acct-login-actions" onSubmit={e => { e.preventDefault(); void sendAddress() }}>
                  <input className="rename-input acct-login-code" placeholder="http://127.0.0.1:…/auth/callback?code=…"
                         value={address} onChange={e => setAddress(e.target.value)} disabled={sending}
                         autoComplete="off" autoCapitalize="off" spellCheck={false} data-testid="device-login-address" />
                  <button type="submit" className="btn btn-primary acct-login-submit" disabled={!address.trim() || sending}>
                    {sending ? 'Checking…' : 'Log in'}
                  </button>
                </form>
              </>}
            </div>
          </div>
          {provider === 'codex' && login.mode === 'code' && (
            <button className="subs-link" onClick={() => void start('link')} data-testid="device-login-link">
              The page does not accept codes? Sign in with a link instead
            </button>
          )}
        </>}

        {done && (
          <div className="acct-login-ok" data-testid="device-login-done">
            ✓ Signed in{login.email ? <> as <b>{login.email}</b></> : ''}.
          </div>
        )}
        {error && <div className="rt-error" role="alert" data-testid="device-login-error">⚠ {error}</div>}

        <div className="acct-login-foot">
          {error && !waiting && provider === 'codex' && (
            <button className="btn btn-ghost" onClick={() => void start('link')}>Sign in with a link</button>
          )}
          {error && !waiting && <button className="btn btn-secondary" onClick={() => void start('code')}>Try again</button>}
          <button className="btn btn-ghost" onClick={onClose}>{done ? 'Close' : 'Cancel'}</button>
        </div>
      </div>
    </Modal>
  )
}
