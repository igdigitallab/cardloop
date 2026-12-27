/** The subscriptions window: every login the cockpit can spend — Claude, Codex, Grok — and everything there
 *  is to do about one: add, rename, sign in, sign out, make default, turn off, remove.
 *
 *  "Turn off" (Claude) deletes nothing: the subscription leaves every menu and a chat that picked it runs on
 *  the default until it is on again. "Log out" deletes the login from the server, "Remove" the row as well;
 *  chats and conversations stay in every case. */
import { useCallback, useEffect, useState } from 'react'
import { api, apiErrorMessage, type Subscription, type SubscriptionProvider } from '../api'
import { Modal, ModalHead } from './Modal'
import { DeviceLoginDialog, type DeviceLoginTarget } from './DeviceLoginDialog'
import { RuntimeTagChip } from './RuntimeTag'
import { fmtPct, limitLabel, pickClass } from './usageFormat'
import { SUBSCRIPTIONS_OPEN, loginEndsText, openAccountLogin } from '../lib/accountLogin'
import { providerLabel, providerTag } from '../lib/providers'
import { buildRuntimeRows, refreshRuntimeStatus, useRuntimeProviders } from '../lib/runtimeStatus'

type ProviderId = SubscriptionProvider['id']
type Verb = Parameters<typeof api.subscriptionDo>[2]

function plural(n: number, one: string): string {
  return `${n} ${one}${n === 1 ? '' : 's'}`
}

/** "14 chats and 1 project" · "" when nobody picked it. */
function pinsText(p: Subscription['pins']): string {
  return [p?.chats ? plural(p.chats, 'chat') : '', p?.projects ? plural(p.projects, 'project') : '']
    .filter(Boolean).join(' and ')
}

/** What goes with it: said before a login is deleted, because no button brings it back. */
function consequences(provider: ProviderId, s: Subscription, action: 'logout' | 'remove'): string {
  const out = []
  if (s.default) out.push(s.stand_in ? `Its chats run on ${s.stand_in} until you log in again.`
    : `Chats using this ${providerLabel(provider)} login stop until you sign in again.`)
  if (s.pins?.chats && provider === 'codex') {
    if (action === 'remove') out.push('Those chats start new sessions and keep earlier messages above the divider.')
    else if (!s.default) out.push('Chats using this login stop until you sign in again or pick another subscription.')
  }
  if (s.standing_in) out.push('Chats run on it right now, because the default is signed out.')
  if (s.is_main && provider !== 'grok') {
    const cmd = provider === 'claude' ? 'claude' : 'codex'
    out.push(`It is the server's own login: the ${cmd} command and other programs there that use it are signed out too.`)
  }
  return out.join(' ')
}

function Limits({ s }: { s: Subscription }) {
  const rows = Object.entries(s.limits ?? {})
  if (!rows.length) return null
  return (
    <div className="subs-line">
      {rows.map(([k, d], i) => (
        <span key={k}>{i > 0 && ' · '}{limitLabel(k, d)} <span className={pickClass(d)}>{fmtPct(d.utilization) || d.status}</span></span>
      ))}
    </div>
  )
}

function Status({ provider, s, others }: { provider: ProviderId; s: Subscription; others: Subscription[] }) {
  if (s.off) {
    const who = pinsText(s.pins)
    return <div className="subs-line">Not used anywhere.{who && ` ${who} picked it and run on the default meanwhile.`}</div>
  }
  if (!s.signed_in) {
    const chats = !s.default ? '' : s.stand_in ? `: its chats run on ${s.stand_in} meanwhile` : ': its chats are refused until you log in'
    return <div className="subs-line subs-bad">Signed out{chats}.</div>
  }
  const until = s.login_ends && new Date(s.login_ends)
    .toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' })
  const who = pinsText(s.pins)
  return <>
    {s.problem && <div className="subs-line subs-bad">{s.problem}</div>}
    {s.standing_in && <div className="subs-line subs-warn">Runs the chats of the default, which is signed out.</div>}
    <Limits s={s} />
    {s.twin && (
      <div className="subs-line subs-warn">
        Same {providerLabel(provider)} account as {others.find(o => o.id === s.twin)?.label ?? s.twin}: one limit for both.
      </div>
    )}
    {who && !until && <div className="subs-line">Picked by {who}</div>}
    {s.login_ends_soon && s.login_ends
      ? <div className="subs-line subs-warn">Login {loginEndsText(s.login_ends)} ({until}). Log in again to renew it.</div>
      : until && <div className="subs-line">Login works until {until}{who && `. Picked by ${who}`}</div>}
  </>
}

