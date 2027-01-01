// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
'use strict'
// The page after the end, of the session or of this place only (PROTOCOL.md `session_continues`): the texts in both languages,
// the button, what disappears and what stays. jsdom has no layout: where the header and the menu end up is not tested here.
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
const tick = (ms = 10) => new Promise((r) => setTimeout(r, ms))
const doms = []
test.after(() => doms.forEach((d) => d.window.close()))

// ---------------------------------------------------------------- the texts

const TAIL = { en: '. The session goes on for the other participants.', ru: '. Сеанс продолжается для других участников.' }
const HEAD = { en: 'Your connection has ended', ru: 'Ваше подключение завершено' }
const goesOn = (lang, why) => HEAD[lang] + (why ? ': ' + why : '') + TAIL[lang]
const sessionEnded = (lang, why) => (lang === 'en' ? 'Session ended' : 'Сеанс завершён') + (why ? ': ' + why : '')
const linkEnded = (lang, why) => (lang === 'en'
  ? 'The session on PC BUH-PC has ended' + (why ? ': ' + why : '') + '. You can request a new session: the PC user will have to allow the connection.'
  : 'Сеанс на ПК BUH-PC завершён' + (why ? ': ' + why : '') + '. Можно запросить новый сеанс: пользователь ПК должен будет подтвердить подключение.')
const AGAIN = { en: 'Connect again', ru: 'Подключиться снова' }
const NEW_SESSION = { en: 'Request a new session', ru: 'Запросить новый сеанс' }
const RETRY = { en: 'Request again', ru: 'Повторить запрос' }
const CLOSED_BY_OPERATOR = { en: 'the operator closed the session', ru: 'сеанс закрыт оператором' }
const WHO = { en: 'operator: John', ru: 'оператор: John' }
const TITLE = { en: 'BUH-PC — Support session', ru: 'BUH-PC — Сеанс поддержки' }

const NEW_REASONS = {
  access_revoked: { en: 'access was revoked', ru: 'доступ отозван' },
  operator_revoked: { en: "the operator's access was revoked", ru: 'доступ оператора отозван' },
  viewer_gone: { en: 'the viewer page was closed or lost its connection', ru: 'страница просмотра закрыта или потеряла связь' },
  unclaimed: { en: 'nobody used the session after it was allowed', ru: 'после разрешения сеансом никто не воспользовался' },
}
const asIs = (code) => ({ en: code, ru: code })
const REASONS = {
  ...NEW_REASONS,
  idle: { en: 'no activity for 30 minutes', ru: 'нет активности 30 минут' },
  // codes without a text, names of Object.prototype among them, are shown as received, as text
  zz_code_q7: asIs('zz_code_q7'),
  constructor: asIs('constructor'),
  ['__proto__']: asIs('__proto__'),
  toString: asIs('toString'),
  '<b>q7</b>': asIs('<b>q7</b>'),
}

// ---------------------------------------------------------------- harness

/** A page with its first socket open. `link`: this browser holds the secret of the link. */
function boot({ lang = 'en', link = false } = {}) {
  const dom = new JSDOM(HTML, { url: 'https://acme.test:8443/t/1001/support/view#k=TICKET1', runScripts: 'outside-only', pretendToBeVisual: true })
  doms.push(dom)
  const w = dom.window
  w.localStorage.setItem(LANG_KEY, lang)
  if (link) w.localStorage.setItem(LINK_KEY, JSON.stringify({ s: 'S1', at: Date.now() }))
  const env = { w, d: w.document, sockets: [], timers: [], canvas: [] }
  env.$ = (id) => env.d.getElementById(id)
  env.ws = () => env.sockets[env.sockets.length - 1]
  env.banner = () => env.$('banner').textContent
  const real = w.setTimeout.bind(w)
  // the retry timers (a second and more) are held: the test runs them itself
  w.setTimeout = (fn, ms, ...a) => (ms >= 1000 ? (env.timers.push(fn), 0) : real(fn, ms, ...a))
  w.WebSocket = class FakeWS {
    static OPEN = 1
    constructor() { this.readyState = 0; this.sent = []; this.bufferedAmount = 0; env.sockets.push(this) }
    send(d) { this.sent.push(d) }
    close() { this.readyState = 3 }
    open() { this.readyState = 1; this.onopen && this.onopen({}) }
    lose(code) { this.readyState = 3; this.onclose && this.onclose({ code }) }
    push(o) { this.onmessage({ data: JSON.stringify(o) }) }
    json() { return this.sent.filter((s) => typeof s === 'string').map((s) => JSON.parse(s)) }
  }
  const proto = w.HTMLCanvasElement.prototype
  // everything that can change the picture: a call on the context, a write of the canvas size
  proto.getContext = () => new Proxy({}, { get: (_, k) => () => { env.canvas.push(String(k)) }, set: () => true })
  for (const side of ['width', 'height']) {
    const own = Object.getOwnPropertyDescriptor(proto, side)
    Object.defineProperty(proto, side, { configurable: true, get: own.get, set(v) { env.canvas.push('set ' + side); own.set.call(this, v) } })
  }
  proto.getBoundingClientRect = () => ({ left: 0, top: 0, width: 960, height: 540 })
  w.createImageBitmap = async () => ({ close() {} })
  w.eval(JS)
  env.ws().open()
  return env
}

