import assert from 'node:assert/strict'
import { test } from 'node:test'
import { parseGo, parseGoUrl, stripGo, withRetry } from './goLink'

test('a go link names a project and, optionally, a session', () => {
  assert.deepEqual(parseGo('?go=demo'), { projectId: 'demo', sessionId: null })
  assert.deepEqual(parseGo('?go=demo&session=231a2d0a-b466'), { projectId: 'demo', sessionId: '231a2d0a-b466' })
  assert.deepEqual(parseGo('?go=%20demo%20&session=%20'), { projectId: 'demo', sessionId: null })
})

test('other addresses are not go links', () => {
  for (const s of ['', '?', '?go=', '?go=%20', '?open=key', '?popout=demo', '?session=abc']) assert.equal(parseGo(s), null)
})

test('the Android app hands over the whole address', () => {
  assert.deepEqual(parseGoUrl('https://cockpit.example/?go=demo&session=s1'), { projectId: 'demo', sessionId: 's1' })
  assert.equal(parseGoUrl('https://cockpit.example/'), null)
  assert.equal(parseGoUrl('not a url'), null)
})

test('only the link\'s own parameters leave the address', () => {
  assert.equal(stripGo('/', '?go=demo&session=s1', ''), '/')
  assert.equal(stripGo('/', '?go=demo&x=1&session=s1', '#h'), '/?x=1#h')
})

test('a broken connection is tried again, a refusal is not', async () => {
  const flaky = (fails: number, error: object) => {
    let n = 0
    return { calls: () => n, run: async () => { if (++n <= fails) throw error; return 'ok' } }
  }
  const network = flaky(2, new TypeError('Failed to fetch'))
  assert.equal(await withRetry(network.run, [0, 0]), 'ok')
  assert.equal(network.calls(), 3)
  const down = flaky(9, { status: 502 })
  await assert.rejects(withRetry(down.run, [0, 0]))
  assert.equal(down.calls(), 3)
  for (const status of [400, 401, 404, 409]) {
    const refusal = flaky(9, { status })
    await assert.rejects(withRetry(refusal.run, [0, 0]))
    assert.equal(refusal.calls(), 1)
  }
})