function NameForm({ provider, initial = '', busy, onSubmit, onCancel }: {
  provider: ProviderId; initial?: string; busy: boolean
  onSubmit: (label: string) => void
  onCancel: () => void
}) {
  const [draft, setDraft] = useState(initial)
  const label = draft.trim()
  const disabled = busy || !label || label === initial
  return (
    <form className="subs-actions"
          onSubmit={e => { e.preventDefault(); if (!disabled) onSubmit(label) }}
          onKeyDown={e => {
            if (e.key === 'Escape') { e.stopPropagation(); if (!busy) onCancel() }
          }}>
      <input className="rename-input" autoFocus placeholder="Name, e.g. Personal" maxLength={40} value={draft}
             disabled={busy} onFocus={e => e.target.select()} onChange={e => setDraft(e.target.value)}
             aria-label={initial ? `Rename ${providerLabel(provider)} subscription` : `Name of the new ${providerLabel(provider)} subscription`} />
      <button type="submit" className="btn btn-primary" disabled={disabled}>{initial ? 'Save' : 'Log in'}</button>
      <button type="button" className="btn btn-secondary" disabled={busy} onClick={onCancel}>Cancel</button>
    </form>
  )
}

function Row({ provider, s, others, tag, busy, onLogin, onDo }: {
  provider: ProviderId; s: Subscription; others: Subscription[]; tag: string; busy: boolean
  onLogin: () => void
  onDo: (verb: Verb, body?: object) => Promise<boolean>
}) {
  const [asking, setAsking] = useState<'logout' | 'remove' | 'rename' | null>(null)
  const button = (label: string, onClick: () => void, title?: string, primary = false) => (
    <button className={`btn ${primary ? 'btn-primary' : 'btn-secondary'}`} disabled={busy} onClick={onClick} title={title}>{label}</button>
  )
  return (
    <div className={`subs-row${s.off ? ' is-off' : ''}`} data-testid={`subscription-${provider}-${s.id}`}>
      <div className="subs-head">
        <RuntimeTagChip tag={tag} />
        <span className="subs-name">{s.label}</span>
        {s.plan && <span className="subs-plan">{s.plan.toUpperCase().replace(/^PROLITE$/, 'PRO LITE')}</span>}
        <span className="subs-email" title={s.email}>{s.email}</span>
        <span className="subs-state">{s.off ? 'Off' : s.default && provider !== 'grok' ? 'Default' : ''}</span>
      </div>
      <Status provider={provider} s={s} others={others} />
      {asking === 'rename' ? (
        <NameForm provider={provider} initial={s.label} busy={busy} onCancel={() => setAsking(null)}
                  onSubmit={async label => { if (await onDo('rename', { label })) setAsking(null) }} />
      ) : asking ? (
        <>
          <div className="subs-line">
            {asking === 'logout' ? `Log ${s.label} out?` : `Remove ${s.label}? This signs it out and keeps your chats${pinsText(s.pins) ? `, and ${pinsText(s.pins)} that picked it follow the default` : ''}.`}
            {' '}{consequences(provider, s, asking)}
          </div>
          <div className="subs-actions">
            {button(asking === 'logout' ? 'Yes, log out' : 'Yes, remove', () => { setAsking(null); onDo(asking) }, undefined, true)}
            {button('Cancel', () => setAsking(null))}
          </div>
        </>
      ) : (
        <div className="subs-actions">
          {s.off
            ? button('Turn on', () => onDo('off', { off: false }))
            : button(s.signed_in ? 'Log in again' : 'Log in', onLogin, undefined, !s.signed_in || s.login_ends_soon)}
          {!s.off && s.signed_in && !s.default && button('Make default', () => onDo('default'))}
          {provider === 'claude' && !s.off && !s.default && s.signed_in &&
            button('Turn off', () => onDo('off', { off: true }), 'Out of every menu, never a fallback. The login stays; you can turn it on again.')}
          {button('Rename', () => setAsking('rename'))}
          {s.signed_in && button('Log out', () => setAsking('logout'))}
          {!s.default && button('Remove', () => setAsking('remove'))}
        </div>
      )}
    </div>
  )
}

