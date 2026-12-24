// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
'use strict'
// Reconnecting (PROTOCOL.md): the pauses grow while the connection keeps breaking, after five short attachments in a row the page stops,
// and a page that was attached and is refused says that the session has ended. The clock and the retry timers are the test's own.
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
const LINK_KEY = 'it-support-link:TICKET1'
const RESUME_KEY = 'it-support-resume:TICKET1'
const EN = core.TEXTS.en
const RU = core.TEXTS.ru
const doms = []
test.after(() => doms.forEach((d) => d.window.close()))

const ATTACHED = {
  t: 'attached', session_id: 's1', pc_name: 'PC', operator: 'John', mode: 'ask', kind: 'manual', state: 'active', resume_token: 'RT1',
  monitors: [{ i: 0, x: 0, y: 0, w: 1920, h: 1080, primary: true }],
}

/** A page with its first socket open. `link`: this browser holds the secret of the link. */
function boot({ link = false, lang = 'en' } = {}) {
  const dom = new JSDOM(HTML, { url: 'https://acme.test:8443/t/1001/support/view#k=TICKET1', runScripts: 'outside-only', pretendToBeVisual: true })
  doms.push(dom)
  const w = dom.window
  w.localStorage.setItem('it-support-viewer-lang', lang)
  if (link) w.localStorage.setItem(LINK_KEY, JSON.stringify({ s: 'S1', at: Date.now() }))
  const env = { w, d: w.document, clock: Date.now(), timers: [], sockets: [] }
  env.ws = () => env.sockets[env.sockets.length - 1]
  env.banner = () => env.d.getElementById('banner').textContent
  w.Date.now = () => env.clock
  const real = w.setTimeout.bind(w)
  // the retry timers (a second and more) are held: the test reads their pause and runs them
  w.setTimeout = (fn, ms, ...a) => (ms >= 1000 ? (env.timers.push({ fn, ms }), 0) : real(fn, ms, ...a))
  w.WebSocket = class FakeWS {
    static OPEN = 1
    constructor() { this.readyState = 0; this.sent = []; this.bufferedAmount = 0; env.sockets.push(this) }
    send(d) { this.sent.push(d) }
    close() { this.readyState = 3 }
    open() { this.readyState = 1; this.onopen && this.onopen({}) }
    lose(code) { this.readyState = 3; this.onclose && this.onclose({ code }) }
    push(o) { this.onmessage({ data: JSON.stringify(o) }) }
    first() { return JSON.parse(this.sent[0]) }
  }
  w.HTMLCanvasElement.prototype.getContext = () => ({ drawImage() {} })
  w.HTMLCanvasElement.prototype.getBoundingClientRect = () => ({ left: 0, top: 0, width: 960, height: 540 })
  w.createImageBitmap = async () => ({ close() {} })
  w.eval(JS)
  env.ws().open()
  return env
}

const attach = (env, over = {}) => env.ws().push({ ...ATTACHED, ...over })

/** Close the current socket and return the pause before the next one, or null when none is planned. */
function lose(env, code) {
  const before = env.timers.length
  env.ws().lose(code)
  const planned = env.timers.slice(before)
  assert.ok(planned.length <= 1, 'one retry timer at most')
  return planned.length ? planned[0].ms : null
}

/** Run the planned retry and open its socket. */
function retry(env) {
  const n = env.sockets.length
  env.timers.pop().fn()
  assert.equal(env.sockets.length, n + 1, 'the retry opens one socket')
  env.ws().open()
}

/** One attachment that lasts `lasted` ms and ends with `code`; the pause that follows, its retry already run. */
function attachment(env, code, lasted = 1000) {
  attach(env)
  env.clock += lasted
  const pause = lose(env, code)
  if (pause !== null) retry(env)
  return pause
}

const attachments = (env, codes) => codes.map((code) => attachment(env, code))

function assertStopped(env, text = EN.unstable) {
  assert.equal(env.banner(), text)
  assert.equal(env.timers.length, 0, 'no retry is planned')
}

test('the limits of reconnecting are part of the core', () => {
  assert.equal(core.SHORT_ATTACH_MS, 30000)
  assert.equal(core.MAX_SHORT_ATTACHES, 5)
  assert.deepEqual([1, 2, 3, 4, 5, 6, 20].map((n) => core.retryDelay(n)), [1000, 2000, 4000, 8000, 10000, 10000, 10000])
})

