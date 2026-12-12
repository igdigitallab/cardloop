// Progress notes as sealed feed fragments (lib/progressNotes.ts).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { answerText, appendNote } from './progressNotes'
import type { ChatMessage } from '../types'

let n = 0
const nextId = () => `t-${++n}`
const asst = (extra: Partial<ChatMessage> = {}): ChatMessage =>
  ({ id: nextId(), role: 'assistant', text: '', tools: [], streaming: true, ...extra })
const user = (text: string): ChatMessage =>
  ({ id: nextId(), role: 'user', text, tools: [], streaming: false })
const tool = { name: 'Bash', kind: 'bash', command: 'ls' } as unknown as ChatMessage['tools'][number]

test('a note replaces the empty placeholder of a turn and opens a new one after itself', () => {
  const out = appendNote([user('go'), asst()], 'Reading the config first.', nextId)
  assert.equal(out.length, 3)
  assert.deepEqual([out[1].text, out[1].note, out[1].streaming], ['Reading the config first.', true, false])
  assert.deepEqual([out[2].text, out[2].streaming, out[2].note], ['', true, undefined])
})

test('an open text bubble is closed, not overwritten', () => {
  const out = appendNote([asst({ text: 'Short remark.' })], 'Now the tests.', nextId)
  assert.deepEqual(out.map(m => [m.text, m.streaming]),
    [['Short remark.', false], ['Now the tests.', false], ['', true]])
})

test('an open tool bubble is closed and keeps its tools', () => {
  const out = appendNote([asst({ tools: [tool] })], 'One failure, looking at it.', nextId)
  assert.equal(out[0].tools.length, 1)
  assert.equal(out[0].streaming, false)
  assert.equal(out[1].note, true)
})

test('two notes in a row stay two fragments', () => {
  const once = appendNote([asst()], 'first', nextId)
  const twice = appendNote(once, 'second', nextId)
  assert.deepEqual(twice.filter(m => m.note).map(m => m.text), ['first', 'second'])
  assert.equal(twice.filter(m => m.streaming).length, 1)
})

test('the run tags of the bubble before it are carried to the note and to the new placeholder', () => {
  const out = appendNote([asst({ bgRun: true, runId: 'r1' })], 'woke up', nextId)
  assert.deepEqual(out.map(m => [m.bgRun, m.runId]), [[true, 'r1'], [true, 'r1']])
})

test('with nothing open (feed ends on a user message) the note still lands as an assistant fragment', () => {
  const out = appendNote([user('go')], 'starting', nextId)
  assert.deepEqual(out.map(m => m.role), ['user', 'assistant', 'assistant'])
  assert.equal(out[1].bgRun, undefined)
})

test('copying a turn takes the answer and leaves the notes out', () => {
  const frags = [asst({ text: 'note', note: true }), asst({ tools: [tool] }), asst({ text: 'Done: 3 files.' })]
  assert.equal(answerText(frags), 'Done: 3 files.')
})
