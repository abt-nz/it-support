// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
'use strict'
// Until a socket is `attached` the viewer sends only its first message and `reopen` on it (PROTOCOL.md).
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
let JSDOM = null
try { JSDOM = require('jsdom').JSDOM } catch (_) {}
const tdom = JSDOM ? test : test.skip

const CHUNK = 262144

class FakeWS {
  constructor(url) {
    this.url = url; this.readyState = 0; this.sent = []; this.bufferedAmount = 0
    FakeWS.all.push(this)
    setTimeout(() => { this.readyState = 1; this.onopen && this.onopen({}) }, 0)
  }
  send(d) { this.sent.push(d); this.onSent && this.onSent(d) }
  // as in a browser, the close event of close() arrives later
  close(code = 1000) { if (this.readyState === 3) return; this.readyState = 3; setTimeout(() => this.onclose && this.onclose({ code }), 0) }
  lose(code) { this.readyState = 3; this.onclose && this.onclose({ code }) }
  push(o) { this.onmessage && this.onmessage({ data: JSON.stringify(o) }) }
  json() { return this.sent.filter((s) => typeof s === 'string').map((s) => JSON.parse(s)) }
  binary() { return this.sent.filter((s) => typeof s !== 'string') }
  types() { return this.json().map((m) => m.t) }
}
FakeWS.all = []
FakeWS.OPEN = 1

const tick = (ms = 0) => new Promise((r) => setTimeout(r, ms))
async function until(pred, ms = 8000) {
  const end = Date.now() + ms
  while (!pred()) {
    assert.ok(Date.now() < end, 'condition not reached')
    await tick(10)
  }
}

const doms = []
test.after(() => doms.forEach((d) => d.window.close()))

function boot() {
  FakeWS.all = []
  const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8')
  const dom = new JSDOM(html, { url: 'https://acme.test:8443/t/1001/support/view#k=TICKET1', runScripts: 'outside-only', pretendToBeVisual: true })
  doms.push(dom)
  const w = dom.window
  w.localStorage.setItem('it-support-viewer-lang', 'ru') // the assertions below are on the Russian texts
  w.localStorage.setItem('it-support-link:TICKET1', JSON.stringify({ s: 'S1', at: Date.now() }))
  w.HTMLCanvasElement.prototype.getContext = () => ({ drawImage() {} })
  w.HTMLCanvasElement.prototype.getBoundingClientRect = () => ({ left: 0, top: 0, width: 960, height: 540 })
  w.WebSocket = FakeWS
  w.createImageBitmap = async () => ({ close() {} })
  // Short timers can be held back, so that a test decides when a waiting upload goes on.
  const env = { w, d: w.document, hold: false, held: [] }
  const real = w.setTimeout.bind(w)
  w.setTimeout = (fn, ms, ...a) => (env.hold && ms <= 100 ? (env.held.push(fn), 0) : real(fn, ms, ...a))
  w.eval(fs.readFileSync(path.join(__dirname, 'viewer.js'), 'utf8'))
  return env
}

const ATTACHED = {
  t: 'attached', session_id: 's1', pc_name: 'PC', operator: 'Иван', mode: 'ask', kind: 'manual', state: 'active', resume_token: 'RT1',
  link_reuse_s: 3600, monitors: [{ i: 0, x: 0, y: 0, w: 1920, h: 1080, primary: true }, { i: 1, x: 1920, y: 0, w: 1280, h: 1024 }],
}
const FIRST = { t: 'attach', ticket: 'TICKET1', link_secret: 'S1' }

async function socket(n) {
  await until(() => FakeWS.all.length >= n && FakeWS.all[n - 1].sent.length >= 1)
  assert.equal(FakeWS.all.length, n)
  return FakeWS.all[n - 1]
}

const $ = (env, id) => env.d.getElementById(id)

function fileOf(env, size, read) {
  return { name: 'f.bin', size, arrayBuffer: read || (async () => new ArrayBuffer(size)) }
}

function drop(env, file) {
  const e = new env.w.Event('drop', { bubbles: true, cancelable: true })
  e.dataTransfer = { types: ['Files'], files: [file] }
  $(env, 'screenWrap').dispatchEvent(e)
}

/** Use every control that sends something, whether it is enabled or not. */
function useEverything(env) {
  const { w, d } = env
  d.querySelectorAll('button, input, select, textarea').forEach((e) => { if (e.id !== 'fileInput') e.disabled = false })
  $(env, 'clipText').value = 'text'
  $(env, 'downloadPath').value = 'C:\\data\\report.txt'
  for (const id of ['clipSend', 'clipFetch', 'downloadGo', 'sasBtn', 'endBtn', 'endBtn']) $(env, id).click()
  for (const id of ['monitor', 'quality']) $(env, id).dispatchEvent(new w.Event('change', { bubbles: true }))
  const typed = new w.Event('input', { bubbles: true })
  Object.assign(typed, { inputType: 'insertText', data: 'q' })
  $(env, 'kbd').dispatchEvent(typed)
  $(env, 'screen').dispatchEvent(new w.KeyboardEvent('keydown', { key: 'a', code: 'KeyA', bubbles: true, cancelable: true }))
  for (const type of ['pointerdown', 'pointermove', 'pointerup']) {
    const e = new w.Event(type, { bubbles: true, cancelable: true })
    Object.assign(e, { pointerId: 1, pointerType: 'mouse', button: 0, clientX: 10, clientY: 10 })
    $(env, 'screen').dispatchEvent(e)
  }
  drop(env, fileOf(env, 3))
}