test('the text for a connection that keeps breaking exists in both languages', () => {
  assert.equal(EN.unstable, 'The connection keeps breaking, so this page has stopped reconnecting. Reload the page or open the link again.')
  assert.equal(RU.unstable, 'Соединение постоянно обрывается, поэтому страница больше не переподключается. Обновите страницу или откройте ссылку ещё раз.')
})

for (const link of [false, true]) {
  for (const codes of [[1011, 1011, 1011, 1011, 1011], [1013, 1013, 1013, 1013, 1013], [1011, 1013, 1011, 1013, 1011]]) {
    tdom('the tab reconnects, slows down and stops after 5 short attachments: ' + codes.join(' ') + (link ? ', by the link' : ', by the resume token'), () => {
      const env = boot({ link })
      assert.deepEqual(attachments(env, codes.slice(0, 4)), [1000, 2000, 4000, 8000])
      const again = link ? { t: 'attach', ticket: 'TICKET1', link_secret: 'S1' } : { t: 'resume', resume_token: 'RT1' }
      assert.deepEqual(env.ws().first(), { ...again, reconnect: true })
      assert.equal(attachment(env, codes[4]), null)
      assertStopped(env)
      assert.equal(env.sockets.length, 5)
      // a reload of the page works: the credentials are kept, and no new session is offered
      assert.equal(env.w.sessionStorage.getItem(RESUME_KEY), 'RT1')
      assert.equal(!!env.w.localStorage.getItem(LINK_KEY), link)
      assert.ok(env.d.getElementById('reopenBtn').classList.contains('hidden'))
    })
  }
}

tdom('the stop is said in the language of the page, also after a switch', () => {
  const env = boot({ lang: 'ru' })
  attachments(env, [1011, 1011, 1011, 1011, 1011])
  assertStopped(env, RU.unstable)
  const s = env.d.getElementById('lang')
  s.value = 'en'
  s.dispatchEvent(new env.w.Event('change', { bubbles: true }))
  assert.equal(env.banner(), EN.unstable)
})

tdom('an attachment of 30 s starts the series again, one just under it does not', () => {
  const env = boot()
  attachments(env, [1011, 1011, 1011, 1011])
  assert.equal(attachment(env, 1011, core.SHORT_ATTACH_MS), 1000)
  assert.deepEqual(attachments(env, [1011, 1011, 1011]), [1000, 2000, 4000])
  assert.equal(attachment(env, 1011, core.SHORT_ATTACH_MS - 1), 8000)
  assert.equal(attachment(env, 1011), null)
  assertStopped(env)
})

tdom('a long attachment starts the series again whatever code ends it', () => {
  const env = boot()
  attachments(env, [1011, 1011, 1011, 1011])
  assert.equal(attachment(env, 1006, core.SHORT_ATTACH_MS), 1000)
  assert.deepEqual(attachments(env, [1011, 1011]), [1000, 2000])
})

tdom('a short attachment that ends with another code is neither counted nor breaks the series', () => {
  const env = boot()
  assert.deepEqual(attachments(env, [1011, 1011]), [1000, 2000])
  assert.deepEqual(attachments(env, [1006, 1000, 1009]), [2000, 2000, 2000])
  assert.deepEqual(attachments(env, [1011, 1011]), [4000, 8000])
  assert.equal(attachment(env, 1011), null)
  assertStopped(env)
})

tdom('other codes alone never stop the page', () => {
  const env = boot()
  for (let i = 0; i < 12; i++) assert.equal(attachment(env, i % 2 ? 1006 : 1000), 1000)
})

tdom('a connection that closes before attached is not counted, its pause goes on from the level of the series', () => {
  const env = boot()
  assert.deepEqual(attachments(env, [1011, 1011]), [1000, 2000])
  attach(env)
  env.clock += 1000
  assert.equal(lose(env, 1011), 4000)
  retry(env)
  for (const code of [1006, 1013, 1011]) { // no `attached` on these sockets
    const pause = lose(env, code)
    assert.ok(pause >= 4000 && pause <= 10000, 'pause ' + pause)
    retry(env)
  }
  assert.equal(attachment(env, 1011), 8000) // the fourth of the series
  assert.equal(attachment(env, 1011), null)
  assertStopped(env)
})

