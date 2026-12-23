// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
'use strict'
// Toolbar dropdown menu of the operator viewer (from the spec only).
// Assumed ids: menuBtn (the ☰ button in the header), menu (the dropdown).
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
let JSDOM = null
try { JSDOM = require('jsdom').JSDOM } catch (_) {}
const tdom = JSDOM ? test : test.skip

class FakeWS {
  constructor(url) { this.url = url; this.sent = []; this.readyState = 0; FakeWS.all.push(this); setTimeout(() => { this.readyState = 1; this.onopen && this.onopen({}) }, 0) }
  send(m) { this.sent.push(m) }
  close() { this.readyState = 3 }
  push(o) { this.onmessage && this.onmessage({ data: JSON.stringify(o) }) }
}
FakeWS.all = []
FakeWS.OPEN = 1
const tick = () => new Promise((r) => setTimeout(r, 10))
const doms = []
test.after(() => doms.forEach((d) => d.window.close()))

async function boot(attached, { attach = true } = {}) {
  FakeWS.all = []
  const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8')
  const dom = new JSDOM(html, { url: 'https://acme.test:8443/t/1001/support/view#k=T', runScripts: 'outside-only', pretendToBeVisual: true })
  doms.push(dom)
  const w = dom.window
  w.localStorage.setItem('it-support-viewer-lang', 'ru') // the assertions below are on the Russian texts
  w.HTMLCanvasElement.prototype.getContext = () => ({ drawImage() {} })
  w.WebSocket = FakeWS
  w.createImageBitmap = async () => ({ close() {} })
  w.eval(fs.readFileSync(path.join(__dirname, 'viewer.js'), 'utf8'))
  await tick()
  const ws = FakeWS.all[FakeWS.all.length - 1]
  if (attach) ws.push({ t: 'attached', session_id: 's1', pc_name: 'PC', operator: 'Иван', mode: 'ask', kind: 'manual', state: 'active', participant_id: 'p1', monitors: [{ i: 0, x: 0, y: 0, w: 1920, h: 1080, primary: true }, { i: 1, x: 1920, y: 0, w: 1920, h: 1080 }], resume_token: 'R', ...attached })
  return { ws, w, d: w.document }
}
const hidden = (el) => el.classList.contains('hidden') || el.hidden || el.style.display === 'none'
const $ = (d, id) => d.getElementById(id)
const mbtn = (d) => $(d, 'menuBtn')
const menu = (d) => $(d, 'menu')
const expanded = (d) => mbtn(d).getAttribute('aria-expanded')
const menuOpen = (d) => expanded(d) === 'true' && !hidden(menu(d))
const key = (w, target, k) => target.dispatchEvent(new w.KeyboardEvent('keydown', { key: k, code: k, bubbles: true, cancelable: true }))
const IDS = ['monitor', 'quality', 'kbdBtn', 'clipToggle', 'uploadBtn', 'downloadToggle', 'endBtn', 'fileInput', 'clipPanel', 'downloadPanel', 'uploadPanel', 'tools']

tdom('menu button sits in the header with aria attributes and an inline svg', async () => {
  const { d } = await boot({}, { attach: false })
  const b = mbtn(d)
  assert.ok(b, 'no #menuBtn')
  assert.ok(d.querySelector('header.bar').contains(b))
  assert.equal(b.getAttribute('aria-label'), 'Меню')
  assert.ok(b.hasAttribute('aria-haspopup'))
  assert.equal(b.getAttribute('aria-controls'), 'menu')
  assert.ok(menu(d), 'no #menu')
  assert.ok(b.querySelector('svg'))
})

tdom('menu starts closed', async () => {
  const { d } = await boot({})
  assert.equal(expanded(d), 'false')
  assert.ok(hidden(menu(d)))
})

tdom('click on the menu button toggles aria-expanded and visibility', async () => {
  const { d } = await boot({})
  mbtn(d).click()
  assert.ok(menuOpen(d))
  mbtn(d).click()
  assert.equal(expanded(d), 'false')
  assert.ok(hidden(menu(d)))
})