function switchTo(env, lang) {
  const s = env.$('lang')
  s.value = lang
  s.dispatchEvent(new env.w.Event('input', { bubbles: true }))
  s.dispatchEvent(new env.w.Event('change', { bubbles: true }))
}

/** `check(lang)` in the language of the page, then after a switch to the other one, then switched back. */
function bothLanguages(env, check) {
  const first = env.$('lang').value
  check(first)
  for (const lang of [first === 'en' ? 'ru' : 'en', first]) {
    switchTo(env, lang)
    check(lang)
  }
}

const MONITORS = [{ i: 0, x: 0, y: 0, w: 1920, h: 1080, primary: true }]
const PEOPLE = [{ pid: 'p1', name: 'John', kind: 'ai' }, { pid: 'p2', name: 'Peter', kind: 'manual' }]
const attachedMsg = (over = {}) => ({
  t: 'attached', session_id: 's1', pc_name: 'BUH-PC', operator: 'John', mode: 'ask', kind: 'manual', state: 'active', monitors: MONITORS,
  resume_token: 'RT1', participant_id: 'p1', link_reuse_s: 3600, ...over,
})
/** Everything that has to disappear at the end is there: the list, the screen badge, the AI badge. */
const FULL = { kind: 'ai', participants: PEOPLE, screen: 'desktop', login: 'ivan' }
const EXTRAS = ['participants', 'screenBadge', 'kindBadge']

const ended = (reason, goes) => ({ t: 'state', state: 'ended', reason, ...(goes ? { session_continues: true } : {}) })
const linkEndedMsg = (reason, goes) => ({ t: 'link_ended', pc_name: 'BUH-PC', reason, ...(goes ? { session_continues: true } : {}) })

const gone = (el) => el.classList.contains('hidden') || el.hidden

function assertButton(env, labels, lang) {
  const b = env.$('reopenBtn')
  assert.equal(gone(b), false, 'the button is not shown')
  assert.equal(b.textContent, labels[lang])
}

function assertCleared(env, lang) {
  for (const id of EXTRAS) assert.equal(gone(env.$(id)), true, id + ' is still shown (' + lang + '): ' + env.$(id).textContent)
  assert.equal(env.$('pcName').textContent, 'BUH-PC')
  assert.equal(env.$('who').textContent, WHO[lang])
  assert.equal(env.d.title, TITLE[lang])
}

function assertFull(env) {
  for (const id of EXTRAS) assert.equal(gone(env.$(id)), false, id + ' is not shown')
}

/** A page attached through the link with everything shown. */
function full(opts = {}) {
  const env = boot({ link: true, ...opts })
  env.ws().push(attachedMsg(FULL))
  assertFull(env)
  return env
}

/** The connection is lost and the page's own retry opens the next socket. */
function reconnect(env) {
  const n = env.sockets.length
  const planned = env.timers.length
  env.ws().lose(1006)
  assert.equal(env.timers.length, planned + 1, 'one retry is planned')
  env.timers.pop()()
  assert.equal(env.sockets.length, n + 1)
  env.ws().open()
}