tdom('a page that never attached gives up as before', () => {
  const env = boot()
  for (let i = 1; i <= 6; i++) {
    assert.equal(lose(env, 1011), core.retryDelay(i))
    retry(env)
  }
  assert.equal(lose(env, 1011), null)
  assertStopped(env, EN.noConnect)
})

tdom('a socket parked in link_ended or reopening never counts', () => {
  const env = boot({ link: true })
  attachments(env, [1011, 1011, 1011, 1011])
  env.ws().push({ t: 'link_ended', pc_name: 'PC', reason: 'left' })
  env.clock += 1000
  assert.notEqual(lose(env, 1011), null)
  retry(env)
  env.ws().push({ t: 'reopening', pc_name: 'PC' })
  env.clock += 1000
  assert.notEqual(lose(env, 1013), null)
  retry(env)
  assert.equal(attachment(env, 1011), null) // the fifth attachment of the series
  assertStopped(env)
})

tdom('a new session asked for by the person starts the series again', () => {
  const env = boot({ link: true })
  attachments(env, [1011, 1011, 1011, 1011])
  env.ws().push({ t: 'link_ended', pc_name: 'PC', reason: 'left' })
  env.d.getElementById('reopenBtn').click()
  env.ws().push({ t: 'reopening', pc_name: 'PC' })
  assert.deepEqual(attachments(env, [1011, 1011, 1011, 1011]), [1000, 2000, 4000, 8000])
})

tdom('an ended session is not reconnected', () => {
  const env = boot()
  attach(env)
  env.ws().push({ t: 'state', state: 'ended', reason: 'operator_close' })
  assert.equal(lose(env, 1011), null)
  assert.equal(env.sockets.length, 1)
})

// ---------------------------------------------------------------- refused on a reconnect

/** A page that was attached, on its next socket. */
function reconnected(opts) {
  const env = boot(opts)
  assert.equal(attachment(env, 1006), 1000)
  return env
}

for (const lang of ['en', 'ru']) {
  const T = core.TEXTS[lang]
  for (const reason of ['bad_ticket', 'bad_attach', '']) {
    tdom(`a tab that had been attached is told that the session has ended (${lang}, ${reason || 'no reason'})`, () => {
      const env = reconnected({ lang })
      env.ws().push({ t: 'error', reason })
      assert.equal(lose(env, 4401), null)
      assertStopped(env, T.ended)
    })
  }

  tdom(`the same when the link is refused (${lang}); the secret is dropped as before`, () => {
    const env = reconnected({ lang, link: true })
    env.ws().push({ t: 'error', reason: 'bad_ticket' })
    assert.equal(env.banner(), T.ended)
    assert.equal(env.w.localStorage.getItem(LINK_KEY), null)
  })

  tdom(`the same when the relay only closes with a 4xxx code (${lang})`, () => {
    const env = reconnected({ lang })
    assert.equal(lose(env, 4401), null)
    assertStopped(env, T.ended)
  })
}

tdom('the refusal is still "session ended" after several reconnects that did not attach', () => {
  const env = reconnected()
  assert.notEqual(lose(env, 1006), null)
  retry(env)
  env.ws().push({ t: 'error', reason: 'bad_ticket' })
  assert.equal(env.banner(), EN.ended)
})

tdom('a page that never attached keeps the texts for a bad link', () => {
  const env = boot()
  env.ws().push({ t: 'error', reason: 'bad_ticket' })
  assert.equal(env.banner(), EN.badTicket)
  const other = boot({ link: true })
  other.ws().push({ t: 'error', reason: 'bad_ticket' })
  assert.equal(other.banner(), EN.linkGone)
  const closed = boot()
  assert.equal(lose(closed, 4401), null)
  assert.equal(closed.banner(), EN.badTicket)
})

tdom('the other refusals keep their texts after an attachment', () => {
  const env = reconnected()
  env.ws().push({ t: 'error', reason: 'operator_revoked' })
  assert.equal(env.banner(), EN.reopenErrors.operator_revoked)
  const other = reconnected({ link: true })
  other.ws().push({ t: 'error', reason: 'link_idle' })
  assert.equal(other.banner(), EN.linkIdle)
})

tdom('after "request a new session" a refusal has its own text again', () => {
  const env = boot({ link: true })
  attach(env, { link_reuse_s: 3600 })
  env.ws().push({ t: 'state', state: 'ended', reason: 'operator_close' })
  env.d.getElementById('reopenBtn').click()
  env.ws().open()
  env.ws().push({ t: 'error', reason: 'bad_ticket' })
  assert.equal(env.banner(), EN.linkGone)
})

