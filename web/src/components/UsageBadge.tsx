import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { ChartColumn, RotateCcw, Settings2 } from 'lucide-react'
import { RuntimeLine, RuntimeTagChip, runtimeStats } from './RuntimeTag'
import { loginEndsText, openAccountLogin, openSubscriptions } from '../lib/accountLogin'
import {
  useRuntimeStatus, buildRuntimeRows, fallbackRuntimeRow, globalDefaultAccount,
  runtimeName, serverNow, type RuntimeRow,
} from '../lib/runtimeStatus'

function AccountSignIn({ row, close }: { row: RuntimeRow; close: () => void }) {
  if (!row.account || !(row.loginRequired || row.loginEnds || row.twin)) return null
  const kind = row.loginRequired ? 'login' : row.twin ? 'twin' : 'ending'
  return (
    <button className={`rt-signin-btn${row.loginRequired ? '' : ' rt-signin-twin'}`}
            data-testid={`account-${kind}-${row.account}`}
            onClick={() => { close(); openAccountLogin(row.account!, row.name) }}>
      {row.loginRequired ? 'Signed out' : row.twin ? 'Use another login' : `${row.name} login ${loginEndsText(row.loginEnds!)}`}
      <span className="rt-signin-cta">Log in</span>
    </button>
  )
}

/** spec-093: the runtime pill — `M 18% — 1h 9m` — for the chat on screen.
 *
 *  It used to show the GLOBAL account while each chat could run on its own, so the number
 *  on screen and the subscription a turn billed could silently differ. Now it follows the
 *  chat the visible ChatTab publishes; with no chat on screen it shows the global default.
 *  Codex and the local backend are rows of the same list, not a second pill. */
