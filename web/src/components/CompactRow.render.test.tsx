// The compaction row of the feed, rendered to markup (spec-102 §7.4).
//
//   cd web
//   npx esbuild src/components/CompactRow.render.test.tsx --bundle --platform=node --format=cjs \
//     --outfile=/tmp/compact-row/CompactRow.render.test.cjs --log-level=warning
//   node --test /tmp/compact-row/
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { renderToStaticMarkup } from 'react-dom/server'
import type { CompactionInfo } from '../lib/compaction'
import { CompactRow } from './CompactRow'

const info: CompactionInfo = {
  trigger: 'auto', pre: 245_000, post: 24_000, approx: false, ms: 94_000, itemId: 'i1',
  failed: false, cancelled: false, error: null,
}
const render = (over: Partial<CompactionInfo> | null, summary = '', when: string | null = '14:31') =>
  renderToStaticMarkup(<CompactRow info={over && { ...info, ...over }} summary={summary} when={when} />)

test('a finished one: title with the time, then the facts', () => {
  const html = render({})
  assert.match(html, /data-testid="compact-row" data-status="done"/)
  assert.match(html, /class="chat-session-break chat-compact-row"/)
  assert.match(html, /Context compacted · 14:31/)
  assert.match(html, /automatic · 245K → 24K · freed 90% · 1m 34s · same session/)
  assert.doesNotMatch(html, /Show summary/)
})

test('unknown values are left out, and the summary is offered when there is one', () => {
  const html = render({ trigger: null, pre: null, post: null, ms: null }, 'what the model remembers', null)
  assert.match(html, /<span>same session<\/span>/)
  assert.match(html, /<span>Context compacted<\/span>/)
  assert.match(html, /<button type="button"[^>]*aria-expanded="false">Show summary<\/button>/)
  assert.match(render(null), /<span>same session<\/span>/)
})

test('failed and stopped say that nothing changed', () => {
  const failed = render({ failed: true, error: 'stream disconnected.' })
  assert.match(failed, /data-status="failed"/)
  assert.match(failed, /Compaction failed: stream disconnected\. Nothing was changed\./)
  assert.doesNotMatch(failed, /Context compacted/)
  assert.match(render({ failed: true }), /Compaction failed\. Nothing was changed\./)
  const stopped = render({ failed: true, cancelled: true, error: 'Request was aborted.' })
  assert.match(stopped, /data-status="cancelled"/)
  assert.match(stopped, /Compaction stopped\. Nothing was changed\./)
  assert.doesNotMatch(stopped, /aborted/)
})