// ---------------------------------------------------------------- reasons

test('access_revoked, operator_revoked, viewer_gone and unclaimed have a text in both languages', () => {
  for (const [code, texts] of Object.entries(NEW_REASONS)) {
    for (const lang of ['en', 'ru']) assert.equal(core.TEXTS[lang].reasons[code], texts[lang], lang + ' ' + code)
  }
})

// ---------------------------------------------------------------- this place left, the session goes on

for (const lang of ['en', 'ru']) {
  tdom(`${lang}: a place left by the ordinary leave or without a reason: no reason in the text`, () => {
    for (const reason of ['operator_close', '', null, undefined]) {
      const env = boot({ lang, link: true })
      env.ws().push(attachedMsg())
      env.ws().push(ended(reason, true))
      env.ws().lose(1000)
      bothLanguages(env, (l) => {
        assert.equal(env.banner(), goesOn(l, ''), JSON.stringify(reason))
        assertButton(env, AGAIN, l)
      })
      assert.equal(env.timers.length, 0, 'no reconnect after the end')
      assert.equal(env.sockets.length, 1)
    }
  })

  tdom(`${lang}: a place left for another reason: the reason is in the text`, () => {
    for (const [reason, why] of Object.entries(REASONS)) {
      const env = boot({ lang, link: true })
      env.ws().push(attachedMsg())
      env.ws().push(ended(reason, true))
      bothLanguages(env, (l) => {
        assert.equal(env.banner(), goesOn(l, why[l]), reason)
        assert.equal(env.$('banner').children.length, 0, 'the reason is text, not markup')
        assertButton(env, AGAIN, l)
      })
    }
  })

  tdom(`${lang}: without the sign the page says that the session has ended, as before`, () => {
    const cases = [['operator_close', CLOSED_BY_OPERATOR], ['', asIs('')], ...Object.entries(NEW_REASONS), ['constructor', asIs('constructor')]]
    for (const [reason, why] of cases) {
      const env = boot({ lang, link: true })
      env.ws().push(attachedMsg())
      env.ws().push(ended(reason, false))
      bothLanguages(env, (l) => {
        assert.equal(env.banner(), sessionEnded(l, why[l]), reason)
        assertButton(env, NEW_SESSION, l)
      })
    }
  })

  tdom(`${lang}: a link that cannot be reused gets no button, sign or not`, () => {
    for (const goes of [true, false]) {
      const env = boot({ lang })
      env.ws().push(attachedMsg({ link_reuse_s: undefined }))
      env.ws().push(ended('idle', goes))
      bothLanguages(env, () => assert.equal(gone(env.$('reopenBtn')), true))
    }
  })
}

// ---------------------------------------------------------------- link_ended

for (const lang of ['en', 'ru']) {
  tdom(`${lang}: link_ended with the sign on a reloaded page: the same text, the PC name in the header, "connect again"`, () => {
    const env = boot({ lang, link: true })
    env.ws().push(linkEndedMsg('', true))
    bothLanguages(env, (l) => {
      assert.equal(env.banner(), goesOn(l, ''))
      assert.equal(env.$('pcName').textContent, 'BUH-PC')
      assert.equal(env.d.title, TITLE[l])
      assertButton(env, AGAIN, l)
      for (const id of EXTRAS) assert.equal(gone(env.$(id)), true, id)
    })
  })

  tdom(`${lang}: link_ended without the sign and without a reason: the session has ended, never "left"`, () => {
    const env = boot({ lang, link: true })
    env.ws().push(linkEndedMsg('', false))
    bothLanguages(env, (l) => {
      assert.equal(env.banner(), linkEnded(l, ''))
      assert.doesNotMatch(env.banner(), /\bleft\b/)
      assertButton(env, NEW_SESSION, l)
    })
  })

  tdom(`${lang}: link_ended without the sign with the reason of an ended session`, () => {
    const cases = [['operator_close', CLOSED_BY_OPERATOR], ...Object.entries(NEW_REASONS), ['constructor', asIs('constructor')]]
    for (const [reason, why] of cases) {
      const env = boot({ lang, link: true })
      env.ws().push(linkEndedMsg(reason, false))
      bothLanguages(env, (l) => {
        assert.equal(env.banner(), linkEnded(l, why[l]), reason)
        assertButton(env, NEW_SESSION, l)
      })
    }
  })
}

