// The Plan toggle and the operator's last word on the chat (GitHub #40).
//
//   cd web && npm test
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { PlanToggles, type PlanWord } from './planToggle'

const KEY = 'chat'
const word = (open: boolean, n: number, ...said: string[]): PlanWord => ({ open, n, said })

function store() {
  const kept = new Map<string, string>()
  return {
    getItem: (k: string) => kept.get(k) ?? null,
    setItem: (k: string, v: string) => { kept.set(k, v) },
    removeItem: (k: string) => { kept.delete(k) },
  }
}

/** A window of a browser; `reload` is a new page over the same stores. */
function openWindow(browser = store()) {
  const own = store()
  const page = () => new PlanToggles(() => [own, browser])
  return { toggles: page(), reload() { this.toggles = page() } }
}

test('the toggle shows what was said last, on whichever device', () => {
  const { toggles } = openWindow()
  assert.equal(toggles.shown(KEY), false)
  toggles.heard(KEY, word(true, 5, 'desk'), false)
  assert.equal(toggles.shown(KEY), true)
  assert.equal(toggles.shown('another'), false, 'each chat for itself')
  toggles.heard(KEY, word(false, 4), false)
  assert.equal(toggles.shown(KEY), true, 'an answer that came late')
  toggles.heard(KEY, word(false, 6, 'desk', 'plan'), false)
  assert.equal(toggles.shown(KEY), false)
})

test('a choice made here stays until the server knows it', () => {
  const { toggles } = openWindow()
  toggles.clicked(KEY, true)
  toggles.heard(KEY, word(false, 1, 'phone'), false)
  assert.equal(toggles.shown(KEY), true)
  toggles.sent(KEY, true, 'mine')
  toggles.heard(KEY, word(false, 2, 'phone', 'phone2'), false)
  assert.equal(toggles.shown(KEY), true, 'on its way')
  toggles.heard(KEY, word(false, 4, 'phone2', 'mine', 'approval'), false)
  assert.equal(toggles.shown(KEY), false, 'it arrived, and its plan was approved meanwhile')
  toggles.clicked(KEY, false)
  toggles.heard(KEY, word(true, 5, 'phone3'), false)
  assert.equal(toggles.shown(KEY), true, 'a plan asked for since')
})

test('it is not pulled away from under a message, except by an approval given here', () => {
  const window = openWindow()
  window.toggles.heard(KEY, word(true, 1), false)
  window.reload()                                 // a phone drops the page and brings the draft back
  assert.equal(window.toggles.shown(KEY), true)
  window.toggles.heard(KEY, word(false, 2), true)
  assert.equal(window.toggles.shown(KEY), true)
  window.reload()
  window.toggles.heard(KEY, word(false, 3), false)
  assert.equal(window.toggles.shown(KEY), true, 'from here on it is the choice of this window')
  window.toggles.heard(KEY, word(true, 4), true)
  window.toggles.approved(KEY, 'mine')
  assert.equal(window.toggles.shown(KEY), true, 'until the server says so: another plan may be waiting')
  window.toggles.heard(KEY, word(false, 5, 'approval', 'mine'), true)
  assert.equal(window.toggles.shown(KEY), false)
})

test('two windows of one browser: each keeps its own choice, a new one starts with the last', () => {
  const browser = store()
  const [a, b] = [openWindow(browser), openWindow(browser)]
  a.toggles.clicked(KEY, true)
  assert.equal(openWindow(browser).toggles.shown(KEY), true)
  b.toggles.sent(KEY, false, 'm')
  b.toggles.heard(KEY, word(false, 1, 'm'), false)
  a.reload()
  assert.equal(a.toggles.shown(KEY), true)
  assert.equal(openWindow(browser).toggles.shown(KEY), false)
})

test('what earlier versions kept', () => {
  for (const [text, on] of [['1', true], ['0', false], ['{', false], ['null', false]] as const) {
    const browser = store()
    browser.setItem(KEY, text)
    const { toggles } = openWindow(browser)
    assert.equal(toggles.shown(KEY), on, text)
    toggles.heard(KEY, word(true, 1), false)
    assert.equal(toggles.shown(KEY), true, text)
  }
  assert.equal(new PlanToggles(() => { throw new Error('no storage') }).shown(KEY), false)
})

