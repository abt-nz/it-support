// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
'use strict'
// The picture is late (PROTOCOL.md R→V `picture_late {late}`): the text in both languages, the banner while the period lasts, its place
// behind a failure of the screen, the other states, a reconnect, and controls that stay on.
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const core = require('./viewer.js')
let JSDOM = null
try { JSDOM = require('jsdom').JSDOM } catch (_) {}
const tdom = JSDOM ? test : test.skip

const HTML = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8')
const JS = fs.readFileSync(path.join(__dirname, 'viewer.js'), 'utf8')
const LANG_KEY = 'it-support-viewer-lang'
const tick = (ms = 0) => new Promise((r) => setTimeout(r, ms))
const doms = []
test.after(() => doms.forEach((d) => d.window.close()))

const LATE = {
  en: 'The picture is late: the PC may already show something else.',
  ru: 'Изображение отстаёт: на экране ПК уже может быть другое.',
}
const ON = { t: 'picture_late', late: true }
const OFF = { t: 'picture_late', late: false }
const FAILURE = { t: 'screen_error', code: 'capture', step: 'bitblt', errno: 5 }

// ---------------------------------------------------------------- harness

/** A page with its first socket open. Retry timers are held: the test runs them. */
function boot({ lang = 'en' } = {}) {
  const dom = new JSDOM(HTML, { url: 'https://acme.test:8443/t/1001/support/view#k=TICKET1', runScripts: 'outside-only', pretendToBeVisual: true })
  doms.push(dom)
  const w = dom.window
  w.localStorage.setItem(LANG_KEY, lang)
  const env = { w, d: w.document, sockets: [], timers: [] }
  env.$ = (id) => env.d.getElementById(id)
  env.ws = () => env.sockets[env.sockets.length - 1]
  env.banner = () => env.$('banner').textContent
  env.level = () => env.$('banner').getAttribute('data-level')
  const real = w.setTimeout.bind(w)
  w.setTimeout = (fn, ms, ...a) => (ms >= 1000 ? (env.timers.push({ fn, ms }), 0) : real(fn, ms, ...a))
  w.WebSocket = class FakeWS {
    static OPEN = 1
    constructor() { this.readyState = 0; this.sent = []; this.bufferedAmount = 0; env.sockets.push(this) }
    send(d) { this.sent.push(d) }
    close() { this.readyState = 3 }
    open() { this.readyState = 1; this.onopen && this.onopen({}) }
    lose(code) { this.readyState = 3; this.onclose && this.onclose({ code }) }
    push(o) { this.onmessage({ data: JSON.stringify(o) }) }
    tile(monitor = 0) {
      const b = Buffer.alloc(24)
      b.writeUInt8(0x01, 0); b.writeUInt8(3, 1); b.writeUInt8(monitor, 2); b.writeUInt32BE(1, 4)
      b.writeUInt16BE(64, 12); b.writeUInt16BE(64, 14); b.writeUInt16BE(1920, 16); b.writeUInt16BE(1080, 18)
      this.onmessage({ data: b.buffer.slice(b.byteOffset, b.byteOffset + b.length) })
    }
  }
  w.HTMLCanvasElement.prototype.getContext = () => ({ drawImage() {} })
  w.HTMLCanvasElement.prototype.getBoundingClientRect = () => ({ left: 0, top: 0, width: 960, height: 540 })
  w.createImageBitmap = async () => ({ close() {} })
  w.eval(JS)
  env.ws().open()
  return env
}

const ATTACHED = {
  t: 'attached', session_id: 's1', pc_name: 'BUH-PC', operator: 'John', mode: 'ask', kind: 'manual', state: 'active', resume_token: 'RT1',
  participant_id: 'p1', monitors: [{ i: 0, x: 0, y: 0, w: 1920, h: 1080, primary: true }],
}

/** An attached page of a session in `state`. */
function attached({ lang = 'en', state = 'active' } = {}) {
  const env = boot({ lang })
  env.ws().push({ ...ATTACHED, state })
  env.ws().push({ t: 'state', state })
  return env
}

function choose(env, id, value) {
  const s = env.$(id)
  s.value = value
  s.dispatchEvent(new env.w.Event('input', { bubbles: true }))
  s.dispatchEvent(new env.w.Event('change', { bubbles: true }))
}

/** `check(lang)` in the language of the page, then after a switch to the other one, then switched back. */
function bothLanguages(env, check) {
  const first = env.$('lang').value
  check(first)
  for (const lang of [first === 'en' ? 'ru' : 'en', first]) {
    choose(env, 'lang', lang)
    check(lang)
  }
}

const isLate = (env) => bothLanguages(env, (l) => {
  assert.equal(env.banner(), LATE[l])
  assert.equal(env.level(), 'warn')
})

const isActive = (env) => bothLanguages(env, (l) => {
  assert.equal(env.banner(), core.TEXTS[l].active)
  assert.equal(env.level(), 'ok')
})

