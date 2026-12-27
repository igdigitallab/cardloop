// Which typed commands offer interrupt-and-send while a turn runs (localCommands.ts).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { offersUrgent } from './localCommands'

test('/compact wherever the engine can; the other local commands on the own harness only', () => {
  const claude = { adapter: false, compact: true }
  const codex = { adapter: true, compact: true }
  const old = { adapter: true, compact: false }
  assert.equal(offersUrgent('/compact', claude), true)
  assert.equal(offersUrgent('/compact keep the plan', codex), true)
  assert.equal(offersUrgent('/compact', old), false)
  // The server matches `/compact` exactly; any other spelling is just a local command.
  assert.equal(offersUrgent('/Compact', codex), false)
  assert.equal(offersUrgent('/goal ship it', claude), true)
  assert.equal(offersUrgent('/goal ship it', codex), false)
  assert.equal(offersUrgent('/model x', codex), false)
  assert.equal(offersUrgent('hello', claude), false)
})
