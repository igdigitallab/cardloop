// The chip, rendered to markup (spec-102 §7.2). Opening, closing and focus need a DOM and are
// covered by the e2e suite.
//
//   cd web
//   npx esbuild src/components/ContextMeter.render.test.tsx --bundle --platform=node --format=cjs \
//     --outfile=/tmp/context-chip/ContextMeter.render.test.cjs --log-level=warning
//   node --test /tmp/context-chip/
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderToStaticMarkup } from 'react-dom/server'
import { ContextMeter, type ContextMeterProps } from './ContextMeter'

const noop = () => {}
const props: ContextMeterProps = {
  reading: {
    context_tokens: 221_000, context_window: 258_400, context_compact_at: 244_800,
    context_warn_at: 195_840, context_warn_red: 232_560,
  },
  engine: 'Engine X', phone: false, hasMessages: true, sinceLastAnswer: null, lastAnswerAt: null,
  cacheTtlSec: null, running: false, compactSupported: true, earlySupported: true, earlyCompact: false,
  onCompactNow: noop, onEarlyCompactChange: noop, onRecap: noop, onNewSession: noop,
}
const render = (over: Partial<ContextMeterProps> = {}) =>
  renderToStaticMarkup(<ContextMeter {...props} {...over} />)

test('a closed button with a name, the label, the bar and the notch', () => {
  const html = render()
  assert.match(html, /<button[^>]*type="button"[^>]*data-testid="context-meter"/)
  assert.match(html, /aria-label="Context: 221K \/ 258K · 86%"/)
  assert.match(html, /aria-expanded="false"/)
  assert.match(html, /class="ctx-chip ctx-warn"/)
  assert.match(html, /class="ctx-fill" style="width:86%"/)
  assert.match(html, /class="ctx-notch" style="left:94\.7/)
  assert.match(html, />221K \/ 258K · 86%<\/span>/)
  assert.doesNotMatch(html, /context-panel/)
})

test('the phone chip shows the short text, the name keeps the full one', () => {
  const html = render({ phone: true })
  assert.match(html, /class="ctx-label">86%</)
  assert.match(html, /aria-label="Context: 221K \/ 258K · 86%"/)
})

test('unmeasured, over-full and hidden', () => {
  const unknown = render({ reading: { context_tokens: null, context_window: 258_400 } })
  assert.match(unknown, /aria-label="Context: size not measured yet"/)
  assert.match(unknown, /width:0%/)
  assert.doesNotMatch(unknown, /ctx-notch/)
  assert.match(render({ reading: { context_tokens: 500_000, context_window: 258_400 } }), /width:100%/)
  assert.equal(render({ reading: { context_tokens: 0 } }), '')
  assert.equal(render({ reading: { context_tokens: null }, hasMessages: false }), '')
})