// ---------------------------------------------------------------- the button does what it did

tdom('"connect again" after the place left asks for the link again and sends reopen', () => {
  const env = boot({ link: true })
  env.ws().push(attachedMsg())
  env.ws().push(ended('operator_close', true))
  env.$('reopenBtn').click()
  assert.equal(env.sockets.length, 2)
  assert.equal(gone(env.$('reopenBtn')), true)
  env.ws().open()
  assert.deepEqual(env.ws().json(), [{ t: 'attach', ticket: 'TICKET1', link_secret: 'S1' }])
  env.ws().push(linkEndedMsg('', true))
  assert.deepEqual(env.ws().json().slice(1), [{ t: 'reopen' }])
})

tdom('"connect again" on link_ended sends reopen on the same socket; a failed request shows "request again"', () => {
  for (const lang of ['en', 'ru']) {
    const env = boot({ lang, link: true })
    env.ws().push(linkEndedMsg('', true))
    env.$('reopenBtn').click()
    assert.equal(env.sockets.length, 1)
    assert.deepEqual(env.ws().json().slice(1), [{ t: 'reopen' }])
    env.ws().push({ t: 'error', reason: 'denied', ref: 'reopen' })
    bothLanguages(env, (l) => {
      assert.equal(env.banner(), core.TEXTS[l].reopenErrors.denied)
      assertButton(env, RETRY, l)
    })
    env.$('reopenBtn').click()
    assert.deepEqual(env.ws().json().slice(1), [{ t: 'reopen' }, { t: 'reopen' }])
  }
})

tdom('the label goes back to "request a new session" when the whole session ends after a reopen', () => {
  const env = boot({ link: true })
  env.ws().push(linkEndedMsg('', true))
  env.$('reopenBtn').click()
  env.ws().push({ t: 'reopening', pc_name: 'BUH-PC' })
  env.ws().push(attachedMsg({ session_id: 's2', resume_token: 'RT2' }))
  assert.equal(gone(env.$('reopenBtn')), true)
  env.ws().push(ended('client_abort', false))
  bothLanguages(env, (l) => {
    assert.equal(env.banner(), sessionEnded(l, core.TEXTS[l].reasons.client_abort))
    assertButton(env, NEW_SESSION, l)
  })
})

// ---------------------------------------------------------------- what disappears and what stays

const ENDS = {
  'the place left': (env) => env.ws().push(ended('operator_close', true)),
  'the session ended': (env) => env.ws().push(ended('max_duration', false)),
  'the relay closed with a 4xxx code': (env) => env.ws().lose(4401),
  'a reconnect by the link is refused': (env) => {
    reconnect(env)
    env.ws().push({ t: 'error', reason: 'bad_ticket' })
    env.ws().lose(4401)
  },
  'a reconnect gets link_ended with the sign': (env) => { reconnect(env); env.ws().push(linkEndedMsg('', true)) },
  'a reconnect gets link_ended without the sign': (env) => { reconnect(env); env.ws().push(linkEndedMsg('', false)) },
}
const END_TEXT = {
  'the place left': (l) => goesOn(l, ''),
  'the session ended': (l) => sessionEnded(l, core.TEXTS[l].reasons.max_duration),
  'the relay closed with a 4xxx code': (l) => sessionEnded(l, ''),
  'a reconnect by the link is refused': (l) => sessionEnded(l, ''),
  'a reconnect gets link_ended with the sign': (l) => goesOn(l, ''),
  'a reconnect gets link_ended without the sign': (l) => linkEnded(l, ''),
}

for (const [name, end] of Object.entries(ENDS)) {
  tdom(`${name}: the list and the badges disappear, also after a language switch`, () => {
    for (const lang of ['en', 'ru']) {
      const env = full({ lang })
      end(env)
      bothLanguages(env, (l) => {
        assert.equal(env.banner(), END_TEXT[name](l))
        assertCleared(env, l)
      })
    }
  })
}

