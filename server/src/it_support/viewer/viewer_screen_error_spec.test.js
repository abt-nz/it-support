// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
'use strict'
// Why there is no screen image (PROTOCOL.md `screen_error`, `cause`): the texts in both languages, the banner while the PC reports a
// failure, the recovery, and the three ends of `no_screen_stream`, of the session and on a link opened afterwards.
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
const LINK_KEY = 'it-support-link:TICKET1'
const tick = (ms = 0) => new Promise((r) => setTimeout(r, ms))
const doms = []
test.after(() => doms.forEach((d) => d.window.close()))

// ---------------------------------------------------------------- the expected texts

const EXPECTED = {
  en: {
    now: (why) => 'No screen image from the PC: ' + why + '. The PC keeps trying.',
    reported: (why) => 'no screen image came from the PC: ' + why,
    none_reported: 'no screen image came from the PC, and the PC reported no failure',
    agent_too_old: 'no screen image came from the PC; the program on the PC cannot report the cause, update it',
    codes: {
      monitors: 'Windows does not list the screen to show',
      desktop: 'the program on the PC has no access to the current Windows desktop',
      capture: 'Windows did not let the program copy the screen',
      encode: 'the picture could not be encoded',
      other: 'error on the PC',
    },
    errno: (n) => 'Windows error ' + n,
    ended: 'Session ended: ',
    linkEnded: (why) => 'The session on PC BUH-PC has ended: ' + why + '. You can request a new session: the PC user will have to allow the connection.',
  },
  ru: {
    now: (why) => 'С ПК нет изображения экрана: ' + why + '. ПК продолжает попытки.',
    reported: (why) => 'с ПК не пришло изображение экрана: ' + why,
    none_reported: 'с ПК не пришло изображение экрана, и ПК не сообщил об ошибке',
    agent_too_old: 'с ПК не пришло изображение экрана; программа на ПК не умеет сообщать причину, обновите её',
    codes: {
      monitors: 'Windows не показывает нужный экран в списке',
      desktop: 'у программы на ПК нет доступа к текущему рабочему столу Windows',
      capture: 'Windows не дала программе скопировать экран',
      encode: 'не удалось сжать изображение',
      other: 'ошибка на ПК',
    },
    errno: (n) => 'ошибка Windows ' + n,
    ended: 'Сеанс завершён: ',
    linkEnded: (why) => 'Сеанс на ПК BUH-PC завершён: ' + why + '. Можно запросить новый сеанс: пользователь ПК должен будет подтвердить подключение.',
  },
}

const REPORTS = [
  { code: 'capture', step: 'bitblt', errno: 5 },
  { code: 'monitors', step: 'missing', errno: 0 },
  { code: 'desktop', step: 'open', errno: 4294967295 },
  { code: 'encode', step: 'jpeg', errno: 0 },
]

/** The text of the code, then the pair and the number; without a number only the pair. */
const why = (lang, r) => EXPECTED[lang].codes[r.code] + ' (' + r.code + '/' + r.step + (r.errno ? ', ' + EXPECTED[lang].errno(r.errno) : '') + ')'

// ---------------------------------------------------------------- harness