async function usesReach(env, ws) {
  useEverything(env)
  await until(() => ['clip_send', 'clip_fetch', 'file_get', 'screen_config', 'end'].every((t) => ws.types().includes(t)))
}

tdom('before attached nothing but the first message is sent', async () => {
  const env = boot()
  const ws = await socket(1)
  useEverything(env)
  await tick(100)
  assert.equal(ws.sent.length, 1)
  assert.deepEqual(ws.json(), [FIRST])
  ws.push(ATTACHED)
  await usesReach(env, ws) // the same controls do send once attached
})

tdom('after a reconnect nothing but the first message is sent until attached', async () => {
  const env = boot()
  const ws = await socket(1)
  ws.push(ATTACHED)
  ws.lose(1006)
  const ws2 = await socket(2)
  useEverything(env)
  await tick(100)
  assert.equal(ws2.sent.length, 1)
  ws2.push(ATTACHED)
  await usesReach(env, ws2)
})

tdom('an upload still being read at a reconnect is not sent on the new socket', async () => {
  const env = boot()
  const ws = await socket(1)
  ws.push(ATTACHED)
  let finishReading = null
  drop(env, fileOf(env, 3, () => new Promise((r) => { finishReading = () => r(new ArrayBuffer(3)) })))
  await until(() => finishReading)
  ws.lose(1006)
  const ws2 = await socket(2)
  finishReading()
  await until(() => $(env, 'transfers').textContent.includes('связь потеряна'))
  ws2.push(ATTACHED)
  await tick(100)
  assert.equal(ws2.sent.length, 1)
  assert.equal(ws.types().includes('file_put'), false)
})

for (const when of ['before', 'after']) {
  tdom('chunks of an interrupted upload never go to the next socket (it goes on ' + when + ' attached)', async () => {
    const env = boot()
    const ws = await socket(1)
    ws.push(ATTACHED)
    // after the first chunk the socket is full, so the upload waits
    ws.onSent = (d) => { if (typeof d !== 'string') { ws.bufferedAmount = CHUNK * 9; env.hold = true } }
    drop(env, fileOf(env, CHUNK * 2 + 10))
    await until(() => env.held.length > 0)
    ws.lose(1006)
    const ws2 = await socket(2)
    if (when === 'after') ws2.push(ATTACHED)
    env.hold = false
    env.held.splice(0).forEach((fn) => fn())
    await until(() => $(env, 'transfers').textContent.includes('связь потеряна'))
    if (when === 'before') ws2.push(ATTACHED)
    await tick(100)
    assert.equal(ws.binary().length, 1)
    assert.equal(ws2.binary().length, 0)
    assert.equal(ws2.types().includes('file_put'), false)
    // and a new upload works
    drop(env, fileOf(env, 5))
    await until(() => ws2.binary().length === 1)
    assert.equal(ws2.types().includes('file_put'), true)
  })
}

tdom('after "request a new session" only attach and reopen are sent until attached', async () => {
  const env = boot()
  const ws = await socket(1)
  ws.push(ATTACHED)
  ws.push({ t: 'state', state: 'ended', reason: 'client_abort' })
  $(env, 'reopenBtn').click()
  const ws2 = await socket(2)
  await tick(20) // the old socket's close event has arrived
  useEverything(env)
  await tick(100)
  assert.deepEqual(ws2.json(), [FIRST])
  assert.equal(ws2.binary().length, 0)
  ws2.push({ t: 'link_ended', pc_name: 'PC', reason: 'client_abort' })
  assert.deepEqual(ws2.json(), [FIRST, { t: 'reopen' }])
  ws2.push({ t: 'reopening', pc_name: 'PC' })
  useEverything(env)
  await tick(100)
  assert.equal(ws2.sent.length, 2)
  ws2.push({ ...ATTACHED, session_id: 's2', resume_token: 'RT2' })
  await usesReach(env, ws2)
  assert.equal(FakeWS.all.length, 2)
})

tdom('a page that opens into link_ended sends reopen on the click and nothing else', async () => {
  const env = boot()
  const ws = await socket(1)
  ws.push({ t: 'link_ended', pc_name: 'PC', reason: 'client_abort' })
  useEverything(env)
  await tick(100)
  assert.deepEqual(ws.json(), [FIRST])
  $(env, 'reopenBtn').click()
  assert.deepEqual(ws.json(), [FIRST, { t: 'reopen' }])
})

for (const code of [1009, 1013]) {
  tdom('close ' + code + ' is followed by a reconnect', async () => {
    const env = boot()
    const ws = await socket(1)
    if (code === 1009) ws.push(ATTACHED)
    else ws.push({ t: 'error', reason: 'rate_limited' })
    ws.lose(code)
    const ws2 = await socket(2)
    // only a page that had been attached marks its reconnect
    assert.deepEqual(ws2.json(), [code === 1009 ? { ...FIRST, reconnect: true } : FIRST])
  })
}
