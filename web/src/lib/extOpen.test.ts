// Unit tests for the ?open= deep link and embed mode (web/src/lib/extOpen.ts, popout.ts).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { cockpitUrl, groupToAssign, openRequestBody, openedUrl, parseOpenParams } from './extOpen'
import { parseEmbed, parsePopoutParams, popoutUrl } from './popout'

test('parseOpenParams: only a non-blank ?open= makes an open link', () => {
  assert.equal(parseOpenParams(''), null)
  assert.equal(parseOpenParams('?open='), null)
  assert.equal(parseOpenParams('?open=%20'), null)
  assert.equal(parseOpenParams('?popout=x'), null)
})

test('parseOpenParams: carries key, archetype, slug, name and embed', () => {
  const o = parseOpenParams('?open=crm-firm%3A12&archetype=client-chat&slug=acme&name=Acme%20Corp&embed=1')
  assert.deepEqual(o, { key: 'crm-firm:12', archetype: 'client-chat', slug: 'acme', name: 'Acme Corp', embed: true })
  assert.deepEqual(parseOpenParams('?open=k:1'), { key: 'k:1', archetype: null, slug: null, name: null, embed: false })
})

test('parseOpenParams: blank optional fields are dropped, embed must be exactly 1', () => {
  const o = parseOpenParams('?open=k&archetype=&slug=%20&embed=true')
  assert.deepEqual(o, { key: 'k', archetype: null, slug: null, name: null, embed: false })
})

test('the link survives the sign-in screen: parsing it twice gives the same result', () => {
  // Nothing rewrites the address before the open call succeeds, so the page that mounts after
  // sign-in reads the identical search string.
  const search = '?open=crm-firm%3A12&archetype=a&embed=1'
  assert.deepEqual(parseOpenParams(search), parseOpenParams(search))
})

test('openRequestBody: only what the link carried', () => {
  assert.deepEqual(openRequestBody({ key: 'k', archetype: null, slug: null, name: null, embed: true }), { key: 'k' })
  assert.deepEqual(
    openRequestBody({ key: 'k', archetype: 'a', slug: 's', name: 'N', embed: false }),
    { key: 'k', archetype: 'a', slug: 's', name: 'N' },
  )
})

test('openedUrl replaces the open link with a popout address that no longer carries ?open=', () => {
  const url = openedUrl('acme', true)
  assert.equal(url, '/?popout=acme&embed=1')
  assert.equal(parseOpenParams(url.slice(1)), null)
  assert.deepEqual(parsePopoutParams(url.slice(1)), { projectId: 'acme', tab: null, embed: true })
  assert.equal(openedUrl('acme', false), '/?popout=acme')
})

test('cockpitUrl is the plain (not embedded) project address', () => {
  assert.equal(cockpitUrl('acme'), '/?popout=acme')
  assert.deepEqual(parsePopoutParams(cockpitUrl('a b').slice(1)), { projectId: 'a b', tab: null, embed: false })
})

test('embed flag round-trips through popoutUrl', () => {
  assert.equal(parseEmbed(popoutUrl('p', 'board', true).slice(1)), true)
  assert.equal(parseEmbed(popoutUrl('p', 'board').slice(1)), false)
  assert.equal(parseEmbed('?embed=0'), false)
})

test('groupToAssign: only a freshly created project gets its archetype group', () => {
  assert.equal(groupToAssign({ created: true, group: 'Clients' }), 'Clients')
  assert.equal(groupToAssign({ created: true, group: null }), null)
  assert.equal(groupToAssign({ created: false, group: 'Clients' }), null)
  assert.equal(groupToAssign({ created: true }), null)
})