tdom('a refused resume, without a link: the list and the badges disappear', () => {
  const env = full({ link: false })
  reconnect(env)
  assert.equal(env.ws().json()[0].t, 'resume')
  env.ws().push({ t: 'error', reason: 'bad_ticket' })
  env.ws().lose(4401)
  bothLanguages(env, (l) => {
    assert.equal(env.banner(), sessionEnded(l, ''))
    assertCleared(env, l)
  })
})

function tileFrame() {
  const b = Buffer.alloc(24)
  b.writeUInt8(0x01, 0); b.writeUInt8(3, 1); b.writeUInt32BE(1, 4)
  b.writeUInt16BE(64, 12); b.writeUInt16BE(64, 14); b.writeUInt16BE(1920, 16); b.writeUInt16BE(1080, 18)
  return b.buffer.slice(b.byteOffset, b.byteOffset + b.length)
}

tdom('the last frame of the screen stays after the end', async () => {
  for (const [name, end] of Object.entries(ENDS)) {
    const env = full()
    env.ws().onmessage({ data: tileFrame() })
    for (let i = 0; i < 100 && !env.canvas.includes('drawImage'); i++) await tick()
    assert.ok(env.canvas.includes('drawImage'), 'the frame was not drawn')
    const before = env.canvas.length
    end(env)
    switchTo(env, 'ru')
    await tick()
    assert.deepEqual(env.canvas.slice(before), [], name)
    const screen = env.$('screen')
    assert.deepEqual([screen.width, screen.height], [1920, 1080], name)
    for (const id of ['stage', 'screenWrap', 'screen']) assert.equal(gone(env.$(id)), false, name + ' ' + id)
  }
})

tdom('after a reopen everything shows again from the new attached, without the old AI badge on a manual place', () => {
  const env = full()
  env.ws().push(ended('idle', true))
  env.$('reopenBtn').click()
  env.ws().open()
  env.ws().push(linkEndedMsg('', true))
  env.ws().push({ t: 'reopening', pc_name: 'BUH-PC' })
  const people = [{ pid: 'p2', name: 'Peter', kind: 'manual' }, { pid: 'p3', name: 'John', kind: 'manual' }]
  env.ws().push(attachedMsg({ participant_id: 'p3', participants: people, screen: 'desktop', login: 'petr', resume_token: 'RT2' }))
  bothLanguages(env, (l) => {
    assert.equal(env.banner(), core.TEXTS[l].active)
    assert.equal(gone(env.$('participants')), false)
    assert.match(env.$('participants').textContent, /Peter/)
    assert.equal(gone(env.$('screenBadge')), false)
    assert.equal(env.$('screenBadge').textContent, core.TEXTS[l].screenDesktop('petr'))
    assert.equal(gone(env.$('kindBadge')), true, 'the AI badge of the former place')
    assert.equal(gone(env.$('reopenBtn')), true)
  })
})

tdom('after a reopen into a session alone, what the new attached does not have stays hidden', () => {
  const env = full()
  env.ws().push(ended('max_duration', false))
  env.$('reopenBtn').click()
  env.ws().open()
  env.ws().push(linkEndedMsg('max_duration', false))
  env.ws().push(attachedMsg({ session_id: 's2', participants: [PEOPLE[1]], participant_id: 'p2', resume_token: 'RT2' }))
  bothLanguages(env, () => {
    for (const id of EXTRAS) assert.equal(gone(env.$(id)), true, id)
  })
})

tdom('a reconnect that lands on a manual place drops the AI badge', () => {
  const env = full()
  reconnect(env)
  env.ws().push(attachedMsg({ participants: PEOPLE, screen: 'desktop', login: 'ivan' }))
  bothLanguages(env, () => assert.equal(gone(env.$('kindBadge')), true))
})

// ---------------------------------------------------------------- the markup

tdom('the menu holds what it held', () => {
  const env = boot()
  const menu = env.$('menu')
  assert.deepEqual([...menu.querySelectorAll('[id]')].map((e) => e.id),
    ['monitor', 'quality', 'lang', 'kbdBtn', 'sasBtn', 'clipToggle', 'uploadBtn', 'downloadToggle', 'endBtn'])
  assert.deepEqual([...menu.children].map((e) => e.tagName), ['LABEL', 'LABEL', 'LABEL', 'BUTTON', 'BUTTON', 'BUTTON', 'BUTTON', 'BUTTON', 'BUTTON'])
  assert.equal(menu.textContent.replace(/\s+/g, ' ').trim(),
    'Screen Quality Low Medium High Language English Русский Keyboard Ctrl+Alt+Del Clipboard Send file Download file End')
  for (const id of ['banner', 'reopenBtn', 'pcName']) assert.equal(menu.contains(env.$(id)), false, id)
  assert.ok(env.d.querySelector('header').contains(env.$('menuBtn')))
})