function Provider({ p, busy, tagOf, onAdd, onLogin, onDo }: {
  p: SubscriptionProvider; busy: boolean
  tagOf: (s: Subscription) => string
  onAdd: (label: string) => void
  onLogin: (s: Subscription) => void
  onDo: (s: Subscription, verb: Verb, body?: object) => Promise<boolean>
}) {
  const [naming, setNaming] = useState(false)
  // Grok has a single slot. It appears with its default name once signed in.
  const add = () => (p.id === 'grok' ? onAdd('') : setNaming(true))
  return (
    <section className="subs-provider" data-testid={`subscriptions-${p.id}`}>
      <div className="subs-provider-head">
        {providerLabel(p.id)}
        {p.id === 'claude' && <a className="rt-external" href="https://claude.ai/settings/usage" target="_blank" rel="noopener noreferrer">Limits on claude.ai ↗</a>}
        {p.can_add && !naming && <button className="btn btn-secondary" disabled={busy} onClick={add}>+ Add</button>}
      </div>
      {naming && (
        <div className="subs-row">
          <NameForm provider={p.id} busy={busy} onCancel={() => setNaming(false)}
                    onSubmit={label => { setNaming(false); onAdd(label) }} />
        </div>
      )}
      {p.rows.map(s => (
        <Row key={s.id} provider={p.id} s={s} others={p.rows} tag={tagOf(s)} busy={busy}
             onLogin={() => onLogin(s)} onDo={(verb, body) => onDo(s, verb, body)} />
      ))}
      {!p.rows.length && !naming && (
        <div className="subs-row"><div className="subs-line">{p.enabled ? 'Not signed in.' : `Switched off on this server: ${p.reason}.`}</div></div>
      )}
    </section>
  )
}

function SubscriptionsDialog({ onClose, onDeviceLogin }: { onClose: () => void; onDeviceLogin: (t: DeviceLoginTarget) => void }) {
  const [list, setList] = useState<SubscriptionProvider[] | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const runtimes = buildRuntimeRows(useRuntimeProviders(), null)

  const act = useCallback(async (run: () => Promise<{ providers: SubscriptionProvider[]; added?: string }>) => {
    setBusy(true); setError('')
    try {
      const r = await run()
      setList(r.providers)
      return r
    } catch (e) { setError(apiErrorMessage(e)); return null }
    finally { setBusy(false) }
  }, [])
  useEffect(() => { void act(api.subscriptions) }, [act])

  const change = async (run: Parameters<typeof act>[0]) => {
    const r = await act(run)
    refreshRuntimeStatus()
    return r
  }

  function login(provider: ProviderId, id: string, label: string) {
    onClose()
    if (provider === 'claude') openAccountLogin(id, label, true)
    else onDeviceLogin({ provider, id, label })
  }

  async function add(provider: ProviderId, label: string) {
    const r = await change(() => api.subscriptionAdd(provider, label))
    if (r?.added) login(provider, r.added, r.providers.find(p => p.id === provider)?.rows.find(s => s.id === r.added)?.label ?? label)
  }

  return (
    <Modal onClose={onClose} className="subs-modal">
      <ModalHead title="Subscriptions" onClose={onClose} />
      <div className="run-modal-body subs-body" data-testid="subscriptions">
        {!list && !error && <div className="subs-line">Loading…</div>}
        {error && <div className="rt-error" role="alert">⚠ {error}</div>}
        {list?.map(p => (
          <Provider key={p.id} p={p} busy={busy}
            tagOf={s => runtimes.find(r => r.key === `${p.id}:${s.id}:`)?.tag ?? providerTag(p.id) ?? (s.label[0] || '?').toUpperCase()}
            onAdd={label => void add(p.id, label)}
            onLogin={s => login(p.id, s.id, s.label)}
            onDo={async (s, verb, body) => !!(await change(() => api.subscriptionDo(p.id, s.id, verb, body)))} />
        ))}
      </div>
    </Modal>
  )
}

/** The ONE place the window lives (see lib/accountLogin). A sign-in replaces it and leads back to it. */
export function SubscriptionsHost() {
  const [open, setOpen] = useState(false)
  const [target, setTarget] = useState<DeviceLoginTarget | null>(null)
  useEffect(() => {
    const onOpen = () => setOpen(true)
    window.addEventListener(SUBSCRIPTIONS_OPEN, onOpen)
    return () => window.removeEventListener(SUBSCRIPTIONS_OPEN, onOpen)
  }, [])
  if (target) return <DeviceLoginDialog {...target} onClose={() => { setTarget(null); setOpen(true) }} />
  return open ? <SubscriptionsDialog onClose={() => setOpen(false)} onDeviceLogin={setTarget} /> : null
}
