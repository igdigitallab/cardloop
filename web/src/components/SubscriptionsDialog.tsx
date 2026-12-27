/** The subscriptions manager: every Claude subscription of this cockpit in one window — whose login it
 *  is, until when it works, who picked it — with the three things there are to do about one: sign it in
 *  again, make it the default, turn it off.
 *
 *  "Off" deletes nothing. The subscription leaves every menu, a broken one never falls back to it, and a
 *  chat or project that picked it runs on the default until it is turned on again. */
import { useCallback, useEffect, useState } from 'react'
import { api, apiErrorMessage, type AccountPins, type AccountRow } from '../api'
import { Modal, ModalHead } from './Modal'
import { RuntimeTagChip } from './RuntimeTag'
import { SUBSCRIPTIONS_OPEN, loginEndsText, openAccountLogin } from '../lib/accountLogin'
import { buildRuntimeRows, refreshRuntimeStatus, useRuntimeProviders } from '../lib/runtimeStatus'

function plural(n: number, one: string): string {
  return `${n} ${one}${n === 1 ? '' : 's'}`
}

/** "14 chats and 1 project" · "" when nobody picked it. */
function pinsText(p: AccountPins | undefined): string {
  return [p?.chats ? plural(p.chats, 'chat') : '', p?.projects ? plural(p.projects, 'project') : '']
    .filter(Boolean).join(' and ')
}

function LoginLine({ a }: { a: AccountRow }) {
  if (a.login_required) return <div className="subs-line subs-bad">Signed out: every turn on it is refused.</div>
  if (!a.ok) return <div className="subs-line subs-bad">Cannot run: {a.reason}.</div>
  if (!a.login_expires_at) return null
  const until = new Date(a.login_expires_at)
    .toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' })
  return a.login_ends_soon
    ? <div className="subs-line subs-warn">Login {loginEndsText(a.login_expires_at)} ({until}). Log in again to renew it.</div>
    : <div className="subs-line">Login works until {until}</div>
}

function SubscriptionsDialog({ onClose }: { onClose: () => void }) {
  const [rows, setRows] = useState<AccountRow[] | null>(null)
  const [error, setError] = useState('')
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState('')
  const runtimes = buildRuntimeRows(useRuntimeProviders(), null)

  const load = useCallback(async () => {
    try { setRows((await api.accounts()).accounts); setError('') }
    catch (e) { setError(apiErrorMessage(e)) }
  }, [])
  useEffect(() => { void load() }, [load])

  /** One action at a time; the window and the menu both re-read the server afterwards. */
  async function act(id: string, run: () => Promise<string>) {
    if (busy) return
    setBusy(id); setError(''); setMsg('')
    try {
      const said = await run()
      await load()
      setMsg(said)
    } catch (e) { setError(apiErrorMessage(e)) }
    finally { setBusy(''); refreshRuntimeStatus() }
  }

  const theDefault = rows?.find(a => a.active)?.label ?? 'the default'

  const makeDefault = (a: AccountRow) => act(a.id, async () => {
    const r = await api.accountActivate(a.id)
    return `${a.label} is the default now.`
      + (r.in_flight ? ` ${plural(r.in_flight, 'turn')} already running will finish on the previous one.` : '')
  })
  const setOff = (a: AccountRow, off: boolean) => act(a.id, async () => {
    const who = pinsText((await api.accountOff(a.id, off)).pins)
    if (off) return `${a.label} is off.` + (who ? ` ${who} that picked it now run on ${theDefault}.` : '')
    return `${a.label} is on again.` + (who ? ` ${who} that picked it are back on it.` : '')
  })

  return (
    <Modal onClose={onClose} className="subs-modal">
      <ModalHead title="Claude subscriptions" onClose={onClose} />
      <div className="run-modal-body subs-body" data-testid="subscriptions">
        {!rows && !error && <div className="subs-line">Loading…</div>}
        {rows && [...rows].sort((x, y) => Number(!!x.off) - Number(!!y.off)).map(a => {
          const who = pinsText(a.pins)
          const tag = runtimes.find(r => r.key === `claude:${a.id}:`)?.tag ?? (a.label[0] || '?').toUpperCase()
          return (
            <div key={a.id} className={`subs-row${a.off ? ' is-off' : ''}`} data-testid={`subscription-${a.id}`}>
              <div className="subs-head">
                <RuntimeTagChip tag={tag} />
                <span className="subs-name">{a.label}</span>
                {a.plan && <span className="subs-state" style={{ marginLeft: 0 }}>{a.plan.toUpperCase()}</span>}
                <span className="subs-email" title={a.email}>{a.email}</span>
                <span className="subs-state">{a.off ? 'Off' : a.active ? 'Default' : ''}</span>
              </div>
              {a.off
                ? <div className="subs-line">Not used anywhere.{who && ` ${who} picked it and run on ${theDefault} meanwhile.`}</div>
                : <>
                    <LoginLine a={a} />
                    {a.same_login_as && (
                      <div className="subs-line subs-warn">
                        Same Claude account as {rows.find(o => o.id === a.same_login_as)?.label ?? a.same_login_as}: one limit for both.
                      </div>
                    )}
                    <div className="subs-line">
                      {a.active ? 'Runs everything that did not pick another one.' : ''}
                      {who ? ` Picked by ${who}.` : a.active ? '' : 'Nobody picked it.'}
                    </div>
                  </>}
              <div className="subs-actions">
                {a.off
                  ? <button className="btn btn-secondary" disabled={!!busy} onClick={() => void setOff(a, false)}>Turn on</button>
                  : <>
                      <button className={`btn ${a.login_required || a.login_ends_soon ? 'btn-primary' : 'btn-secondary'}`} disabled={!!busy}
                              onClick={() => { onClose(); openAccountLogin(a.id, a.label) }}>
                        {a.login_required ? 'Log in' : 'Log in again'}
                      </button>
                      {!a.active && <>
                        <button className="btn btn-secondary" disabled={!!busy || !a.ok || a.login_required}
                                onClick={() => void makeDefault(a)}>Make default</button>
                        <button className="btn btn-secondary" disabled={!!busy} onClick={() => void setOff(a, true)}
                                title="Out of every menu and never a fallback. Nothing is deleted; you can turn it on again.">
                          Turn off
                        </button>
                      </>}
                    </>}
              </div>
            </div>
          )
        })}
        {msg && <div className="subs-msg" role="status">{msg}</div>}
        {error && <div className="subs-msg rt-error" role="alert">⚠ {error}</div>}
      </div>
    </Modal>
  )
}

/** The ONE place the window lives (see lib/accountLogin). */
export function SubscriptionsHost() {
  const [open, setOpen] = useState(false)
  useEffect(() => {
    const onOpen = () => setOpen(true)
    window.addEventListener(SUBSCRIPTIONS_OPEN, onOpen)
    return () => window.removeEventListener(SUBSCRIPTIONS_OPEN, onOpen)
  }, [])
  return open ? <SubscriptionsDialog onClose={() => setOpen(false)} /> : null
}