test('index.html has no inline script, style or event handler (the CSP allows none)', () => {
  const html = HTML.replace(/<!--[\s\S]*?-->/g, '')
  for (const [, attrs, body] of html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/g)) {
    assert.match(attrs, /\bsrc=/)
    assert.equal(body.trim(), '')
  }
  assert.doesNotMatch(html, /<style\b|\sstyle=|\son[a-z]+=/)
})

// ---------------------------------------------------------------- a closed link, and a link past its 24 hours

const DEAD_LINKS = [
  { name: 'a closed link', error: { reason: 'link_closed' },
    says: { en: [/link was closed/i, /ask the agent for a new/i], ru: [/ссылк/i, /закры/i, /агент/i, /нов/i] } },
  { name: 'a link past its 24 hours', error: { reason: 'link_expired', max_age_s: 86400 },
    says: { en: [/24[ -]?h/i, /ask the agent for a new/i], ru: [/24[ -]?(ч|час)/i, /агент/i, /нов/i] } },
]
/** What a fresh attach sends besides, as the relay does for an expired link. */
const onAttach = (error) => ({ t: 'error', ...error, ...(error.reason === 'link_expired' ? { window_s: 3600 } : {}) })
const onReopen = (error) => ({ t: 'error', ref: 'reopen', ...error })
/** The text of the sliding window: not what either of the two says. */
const WINDOW_TEXT = /60 min|after the last disconnect|60 мин|после последнего отключения/

const ARRIVALS = {
  'on a fresh attach': (env, error) => env.ws().push(onAttach(error)),
  'on reopen': (env, error) => {
    env.ws().push(linkEndedMsg('client_abort', false))
    env.$('reopenBtn').click()
    env.ws().push(onReopen(error))
  },
  'while the PC user is being asked': (env, error) => {
    env.ws().push(linkEndedMsg('', true))
    env.$('reopenBtn').click()
    env.ws().push({ t: 'reopening', pc_name: 'BUH-PC' })
    env.ws().push(onReopen(error))
  },
}

for (const lang of ['en', 'ru']) {
  for (const { name, error, says } of DEAD_LINKS) {
    for (const [when, arrive] of Object.entries(ARRIVALS)) {
      tdom(`${lang}: ${name}, ${when}: its own text, no button, no retry, the secret is forgotten`, () => {
        const env = boot({ lang, link: true })
        arrive(env, error)
        env.ws().lose(4401)
        bothLanguages(env, (l) => {
          for (const re of says[l]) assert.match(env.banner(), re, l)
          assert.doesNotMatch(env.banner(), WINDOW_TEXT, l)
          assert.equal(gone(env.$('reopenBtn')), true, 'a button is offered')
        })
        assert.equal(env.w.localStorage.getItem(LINK_KEY), null)
        assert.equal(env.timers.length, 0, 'no retry is planned')
        assert.equal(env.sockets.length, 1)
      })
    }
  }
}

const WINDOW_EXPIRED = {
  en: 'The time to reopen the link has run out (it works for 60 min after the last disconnect). Ask the agent for a new one.',
  ru: 'Срок повторного открытия ссылки истёк (она действует 60 мин после последнего отключения). Запросите новую у агента.',
}

for (const lang of ['en', 'ru']) {
  tdom(`${lang}: link_expired without max_age_s keeps the text of the window`, () => {
    const env = boot({ lang, link: true })
    env.ws().push({ t: 'error', reason: 'link_expired', window_s: 3600 })
    env.ws().lose(4401)
    bothLanguages(env, (l) => assert.equal(env.banner(), WINDOW_EXPIRED[l]))
    assert.equal(env.w.localStorage.getItem(LINK_KEY), null)
  })
}
