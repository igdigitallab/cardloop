// The "Compact or start over" dialog, rendered to markup (spec-102 §7.3).
//
//   cd web
//   npx esbuild src/components/SessionDialog.render.test.tsx --bundle --platform=node --format=cjs \
//     --outfile=/tmp/session-dialog/SessionDialog.render.test.cjs --log-level=warning
//   node --test /tmp/session-dialog/
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderToStaticMarkup } from 'react-dom/server'
import { SessionDialog, type SessionDialogProps } from './SessionDialog'

const noop = () => {}
const props: SessionDialogProps = {
  engine: 'Engine X', tokens: 221_000, running: false, busy: false, local: false, compactSupported: true,
  onCompact: noop, onHandoff: noop, onBlank: noop, onClose: noop,
}
const render = (over: Partial<SessionDialogProps> = {}) =>
  renderToStaticMarkup(<SessionDialog {...props} {...over} />)
/** The buttons of the three choices: [markup, name, disabled]. */
const choices = (html: string) => [...html.matchAll(/<button[^>]*ctx-choice[^>]*>.*?<\/button>/g)]
  .map(m => ({ html: m[0], name: m[0].match(/<strong[^>]*>(.*?)<\/strong>/)![1], off: m[0].includes('disabled=""') }))

test('the same three choices, compaction first and primary', () => {
  const html = render()
  assert.match(html, /data-testid="session-dialog"/)
  assert.match(html, /Compact or start over/)
  assert.deepEqual(choices(html).map(c => [c.name, c.off]),
    [['Compact this session', false], ['New session + handoff', false], ['New session (blank)', false]])
  assert.match(choices(html)[0].html, /btn-primary/)
  assert.match(html, /Same session\. Engine X summarizes the earlier messages and goes on\./)
  assert.match(html, /a short digest of this one; the details stay here\./)
  assert.match(html, /Starts from zero\. For a different task\./)
})

test('a disabled choice says why', () => {
  const [compact] = choices(render({ tokens: 0 }))
  assert.equal(compact.off, true)
  assert.match(compact.html, /no session yet/)
  assert.match(choices(render({ running: true }))[0].html, /current turn/)

  const local = choices(render({ local: true }))
  assert.deepEqual(local.map(c => c.off), [false, true, false])
  assert.match(local[1].html, /Not available for a local chat/)

  const busy = choices(render({ busy: true }))
  assert.deepEqual(busy.map(c => c.off), [true, true, true])
  for (const c of busy) assert.match(c.html, /being prepared/)
})
