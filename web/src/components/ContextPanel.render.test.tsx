// The panel, rendered to markup (spec-102 §7.2): rows present only with a value, actions that say
// why when they are disabled.
//
//   cd web
//   npx esbuild src/components/ContextPanel.render.test.tsx --bundle --platform=node --format=cjs \
//     --outfile=/tmp/context-panel/ContextPanel.render.test.cjs --log-level=warning
//   node --test /tmp/context-panel/
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderToStaticMarkup } from 'react-dom/server'
import { ContextPanel, type ContextPanelProps } from './ContextPanel'

const NOW = 10_000_000_000
const noop = () => {}
const props: ContextPanelProps = {
  reading: {
    context_tokens: 221_000, context_window: 258_400, context_compact_at: 244_800,
    context_early_at: 206_720, context_warn_at: 195_840, context_warn_red: 232_560, context_fixed: 58_000,
  },
  engine: 'Engine X', sinceLastAnswer: 12_000, lastAnswerAt: NOW - 17 * 60_000, cacheTtlSec: 3600,
  running: false, compactSupported: true, earlySupported: true, earlyCompact: true, now: NOW,
  onCompactNow: noop, onEarlyCompactChange: noop, onRecap: noop, onNewSession: noop,
}
const render = (over: Partial<ContextPanelProps> = {}) =>
  renderToStaticMarkup(<ContextPanel {...props} {...over} />)
const rowLabels = (html: string) => [...html.matchAll(/<dt>(.*?)<\/dt>/g)].map(m => m[1])
/** The markup of one action button. */
const action = (html: string, id: string) =>
  html.match(new RegExp(`<button[^>]*data-testid="${id}".*?</button>`))![0]

test('all rows, in the order of the spec', () => {
  const html = render()
  assert.deepEqual(rowLabels(html),
    ['Free', 'Compacts by itself', 'Until auto-compact', 'Fixed part', 'Since last answer', 'Prompt cache'])
  for (const text of ['221K / 258K · 86%', '37K', 'around 245K (95%)', '~24K tokens',
    '58K — instructions, tools and memory; compaction cannot remove it', '+12K', 'warm, 43 min left',
    'The chat above stays in full. Context is only what the model re-reads.']) {
    assert.ok(html.includes(text), text)
  }
})

test('auto stays visible with early off, and a completed compact is distinct from the current size', () => {
  const html = render({
    reading: { ...props.reading, context_tokens: 247_000 },
    earlyCompact: false,
    lastCompact: { trigger: 'manual', pre: 220_296, post: 24_515, approx: false, ms: 60_074,
      itemId: 'c1', failed: false, cancelled: false, error: null },
  })
  assert.match(html, /around 245K \(95%\)/)
  assert.match(html, /Threshold reached/)
  assert.doesNotMatch(html, /~-\d/)
  assert.match(html, /on request · 220K → 25K/)
  assert.match(action(html, 'context-compact-early'), /aria-checked="false"/)
})

test('a row without a value is absent; no compaction point reads "nearly full"', () => {
  const html = render({
    reading: { context_tokens: null, context_window: null }, sinceLastAnswer: null, cacheTtlSec: null,
  })
  assert.deepEqual(rowLabels(html), ['Compacts by itself'])
  assert.equal(html.split('when it is nearly full').length - 1, 2)   // the row and the switch hint
  assert.doesNotMatch(html, /<dd>—/)
})

test('an estimate is marked on the header, the free space and the growth', () => {
  const html = render({
    reading: { ...props.reading, context_tokens: 24_000, context_approx: true }, sinceLastAnswer: -200_000,
  })
  assert.match(html, /~24K \/ 258K · 9%/)
  assert.match(html, /<dd>~234K<\/dd>/)
  assert.match(html, /<dd>~−200K<\/dd>/)
  assert.match(action(html, 'context-compact-now'), /little to gain/)
  assert.doesNotMatch(action(html, 'context-compact-now'), /disabled/)
})

test('actions: names are the accessible names, the switch has a state', () => {
  const html = render()
  for (const id of ['context-compact-now', 'context-compact-early', 'context-recap', 'context-new-session']) {
    assert.match(action(html, id), /type="button"/)
    assert.match(action(html, id), /aria-labelledby=/)
    assert.doesNotMatch(action(html, id), /disabled/, id)
  }
  assert.match(action(html, 'context-compact-early'), /role="switch" aria-checked="true"/)
  assert.match(action(html, 'context-compact-early'), /after an answer at 207K \(80%\)/)
  assert.match(action(html, 'context-compact-now'), /Engine X summarizes the earlier messages/)
  assert.match(action(html, 'context-recap'), /Uses one turn, frees nothing/)
})

test('disabled actions say why in the visible hint', () => {
  const running = action(render({ running: true }), 'context-compact-now')
  assert.match(running, /disabled=""/)
  assert.match(running, /Wait for the current turn to finish/)
  assert.match(action(render({ reading: { context_tokens: 0 } }), 'context-compact-now'), /no session yet/)
  const unsupported = render({ compactSupported: false, earlySupported: false })
  assert.match(action(unsupported, 'context-compact-now'), /cannot compact on request/)
  const early = action(unsupported, 'context-compact-early')
  assert.match(early, /disabled=""/)
  assert.match(early, /aria-checked="false"/)
  assert.match(early, /cannot compact early/)
})
