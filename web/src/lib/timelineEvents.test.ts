// What of the live activity stream becomes an Activity row (lib/timelineEvents.ts).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { isTimelineEvent } from './timelineEvents'

test('events keyed by `type` alone never become rows', () => {
  for (const type of ['context', 'compact_start', 'compact', 'compact_failed', 'text', 'text_delta', 'result', 'subagent']) {
    assert.equal(isTimelineEvent({ type, seq: 1 }), false, type)
  }
  assert.equal(isTimelineEvent({}), false)
})

test('the kinds the feed describes enter; other signals and chat-lane tool frames do not', () => {
  for (const kind of ['run_start', 'run_end', 'tool', 'text', 'session_rotated', 'session_compacted']) {
    assert.equal(isTimelineEvent({ kind }), true, kind)
  }
  // A chat-lane tool frame carries the tool's own kind next to `type`.
  assert.equal(isTimelineEvent({ type: 'tool', kind: 'bash' }), false)
  for (const kind of ['board_event', 'monitor', 'steer', 'session_deleted']) {
    assert.equal(isTimelineEvent({ kind }), false, kind)
  }
})