/** A page with its first socket open. `link`: this browser holds the secret of the link. */
function boot({ lang = 'en', link = false } = {}) {
  const dom = new JSDOM(HTML, { url: 'https://acme.test:8443/t/1001/support/view#k=TICKET1', runScripts: 'outside-only', pretendToBeVisual: true })
  doms.push(dom)
  const w = dom.window
  w.localStorage.setItem(LANG_KEY, lang)
  if (link) w.localStorage.setItem(LINK_KEY, JSON.stringify({ s: 'S1', at: Date.now() }))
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

/** An attached page of an active session that has no picture yet. */
function attached(opts = {}) {
  const env = boot(opts)
  env.ws().push({ t: 'attached', session_id: 's1', pc_name: 'BUH-PC', operator: 'John', mode: 'ask', kind: 'manual', state: 'active',
    monitors: MONITORS, resume_token: 'RT1', participant_id: 'p1', link_reuse_s: 3600 })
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

const noPictureEnd = (cause, report) => ({ reason: 'no_screen_stream', cause, ...(report ? { screen_error: report } : {}) })

// ---------------------------------------------------------------- the tables of texts

test('the texts of both languages', () => {
  for (const lang of ['en', 'ru']) {
    const T = core.TEXTS[lang]
    const E = EXPECTED[lang]
    assert.equal(T.screenErrorNow('W'), E.now('W'))
    assert.equal(T.noPicture.reported('W'), E.reported('W'))
    assert.equal(T.noPicture.none_reported, E.none_reported)
    assert.equal(T.noPicture.agent_too_old, E.agent_too_old)
    assert.deepEqual({ ...T.screenCodes }, E.codes)
    assert.equal(T.screenErrno(5), E.errno(5))
    assert.ok(T.reasons.no_screen_stream, 'the text for an older relay stays')
  }
})

// ---------------------------------------------------------------- the banner while the failure lasts

for (const lang of ['en', 'ru']) {
  tdom(`${lang}: a reported failure is shown as a warning, in the language of the page`, () => {
    for (const report of REPORTS) {
      const env = attached({ lang })
      env.ws().push({ t: 'screen_error', ...report })
      bothLanguages(env, (l) => {
        assert.equal(env.banner(), EXPECTED[l].now(why(l, report)), report.code)
        assert.equal(env.level(), 'warn')
      })
      assert.equal(env.ws().readyState, 1, 'the session goes on')
    }
  })
}

tdom('the newest report replaces the one before', () => {
  const env = attached()
  env.ws().push({ t: 'screen_error', ...REPORTS[0] })
  env.ws().push({ t: 'screen_error', ...REPORTS[1] })
  assert.equal(env.banner(), EXPECTED.en.now(why('en', REPORTS[1])))
})

tdom('a code without a text is shown with the general one', () => {
  for (const code of ['gpu', 'constructor', 'toString', 'hasOwnProperty', '__proto__', '<b>q7</b>']) {
    for (const lang of ['en', 'ru']) {
      const env = attached({ lang })
      env.ws().push({ t: 'screen_error', code, step: 'x', errno: 5 })
      const banner = env.banner()
      assert.ok(banner.includes(EXPECTED[lang].codes.other), code + ': ' + banner)
      assert.ok(!banner.includes('native code') && !banner.includes('undefined') && !banner.includes('[object'), code + ': ' + banner)
      assert.equal(env.$('banner').children.length, 0, 'text, not markup')
    }
  }
})

// ---------------------------------------------------------------- recovery

tdom('the first tile takes the banner of the failure away; a new failure shows it again', async () => {
  const env = attached()
  env.ws().push({ t: 'screen_error', ...REPORTS[0] })
  env.ws().tile(0)
  await env.w.supportViewer.settled()
  await tick()
  bothLanguages(env, (l) => {
    assert.equal(env.banner(), core.TEXTS[l].active)
    assert.equal(env.level(), 'ok')
  })
  env.ws().push({ t: 'screen_error', ...REPORTS[0] })
  assert.equal(env.banner(), EXPECTED.en.now(why('en', REPORTS[0])))
  assert.equal(env.level(), 'warn')
})

tdom('a tile of a monitor that is not shown leaves the banner', async () => {
  const env = attached()
  choose(env, 'monitor', '1')
  env.ws().push({ t: 'screen_error', ...REPORTS[0] })
  env.ws().tile(0)
  await env.w.supportViewer.settled()
  await tick()
  assert.equal(env.banner(), EXPECTED.en.now(why('en', REPORTS[0])))
  env.ws().tile(1)
  await env.w.supportViewer.settled()
  await tick()
  assert.equal(env.banner(), core.TEXTS.en.active)
})

// ---------------------------------------------------------------- the end without a picture

for (const lang of ['en', 'ru']) {
  const ENDS = [
    ...REPORTS.map((r) => [noPictureEnd('reported', r), (l) => EXPECTED[l].reported(why(l, r))]),
    [noPictureEnd('none_reported'), (l) => EXPECTED[l].none_reported],
    [noPictureEnd('agent_too_old'), (l) => EXPECTED[l].agent_too_old],
  ]

  tdom(`${lang}: the end of the session says the cause`, () => {
    for (const [end, text] of ENDS) {
      const env = attached({ lang })
      if (end.screen_error) env.ws().push({ t: 'screen_error', ...end.screen_error })
      env.ws().push({ t: 'state', state: 'ended', ...end })
      bothLanguages(env, (l) => {
        assert.equal(env.banner(), EXPECTED[l].ended + text(l), end.cause)
        assert.equal(env.level(), 'error')
      })
    }
  })

  tdom(`${lang}: a link opened after the end says the cause`, () => {
    for (const [end, text] of ENDS) {
      const env = boot({ lang, link: true })
      env.ws().push({ t: 'link_ended', pc_name: 'BUH-PC', ...end })
      bothLanguages(env, (l) => assert.equal(env.banner(), EXPECTED[l].linkEnded(text(l)), end.cause))
    }
  })
}

tdom('an older relay, or a cause without a text: the text of the end reason', () => {
  for (const cause of [undefined, '', 'of_a_newer_relay', 'constructor', 'toString', '__proto__']) {
    for (const lang of ['en', 'ru']) {
      const reason = core.TEXTS[lang].reasons.no_screen_stream
      const env = attached({ lang })
      env.ws().push({ t: 'state', state: 'ended', reason: 'no_screen_stream', ...(cause === undefined ? {} : { cause }) })
      assert.equal(env.banner(), EXPECTED[lang].ended + reason, String(cause))
      const linked = boot({ lang, link: true })
      linked.ws().push({ t: 'link_ended', pc_name: 'BUH-PC', reason: 'no_screen_stream', ...(cause === undefined ? {} : { cause }) })
      assert.equal(linked.banner(), EXPECTED[lang].linkEnded(reason), String(cause))
    }
  }
})

tdom('another end reason keeps its own text', () => {
  const env = attached()
  env.ws().push({ t: 'screen_error', ...REPORTS[0] })
  env.ws().push({ t: 'state', state: 'ended', reason: 'client_abort', cause: 'agent_too_old' })
  assert.equal(env.banner(), EXPECTED.en.ended + core.TEXTS.en.reasons.client_abort)
})