// ---------------------------------------------------------------- the mark of an automatic reconnect

const BY_LINK = { t: 'attach', ticket: 'TICKET1', link_secret: 'S1' }
const BY_RESUME = { t: 'resume', resume_token: 'RT1' }
const marked = (frame) => ({ ...frame, reconnect: true })

test('firstFrame adds the mark only when the page connects again by itself', () => {
  assert.deepEqual(core.firstFrame('T', 'S', 'R', true), { t: 'attach', ticket: 'T', link_secret: 'S', reconnect: true })
  assert.deepEqual(core.firstFrame('T', '', 'R', true), { t: 'resume', resume_token: 'R', reconnect: true })
  assert.deepEqual(core.firstFrame('T', '', '', true), { t: 'attach', ticket: 'T', reconnect: true })
  assert.deepEqual(core.firstFrame('T', 'S', 'R', false), { t: 'attach', ticket: 'T', link_secret: 'S' })
  assert.deepEqual(core.firstFrame('T', '', 'R', false), { t: 'resume', resume_token: 'R' })
})

for (const link of [false, true]) {
  const by = link ? 'by the link' : 'by the resume token'
  tdom('a reconnect after an attachment is marked, the first load is not, ' + by, () => {
    const env = boot({ link })
    assert.deepEqual(env.ws().first(), link ? BY_LINK : { t: 'attach', ticket: 'TICKET1' })
    attachment(env, 1006)
    assert.deepEqual(env.ws().first(), marked(link ? BY_LINK : BY_RESUME))
    // also a retry that follows one that did not attach
    lose(env, 1006)
    retry(env)
    assert.deepEqual(env.ws().first(), marked(link ? BY_LINK : BY_RESUME))
  })
}

tdom('a retry before the first attachment is not marked', () => {
  const env = boot({ link: true })
  for (const code of [1006, 1013, 1011]) {
    lose(env, code)
    retry(env)
    assert.deepEqual(env.ws().first(), BY_LINK)
  }
})

tdom('the resume after link_ip_mismatch is marked as the connection it follows', () => {
  const env = boot({ link: true })
  attachment(env, 1006)
  const n = env.sockets.length
  env.ws().push({ t: 'error', reason: 'link_ip_mismatch' })
  env.ws().lose(4401)
  assert.equal(env.sockets.length, n + 1)
  env.ws().open()
  assert.deepEqual(env.ws().first(), marked(BY_RESUME))
})

tdom('the socket of "request a new session" is not marked; a reconnect after its attachment is', () => {
  const env = boot({ link: true })
  attachment(env, 1006)
  attach(env, { link_reuse_s: 3600 })
  env.ws().push({ t: 'state', state: 'ended', reason: 'client_abort' })
  const n = env.sockets.length
  env.d.getElementById('reopenBtn').click()
  assert.equal(env.sockets.length, n + 1)
  env.ws().open()
  assert.deepEqual(env.ws().first(), BY_LINK)
  env.ws().push({ t: 'link_ended', pc_name: 'PC', reason: 'client_abort' })
  env.ws().push({ t: 'reopening', pc_name: 'PC' })
  attachment(env, 1006, core.SHORT_ATTACH_MS)
  assert.deepEqual(env.ws().first(), marked(BY_LINK))
})

for (const lang of ['en', 'ru']) {
  for (const link of [false, true]) {
    tdom(`the refusal "unstable" stops the page with its text (${lang}, ${link ? 'link' : 'resume token'})`, () => {
      const env = boot({ lang, link })
      attachment(env, 1006)
      env.ws().push({ t: 'error', reason: 'unstable' })
      assert.equal(env.banner(), core.TEXTS[lang].unstable)
      const n = env.sockets.length
      assert.equal(lose(env, 1013), null)
      assertStopped(env, core.TEXTS[lang].unstable)
      assert.equal(env.sockets.length, n, 'no further socket')
      assert.equal(!!env.w.localStorage.getItem(LINK_KEY), link)
    })
  }
}

tdom('the refusal "rate_limited" with 1013 is still retried', () => {
  const env = boot()
  attachment(env, 1006)
  env.ws().push({ t: 'error', reason: 'rate_limited' })
  assert.notEqual(lose(env, 1013), null)
  retry(env)
  assert.deepEqual(env.ws().first(), marked(BY_RESUME))
})
