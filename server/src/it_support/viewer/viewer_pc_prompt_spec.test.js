// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
'use strict'
// The PC user is being asked about another operator (PROTOCOL.md `pc_prompt`): the banner in both languages, its place before the
// other causes, and input that the page goes on sending.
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

const ASKED = {
  en: 'The PC user is being asked about another operator. Your mouse and keyboard do nothing until they answer.',
  ru: 'Пользователя ПК спрашивают о подключении ещё одного оператора. До его ответа ваши мышь и клавиатура не действуют.',
}

// ---------------------------------------------------------------- harness

/** A page with its first socket open. */
function boot({ lang = 'en' } = {}) {
  const dom = new JSDOM(HTML, { url: 'https://acme.test:8443/t/1001/support/view#k=TICKET1', runScripts: 'outside-only', pretendToBeVisual: true })
  doms.push(dom)
  const w = dom.window
  w.localStorage.setItem(LANG_KEY, lang)
  const env = { w, d: w.document, sockets: [], draws: 0 }
  env.$ = (id) => env.d.getElementById(id)
  env.ws = () => env.sockets[env.sockets.length - 1]
  env.banner = () => env.$('banner').textContent
  env.level = () => env.$('banner').getAttribute('data-level')
  const real = w.setTimeout.bind(w)
  w.setTimeout = (fn, ms, ...a) => (ms >= 1000 ? 0 : real(fn, ms, ...a)) // no reconnect by itself
  w.WebSocket = class FakeWS {
    static OPEN = 1
    constructor() { this.readyState = 0; this.sent = []; this.bufferedAmount = 0; env.sockets.push(this) }
    send(d) { this.sent.push(d) }
    close() { this.readyState = 3 }
    open() { this.readyState = 1; this.onopen && this.onopen({}) }
    push(o) { this.onmessage({ data: JSON.stringify(o) }) }
    tile(monitor = 0) {
      const b = Buffer.alloc(24)
      b.writeUInt8(0x01, 0); b.writeUInt8(3, 1); b.writeUInt8(monitor, 2); b.writeUInt32BE(1, 4)
      b.writeUInt16BE(64, 12); b.writeUInt16BE(64, 14); b.writeUInt16BE(1920, 16); b.writeUInt16BE(1080, 18)
      this.onmessage({ data: b.buffer.slice(b.byteOffset, b.byteOffset + b.length) })
    }
  }
  w.HTMLCanvasElement.prototype.getContext = () => ({ drawImage() { env.draws += 1 } })
  w.HTMLCanvasElement.prototype.getBoundingClientRect = () => ({ left: 0, top: 0, width: 960, height: 540 })
  w.createImageBitmap = async () => ({ close() {} })
  w.eval(JS)
  env.ws().open()
  return env
}

const MONITORS = [{ i: 0, x: 0, y: 0, w: 1920, h: 1080, primary: true }, { i: 1, x: 1920, y: 0, w: 1280, h: 1024, primary: false }]

const ATTACHED = { t: 'attached', session_id: 's1', pc_name: 'BUH-PC', operator: 'John', mode: 'ask', kind: 'manual', state: 'active',
  monitors: MONITORS, resume_token: 'RT1', participant_id: 'p1', link_reuse_s: 3600 }

/** An attached page of an active session that has no picture yet. */
function attached(opts = {}) {
  const env = boot(opts)
  env.ws().push(ATTACHED)
  env.ws().push({ t: 'state', state: 'active' })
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

const open = (env) => env.ws().push({ t: 'pc_prompt', open: true })
const close = (env) => env.ws().push({ t: 'pc_prompt', open: false })

// ---------------------------------------------------------------- the banner

test('the text of both languages', () => {
  for (const lang of ['en', 'ru']) assert.equal(core.TEXTS[lang].pcAsked, ASKED[lang])
})

for (const lang of ['en', 'ru']) {
  tdom(`${lang}: a warning while the PC asks, gone when it has the answer`, () => {
    const env = attached({ lang })
    open(env)
    bothLanguages(env, (l) => {
      assert.equal(env.banner(), ASKED[l])
      assert.equal(env.level(), 'warn')
    })
    close(env)
    bothLanguages(env, (l) => {
      assert.equal(env.banner(), core.TEXTS[l].active)
      assert.equal(env.level(), 'ok')
    })
  })
}

tdom('it stands before the cause of a missing picture and a late picture, which show again afterwards', async () => {
  const env = attached()
  const report = { code: 'capture', step: 'bitblt', errno: 5 }
  env.ws().push({ t: 'screen_error', ...report })
  const failed = env.banner()
  open(env)
  assert.equal(env.banner(), ASKED.en)
  env.ws().push({ t: 'screen_error', ...report })
  env.ws().push({ t: 'picture_late', late: true })
  assert.equal(env.banner(), ASKED.en)
  close(env)
  assert.equal(env.banner(), failed)
  open(env)
  env.ws().tile(0)
  await env.w.supportViewer.settled()
  await tick()
  assert.equal(env.banner(), ASKED.en, 'a tile does not take it away')
  close(env)
  assert.equal(env.banner(), core.TEXTS.en.pictureLate)
})

tdom('a new attach forgets it: the relay says it again when a prompt still stands', () => {
  const env = attached()
  open(env)
  env.ws().push(ATTACHED)
  assert.equal(env.banner(), core.TEXTS.en.active)
  open(env)
  assert.equal(env.banner(), ASKED.en)
})

tdom('it does not replace the end of the session', () => {
  const env = attached()
  env.ws().push({ t: 'state', state: 'ended', reason: 'client_abort' })
  const end = env.banner()
  open(env)
  assert.equal(env.banner(), end)
})

// ---------------------------------------------------------------- input

tdom('the page goes on sending input: the PC decides what it takes', async () => {
  const env = attached()
  open(env)
  for (const type of ['keydown', 'keyup']) {
    env.$('screen').dispatchEvent(new env.w.KeyboardEvent(type, { key: 'a', code: 'KeyA', bubbles: true, cancelable: true }))
  }
  await tick(40)
  const sent = env.ws().sent.map((d) => JSON.parse(d)).filter((m) => m.t === 'input').flatMap((m) => m.ev)
  assert.deepEqual(sent, [{ k: 'key', code: 'KeyA', down: true }, { k: 'key', code: 'KeyA', down: false }])
  assert.equal(env.$('endBtn').disabled, false)
})
