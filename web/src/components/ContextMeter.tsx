import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { useBackDismiss } from '../hooks/useBackDismiss'
import { t } from '../i18n'
import {
  fill, meterView, meterVisible, panelPlacement, type MeterLevel, type PanelPlacement,
} from '../lib/contextMeter'
import { ContextPanel, MeterBar, type ContextPanelProps } from './ContextPanel'

/** The meter of one chat: the chip and the panel behind it. Everything the panel takes, plus: */
export interface ContextMeterProps extends ContextPanelProps {
  /** Phone layout: the short text on the chip and a full-width sheet above the composer. */
  phone: boolean
  /** The chat has messages; an empty chat with an unmeasured size has no chip. */
  hasMessages: boolean
}

const samePlace = (a: PanelPlacement | null, b: PanelPlacement) => !!a && a.top === b.top
  && a.bottom === b.bottom && a.left === b.left && a.right === b.right && a.maxHeight === b.maxHeight

export function ContextMeter({ phone, hasMessages, ...panel }: ContextMeterProps) {
  const view = meterView(panel.reading)
  const visible = meterVisible(panel.reading, hasMessages)
  const [open, setOpen] = useState(false)
  const shown = open && visible
  const [place, setPlace] = useState<PanelPlacement | null>(null)
  const wrapRef = useRef<HTMLSpanElement>(null)
  const btnRef = useRef<HTMLButtonElement>(null)
  const popId = useId()

  // A reset empties the chip; it must not come back with its panel already open.
  useEffect(() => { if (!visible) setOpen(false) }, [visible])

  const close = useCallback(() => setOpen(false), [])
  useBackDismiss(shown, close)

  // The panel is position:fixed (the session bar clips its children), so it is placed from the
  // chip's rect, and again whenever that can move: resize, keyboard, scroll, a longer label.
  useLayoutEffect(() => {
    if (!shown) { setPlace(null); return }
    const measure = () => {
      const r = btnRef.current?.getBoundingClientRect()
      if (!r) return
      const next = panelPlacement(r, { width: window.innerWidth, height: window.innerHeight }, phone)
      setPlace(prev => samePlace(prev, next) ? prev : next)
    }
    measure()
    const vv = window.visualViewport
    window.addEventListener('resize', measure)
    window.addEventListener('scroll', measure, true)
    vv?.addEventListener('resize', measure)
    vv?.addEventListener('scroll', measure)
    return () => {
      window.removeEventListener('resize', measure)
      window.removeEventListener('scroll', measure, true)
      vv?.removeEventListener('resize', measure)
      vv?.removeEventListener('scroll', measure)
    }
  }, [shown, phone, view.label])

  useEffect(() => {
    if (!shown) return
    function onOut(e: PointerEvent) {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) setOpen(false)
    }
    function onKey(e: KeyboardEvent) {
      if (e.key !== 'Escape') return
      e.preventDefault()
      setOpen(false)
      btnRef.current?.focus()
    }
    document.addEventListener('pointerdown', onOut)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('pointerdown', onOut)
      document.removeEventListener('keydown', onKey)
    }
  }, [shown])

  if (!visible) return null

  // An action ends the visit: close, and put the focus back where the panel came from.
  const then = (act: () => void) => () => {
    setOpen(false)
    btnRef.current?.focus()
    act()
  }
  const name = view.known ? fill(t['context.chip_aria'], { label: view.label }) : t['context.chip_aria_unknown']

  return (
    <span className="ctx-wrap" ref={wrapRef}>
      <button
        ref={btnRef}
        type="button"
        className={`ctx-chip ctx-${view.level}`}
        data-testid="context-meter"
        aria-label={name}
        aria-haspopup="dialog"
        aria-expanded={shown}
        aria-controls={shown ? popId : undefined}
        title={view.label}
        onClick={() => setOpen(o => !o)}
      >
        <MeterBar view={view} />
        <span className="ctx-label">{phone ? view.short : view.label}</span>
      </button>
      {shown && (
        <div id={popId} className={`ctx-pop${phone ? ' ctx-sheet' : ''}`} style={place ?? undefined}>
          <ContextPanel
            {...panel}
            onCompactNow={then(panel.onCompactNow)}
            onRecap={then(panel.onRecap)}
            // The dialog takes over; focusing the chip behind it would let Enter reopen the panel.
            onNewSession={() => { setOpen(false); panel.onNewSession() }}
          />
        </div>
      )}
    </span>
  )
}

/** The one warning above the composer (spec-102 §7.3). The sentence, and whether there is one at
 *  all, come from `lib/contextMeter`; the button follows the panel's rule. */
export function ContextBanner({ text, level, disabledReason, onCompact, onDismiss }: {
  text: string
  level: MeterLevel
  disabledReason: string | null
  onCompact: () => void
  onDismiss: () => void
}) {
  return (
    <div className={`ctx-banner ctx-${level}`} data-testid="context-banner">
      <span className="ctx-banner-text">{text}</span>
      <button type="button" className="ctx-banner-act" disabled={disabledReason != null}
              title={disabledReason ?? undefined} onClick={onCompact}>
        {t['context.compact_now']}
      </button>
      <button type="button" className="ctx-banner-x" title={t['context.banner_dismiss']}
              aria-label={t['context.banner_dismiss']} onClick={onDismiss}>✕</button>
    </div>
  )
}