async function tile(env) {
  env.ws().tile(0)
  await env.w.supportViewer.settled()
  await tick()
}

// ---------------------------------------------------------------- the text

test('the text of both languages', () => {
  for (const lang of ['en', 'ru']) assert.equal(core.TEXTS[lang].pictureLate, LATE[lang])
})

// ---------------------------------------------------------------- the banner while the picture is late

for (const lang of ['en', 'ru']) {
  tdom(`${lang}: a late picture is a warning until the relay says it is over`, () => {
    const env = attached({ lang })
    env.ws().push(ON)
    isLate(env)
    env.ws().push(ON)
    isLate(env)
    env.ws().push(OFF)
    isActive(env)
    assert.equal(env.ws().readyState, 1, 'the session goes on')
  })
}

tdom('a tile does not clear it', async () => {
  const env = attached()
  env.ws().push(ON)
  await tile(env)
  await tile(env)
  isLate(env)
})

// ---------------------------------------------------------------- beside a failure of the screen

for (const [name, first, second] of [['before', ON, FAILURE], ['after', FAILURE, ON]]) {
  tdom(`a failure of the screen goes before the late picture, which comes ${name} it`, async () => {
    const env = attached()
    env.ws().push(first)
    env.ws().push(second)
    const failed = env.banner()
    assert.equal(failed, core.TEXTS.en.screenErrorNow(core.TEXTS.en.screenCodes.capture + ' (capture/bitblt, ' + core.TEXTS.en.screenErrno(5) + ')'))
    assert.equal(env.level(), 'warn')
    await tile(env) // the failure is over, the picture is still late
    isLate(env)
    env.ws().push(OFF)
    isActive(env)
  })
}

tdom('the end of the late period leaves the failure of the screen; its recovery then says active', async () => {
  const env = attached()
  env.ws().push(ON)
  env.ws().push(FAILURE)
  const failed = env.banner()
  env.ws().push(OFF)
  assert.equal(env.banner(), failed)
  assert.equal(env.level(), 'warn')
  await tile(env)
  isActive(env)
})

// ---------------------------------------------------------------- the other states

tdom('before the session is active the banner stays, and the late picture is said when it starts', () => {
  const env = attached({ state: 'pending_consent' })
  const waiting = env.banner()
  const level = env.level()
  assert.notEqual(waiting, LATE.en)
  env.ws().push(ON)
  assert.equal(env.banner(), waiting)
  assert.equal(env.level(), level)
  env.ws().push({ t: 'state', state: 'active' })
  isLate(env)
})

tdom('after the end the banner is that of the end', () => {
  const env = attached()
  env.ws().push({ t: 'state', state: 'ended', reason: 'client_abort' })
  const ended = env.banner()
  for (const m of [ON, OFF]) {
    env.ws().push(m)
    assert.equal(env.banner(), ended)
    assert.equal(env.level(), 'error')
  }
})

tdom('a reconnect forgets it, the relay says it again', () => {
  const env = attached()
  env.ws().push(ON)
  isLate(env)
  env.ws().lose(1011)
  assert.equal(env.banner(), core.TEXTS.en.lost)
  env.timers.pop().fn()
  assert.equal(env.sockets.length, 2)
  env.ws().open()
  env.ws().push(ATTACHED)
  env.ws().push({ t: 'state', state: 'active' })
  isActive(env)
  env.ws().push(ON)
  isLate(env)
})

// ---------------------------------------------------------------- an unknown shape, and the controls

tdom('only the JSON value true means late; no other shape breaks the page', () => {
  for (const m of [{}, { late: 'true' }, { late: 1 }, { late: null }, { late: {} }, { late: [true] }, { age_s: 12 }]) {
    const env = attached()
    env.ws().push({ t: 'picture_late', ...m })
    assert.equal(env.banner(), core.TEXTS.en.active, JSON.stringify(m))
    env.ws().push(ON)
    assert.equal(env.banner(), LATE.en, JSON.stringify(m))
    env.ws().push({ t: 'picture_late', ...m })
    assert.equal(env.banner(), core.TEXTS.en.active, JSON.stringify(m))
  }
  const env = attached()
  env.ws().push({ ...ON, age_s: 61, more: '<b>x</b>' })
  assert.equal(env.banner(), LATE.en)
  assert.equal(env.$('banner').children.length, 0)
})

tdom('the controls stay on while the picture is late', () => {
  const env = attached()
  const controls = () => [...env.d.querySelectorAll('button, select, input, textarea')]
    .map((e) => [e.id, e.disabled, e.classList.contains('hidden')])
  const before = controls()
  assert.ok(before.length > 0)
  env.ws().push(ON)
  assert.deepEqual(controls(), before)
  assert.equal(env.$('quality').disabled, false)
  const sent = env.ws().sent.length
  choose(env, 'quality', '40')
  assert.ok(env.ws().sent.length > sent, 'the page still sends what the person does')
  assert.equal(env.banner(), LATE.en)
})