tdom('menu can open while the session is not connected, items stay disabled', async () => {
  const { d } = await boot({}, { attach: false })
  mbtn(d).click()
  assert.ok(menuOpen(d))
  assert.equal($(d, 'endBtn').disabled, true)
})

tdom('Esc closes the menu and returns focus to the button', async () => {
  const { w, d } = await boot({})
  mbtn(d).click()
  key(w, d.activeElement && menu(d).contains(d.activeElement) ? d.activeElement : d.body, 'Escape')
  assert.equal(expanded(d), 'false')
  assert.ok(hidden(menu(d)))
  assert.equal(d.activeElement, mbtn(d))
})

tdom('click outside closes the menu; click inside does not', async () => {
  const { w, d } = await boot({})
  mbtn(d).click()
  $(d, 'tools').dispatchEvent(new w.MouseEvent('click', { bubbles: true }))
  menu(d).dispatchEvent(new w.MouseEvent('click', { bubbles: true }))
  menu(d).dispatchEvent(new w.MouseEvent('mousedown', { bubbles: true }))
  assert.ok(menuOpen(d), 'clicks inside must keep it open')
  d.body.dispatchEvent(new w.MouseEvent('mousedown', { bubbles: true }))
  d.body.dispatchEvent(new w.MouseEvent('click', { bubbles: true }))
  assert.equal(expanded(d), 'false')
  assert.ok(hidden(menu(d)))
})

for (const [item, panelId] of [['clipToggle', 'clipPanel'], ['downloadToggle', 'downloadPanel'], ['uploadBtn', 'uploadPanel']]) {
  tdom(`clicking #${item} closes the menu and opens #${panelId}`, async () => {
    const { d } = await boot({})
    mbtn(d).click()
    assert.ok(menuOpen(d))
    assert.ok(menu(d).contains($(d, item)), `#${item} must be inside the menu`)
    $(d, item).click()
    assert.equal(expanded(d), 'false')
    assert.ok(hidden(menu(d)))
    assert.ok(!hidden($(d, panelId)), `#${panelId} should be visible`)
  })
}

tdom('an action (#kbdBtn) closes the menu', async () => {
  const { d } = await boot({})
  mbtn(d).click()
  $(d, 'kbdBtn').click()
  assert.equal(expanded(d), 'false')
})

tdom('changing Screen or Quality select keeps the menu open', async () => {
  const { w, d } = await boot({})
  mbtn(d).click()
  for (const id of ['monitor', 'quality']) {
    const s = $(d, id)
    assert.ok(menu(d).contains(s))
    if (s.options.length > 1) s.selectedIndex = s.options.length - 1
    s.dispatchEvent(new w.Event('change', { bubbles: true }))
    s.dispatchEvent(new w.MouseEvent('click', { bubbles: true }))
    assert.ok(menuOpen(d), `menu closed after #${id} change`)
  }
})

tdom('menu holds the selects first, then the five labelled actions each with an svg', async () => {
  const { d } = await boot({})
  const m = menu(d)
  const order = ['monitor', 'quality', 'kbdBtn', 'clipToggle', 'uploadBtn', 'downloadToggle', 'endBtn']
  let prev = -1
  for (const id of order) {
    const el = $(d, id)
    assert.ok(m.contains(el), id)
    const pos = [...m.querySelectorAll('*')].indexOf(el)
    assert.ok(pos > prev, `order: ${id}`)
    prev = pos
  }
  const labels = { kbdBtn: /Клавиатура/, clipToggle: /Буфер обмена/, uploadBtn: /Отправить файл/, downloadToggle: /Скачать файл/, endBtn: /Завершить/ }
  for (const [id, re] of Object.entries(labels)) {
    assert.match($(d, id).textContent, re)
    assert.ok($(d, id).querySelector('svg'), `${id} svg`)
  }
  assert.ok($(d, 'endBtn').classList.contains('danger'))
})

tdom('all original ids are still present', async () => {
  const { d } = await boot({}, { attach: false })
  for (const id of IDS) assert.ok($(d, id), `#${id} missing`)
})