// Two windows of one browser and a phone, one chat, a slow and lossy line, and an operator who does
// everything in any order.
test('no order of events switches the toggle off behind the operator', () => {
  interface Device {
    window: ReturnType<typeof openWindow>
    draft: boolean
    line: (() => void)[]        // on its way, in either direction
    heard: number
    choice?: boolean            // clicked here, not sent yet
    sent?: string               // the last message, and nothing clicked since
    asked?: boolean             // it asked for a plan
    kept?: boolean              // left on for the sake of a draft
    approved?: string
    off: number                 // switched off here, or sent so, with this word known
  }
  let seed = 7
  const random = (below: number) => { seed = (seed * 1103515245 + 12345) % 2 ** 31; return Math.floor(seed / 65536) % below }
  const seen = { off: 0, kept: 0, settled: 0 }
  for (let run = 0; run < 4000; run++) {
    const desk = store()
    const devices: Device[] = [desk, desk, store()].map(browser =>
      ({ window: openWindow(browser), draft: false, line: [], heard: 0, off: -1 }))
    const shows = (d: Device) => d.window.toggles.shown(KEY)
    devices.forEach(shows)      // all are open from the start
    const said: { on: boolean; id: string }[] = []
    let ids = 0
    const last = (): PlanWord => ({
      open: !!said.length && said[said.length - 1].on, n: said.length, said: said.slice(-8).map(s => s.id) })
    const hear = (d: Device, w: PlanWord) => {
      const before = shows(d)
      const news = w.n > d.heard
      d.window.toggles.heard(KEY, w, d.draft)
      if (news) d.heard = w.n
      if (before && !w.open && news && d.draft && shows(d)) { d.kept = true; seen.kept++ }
      if (!before || shows(d)) return
      seen.off++
      const known = said.slice(0, w.n).map(s => s.id)
      assert.equal(w.open, false)
      assert.ok(!d.draft || known[known.length - 1] === d.approved, 'under a message')
      assert.notEqual(d.choice, true, 'against a choice made here')
      assert.ok(!d.sent || !d.asked || known.includes(d.sent), 'while its own message was on its way')
    }
    const say = (on: boolean, id: string) => {
      said.push({ on, id })
      const w = last()
      for (const d of devices) if (random(4)) d.line.push(() => hear(d, w))      // one in four is lost
    }
    for (let step = 0; step < 50; step++) {
      const d = devices[random(3)]
      const shown = shows(d)
      const id = `m${++ids}`
      switch (random(9)) {
        case 0:
          d.window.toggles.clicked(KEY, !shown)
          Object.assign(d, { choice: !shown, sent: undefined, kept: false, off: shown ? d.heard : d.off })
          break
        case 1: d.draft = !d.draft; break
        case 2:
          d.window.toggles.sent(KEY, shown, id)
          Object.assign(d, { draft: false, choice: undefined, sent: id, asked: shown, kept: false, off: shown ? d.off : d.heard })
          if (random(5)) d.line.push(() => say(shown, id))       // one in five does not get through
          assert.equal(shows(d), shown, 'a message leaves the toggle as it is')
          break
        case 3:
          d.window.toggles.approved(KEY, id)
          Object.assign(d, { choice: undefined, sent: undefined, kept: false, approved: id })
          say(false, id)
          break
        case 4:
          d.window.reload()
          d.heard = 0         // the first word is news again
          d.approved = undefined
          assert.ok(!shown || shows(d), 'switched off by a reload')
          if (!shown && shows(d)) d.kept = true       // nothing was known here, and the other window has chosen
          break
        case 5: { const w = last(); if (w.n) d.line.push(() => hear(d, w)); break }       // a look at the chats
        default: d.line.splice(random(Math.min(d.line.length, 3) || 1), 1)[0]?.()
      }
    }
    for (const d of devices) while (d.line.length) d.line.shift()!()
    const w = last()
    for (const d of devices) {
      if (w.n) hear(d, w)
      if (w.open && d.off < w.n) assert.equal(shows(d), true, 'off, though a plan was asked for last')
      if (w.n && !w.open && !d.choice && !d.kept && (!d.sent || w.said.includes(d.sent))) {
        seen.settled++
        assert.equal(shows(d), false, 'on, though nobody wants it here')
      }
    }
  }
  assert.ok(Math.min(seen.off, seen.kept, seen.settled) > 500, JSON.stringify(seen))
})