export function UsageBadge({ compact = false, onOpen }: { compact?: boolean; onOpen?: () => void } = {}) {
  const status = useRuntimeStatus()
  const { usage, providers, providersLoaded, current } = status
  // A press opens the menu and it stays until the next press outside or Escape. It used to open on hover
  // on the desktop and vanished on the way to the row the operator was about to pick (2026-12-27).
  const [expanded, setExpanded] = useState(false)
  const wrapRef = useRef<HTMLDivElement>(null)
  // Mobile: the pill sits mid-composer, so an absolutely positioned panel anchored to it is
  // either too narrow to read or runs off an edge. Pin it full-width just above the pill.
  const [sheetBottom, setSheetBottom] = useState<number | null>(null)
  // Before the first paint: measured after it, the sheet showed for a frame at the pill and then jumped.
  useLayoutEffect(() => {
    if (!compact || !expanded) { setSheetBottom(null); return }
    // Same coordinate space as position:fixed; re-measured while open, because the keyboard,
    // a rotation or a growing composer all move the pill.
    const measure = () => {
      const r = wrapRef.current?.getBoundingClientRect()
      if (r) setSheetBottom(Math.max(8, Math.min(window.innerHeight - 230, window.innerHeight - r.top + 6)))
    }
    measure()
    const vv = window.visualViewport
    window.addEventListener('resize', measure)
    vv?.addEventListener('resize', measure)
    vv?.addEventListener('scroll', measure)
    return () => {
      window.removeEventListener('resize', measure)
      vv?.removeEventListener('resize', measure)
      vv?.removeEventListener('scroll', measure)
    }
  }, [compact, expanded])

  useEffect(() => {
    if (!expanded) return
    function onOut(e: PointerEvent) {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) setExpanded(false)
    }
    function onKey(e: KeyboardEvent) { if (e.key === 'Escape') setExpanded(false) }
    document.addEventListener('pointerdown', onOut)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('pointerdown', onOut)
      document.removeEventListener('keydown', onKey)
    }
  }, [expanded])

  useLayoutEffect(() => {
    if (expanded) wrapRef.current?.querySelector('.rt-line.selected')?.scrollIntoView({ block: 'nearest' })
  }, [expanded, sheetBottom])

  const rows = useMemo(() => buildRuntimeRows(providers, usage), [providers, usage])
  // Countdowns run on the server clock advanced locally; re-render twice a minute even when a
  // poll fails, so "resets in 9m" never freezes on screen.
  const [, setTick] = useState(0)
  useEffect(() => {
    const id = setInterval(() => setTick(t => t + 1), 30_000)
    return () => clearInterval(id)
  }, [])

  if (!usage && !providersLoaded) return null

  const now = serverNow(status)
  const globalKey = `claude:${globalDefaultAccount(providers, usage)}:`
  const shownKey = current?.runtimeKey ?? globalKey
  const shown: RuntimeRow = rows.find(r => r.key === shownKey) ?? fallbackRuntimeRow(shownKey, globalKey, usage, now)

  const stats = runtimeStats(shown, now, compact)
  const inherited = rows.find(r => r.key === current?.inheritedKey)
  const scope = current ? 'this chat' : 'default (no chat on screen)'
  const close = () => setExpanded(false)
  const enabled = new Set(providers.filter(p => p.enabled).map(p => p.provider))
  const options = rows.filter(r => !r.backend && enabled.has(r.provider))
  options.push(...rows.filter(r => r.backend))
  if (!options.some(r => r.key === shown.key)) options.unshift(shown)

  const pillBody = (
    <>
      <RuntimeTagChip tag={shown.tag} />
      <span>{stats.pct}</span>
      {stats.reset && !compact && <span className="usage-sep">—</span>}
      {stats.reset && <span className={compact ? 'rt-pill-reset-short' : undefined}>{stats.reset}</span>}
      {shown.loginEnds && <span className="rt-pill-ending" title={`The ${shown.name} login ${loginEndsText(shown.loginEnds)}`}>!</span>}
    </>
  )

  return (
    <div
      className={`usage-badge-wrap${compact ? ' usage-compact' : ''}`}
      ref={wrapRef}
    >
      <button
        className={`usage-badge ${stats.cls}`}
        onClick={() => setExpanded(e => !e)}
        title={`${stats.title} — ${scope}. Click for every subscription`}
        aria-expanded={expanded}
      >
        {pillBody}
      </button>

      {expanded && (
        <div
          className="usage-dropdown"
          style={compact && sheetBottom != null
            ? { position: 'fixed', left: 8, right: 8, bottom: sheetBottom, top: 'auto', width: 'auto',
                maxHeight: `calc(100dvh - ${sheetBottom + 8}px)` }
            : undefined}
        >
          <div className="rt-heading">
            <strong>Subscriptions</strong>
            {current && <span>{current.projectName}{current.chatName ? ` / ${current.chatName}` : ''}</span>}
          </div>
          {current?.busy && <div className="rt-head-note">Switch after the current turn</div>}
          {current?.error && <div className="rt-head-note rt-error">{current.error}</div>}
          {options.some(r => r.windows) && (
            <div className="rt-window rt-columns">
              <span>Window</span><span /><span>Used</span><span>Resets in</span>
            </div>
          )}
          <div role="listbox" aria-label={current ? 'Subscription for this chat' : 'Subscriptions'} className="rt-list">
            {options.map(r => {
              const offBackend = !!current?.projectBackend && r.key !== `claude::${current.projectBackend}`
              return (
                <div key={r.key} className="rt-item">
                  <RuntimeLine
                    row={r}
                    now={now}
                    selected={r.key === shownKey}
                    pinnable={!!current && (!current.pinned || !!current.followsCodexDefault)}
                    disabled={!current || !r.available || current.busy || offBackend}
                    onPick={() => { close(); current?.pick(r.key) }}
                  />
                  <AccountSignIn row={r} close={close} />
                </div>
              )
            })}
          </div>
          <div className="rt-actions">
            {current?.pinned && !current.projectBackend && inherited && (
              <button disabled={current.busy || !inherited.available} className="rt-follow"
                      title="Follow this project's default, including future changes"
                      onClick={() => { close(); current.followDefault() }}>
                <RotateCcw size={14} />Follow default<span>{runtimeName(inherited)}</span>
              </button>
            )}
            <button data-testid="manage-subscriptions" onClick={() => { close(); openSubscriptions() }}>
              <Settings2 size={15} />Manage subscriptions
            </button>
            <button className="usage-dropdown-cta" onClick={() => {
              close()
              if (onOpen) onOpen()
              else window.dispatchEvent(new CustomEvent('cops:open-usage'))
            }}>
              <ChartColumn size={15} />Usage &amp; cost
            </button>
          </div>
        </div>
      )}
    </div>
  )
}
