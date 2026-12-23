// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
'use strict'
// English and Russian texts of the viewer with a language switch (from the spec only).
// The dynamic states are checked differentially: a page switched to a language must look like a page that had that
// language from the start and went through the same events.
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const core = require('./viewer.js')
let JSDOM = null
try { JSDOM = require('jsdom').JSDOM } catch (_) {}
const tdom = JSDOM ? test : test.skip

const KEY = 'it-support-viewer-lang'
const CYR = /[\u0400-\u04FF]/
const HTML = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8')
const JS = fs.readFileSync(path.join(__dirname, 'viewer.js'), 'utf8')
const URL_BASE = 'https://acme.test:8443/t/1001/support/view'
const tick = (ms = 10) => new Promise((r) => setTimeout(r, ms))
const doms = []
test.after(() => doms.forEach((d) => d.window.close()))

// One class per page: a late reconnect of an earlier page must not show up in a later one.
function fakeSocketClass() {
  return class FakeWS {
    static OPEN = 1
    static all = []
    constructor(url) {
      this.url = url; this.readyState = 0; this.sent = []; this.bufferedAmount = 0; this.closed = 0
      FakeWS.all.push(this)
      setTimeout(() => { if (this.readyState !== 0) return; this.readyState = 1; this.onopen && this.onopen({}) }, 0)
    }
    send(d) { this.sent.push(d) }
    close(code = 1000) { this.closed++; if (this.readyState === 3) return; this.readyState = 3; this.onclose && this.onclose({ code }) }
    push(o) { this.onmessage({ data: JSON.stringify(o) }) }
    json() { return this.sent.filter((s) => typeof s === 'string').map((s) => JSON.parse(s)) }
  }
}

function boot({ browser = 'en-US', languages, stored, local = {}, hash = '#k=TICKET1', storage = 'ok' } = {}) {
  const dom = new JSDOM(HTML, { url: URL_BASE + hash, runScripts: 'outside-only', pretendToBeVisual: true })
  doms.push(dom)
  const w = dom.window
  Object.defineProperty(w.navigator, 'language', { configurable: true, get: () => browser })
  Object.defineProperty(w.navigator, 'languages', { configurable: true, get: () => languages || (browser ? [browser] : []) })
  if (stored !== undefined) w.localStorage.setItem(KEY, stored)
  Object.entries(local).forEach(([k, v]) => w.localStorage.setItem(k, v))
  const writes = []
  const setItem = w.Storage.prototype.setItem
  w.Storage.prototype.setItem = function (k, v) { writes.push([String(k), String(v)]); return setItem.call(this, k, v) }
  if (storage !== 'ok') {
    // 'property': reading window.localStorage throws; 'methods': the object is there, every access to it throws.
    const deny = () => { throw new Error('storage denied') }
    const broken = { getItem: deny, setItem: deny, removeItem: deny, key: deny, get length() { return deny() } }
    Object.defineProperty(w, 'localStorage', { configurable: true, get: storage === 'property' ? deny : () => broken })
  }
  const WS = fakeSocketClass()
  w.WebSocket = WS
  w.HTMLCanvasElement.prototype.getContext = () => ({ drawImage() {} })
  w.HTMLCanvasElement.prototype.getBoundingClientRect = () => ({ left: 0, top: 0, width: 960, height: 540 })
  w.createImageBitmap = async () => ({ close() {} })
  w.eval(JS)
  const d = w.document
  return { w, d, WS, writes, $: (id) => d.getElementById(id), ws: () => WS.all[WS.all.length - 1] }
}

function switchTo(env, lang) {
  const s = env.$('lang')
  s.value = lang
  s.dispatchEvent(new env.w.Event('input', { bubbles: true }))
  s.dispatchEvent(new env.w.Event('change', { bubbles: true }))
}

const MONITORS = [{ i: 0, x: 0, y: 0, w: 1920, h: 1080, primary: true }, { i: 1, x: 1920, y: 0, w: 1280, h: 1024, primary: false }]
const attachedMsg = (over = {}) => ({ t: 'attached', session_id: 's1', pc_name: 'BUH-PC', operator: 'John', mode: 'ask', kind: 'manual', state: 'active', monitors: MONITORS, resume_token: 'RT1', ...over })
const PEOPLE = [{ pid: 'p1', name: 'John', kind: 'manual' }, { pid: 'p2', name: 'Peter', kind: 'ai' }, { pid: 'p3', name: 'Peter', kind: 'manual' }]
const FULL = { kind: 'ai', participant_id: 'p1', participants: PEOPLE, features: ['sas'], screen: 'logon', login: null }
const LK = () => ({ 'it-support-link:TICKET1': JSON.stringify({ s: 'S1', at: Date.now() }) })

// Everything on the page that carries a text of the viewer. The switch itself (languages named in themselves), the
// transfer log (old lines may keep their language) and hidden badges are left out.
function shown(env) {
  const body = env.d.body.cloneNode(true)
  for (const el of body.querySelectorAll('#lang, #transfers, script')) el.remove()
  for (const id of ['kindBadge', 'screenBadge', 'participants', 'reopenBtn']) {
    const el = body.querySelector('#' + id)
    if (el && el.classList.contains('hidden')) el.remove()
  }
  return {
    lang: env.d.documentElement.lang,
    title: env.d.title,
    text: body.textContent.replace(/\s+/g, ' ').trim(),
    attrs: [...body.querySelectorAll('[aria-label], [placeholder], [title], [alt]')]
      .map((el) => [el.id || el.tagName, ...['aria-label', 'placeholder', 'title', 'alt'].map((a) => el.getAttribute(a))]),
  }
}
const hiddenIds = (env) => [...env.d.querySelectorAll('[id]')].filter((e) => e.classList.contains('hidden')).map((e) => e.id)
const disabledIds = (env) => [...env.d.querySelectorAll('[id]')].filter((e) => e.disabled).map((e) => e.id)

// Run `drive` on a page that starts in the other language and is then switched, and on a page that starts in `to`.
async function sameAsDirect(to, drive, opts = {}) {
  const from = to === 'ru' ? 'en' : 'ru'
  const a = boot({ ...opts, stored: from })
  await tick()
  await drive(a)
  const before = { shown: shown(a), hidden: hiddenIds(a), disabled: disabledIds(a), sockets: a.WS.all.length, sent: a.WS.all.map((s) => s.sent.length), closed: a.WS.all.map((s) => s.closed), ready: a.WS.all.map((s) => s.readyState) }
  switchTo(a, to)
  assert.equal(a.WS.all.length, before.sockets, 'the switch opened a socket')
  assert.deepEqual(a.WS.all.map((s) => s.sent.length), before.sent, 'the switch sent a frame')
  assert.deepEqual(a.WS.all.map((s) => s.closed), before.closed, 'the switch closed a socket')
  assert.deepEqual(a.WS.all.map((s) => s.readyState), before.ready)
  assert.deepEqual(hiddenIds(a), before.hidden, 'the switch changed what is visible')
  assert.deepEqual(disabledIds(a), before.disabled, 'the switch enabled or disabled a control')
  assert.equal(a.$('lang').value, to)
  assert.equal(a.$('lang').disabled, false)
  const switched = shown(a)
  const b = boot({ ...opts, stored: to })
  await tick()
  await drive(b)
  assert.deepEqual(switched, shown(b))
  assert.notDeepEqual(switched, before.shown)
  const en = to === 'en' ? switched : before.shown
  const ru = to === 'ru' ? switched : before.shown
  assert.doesNotMatch(JSON.stringify(en), CYR, 'Cyrillic in the English UI')
  assert.match(JSON.stringify(ru), CYR)
  return { a, b }
}

// ---------------------------------------------------------------- selectLang

test('LANG_KEY is the storage key of the spec', () => {
  assert.equal(core.LANG_KEY, KEY)
})

test('selectLang: the browser language decides without a stored choice', () => {
  for (const l of ['ru', 'RU', 'Ru', 'ru-RU', 'ru_RU', 'RU-ru', 'ru-BY']) assert.equal(core.selectLang(null, l), 'ru', l)
  for (const l of ['en', 'en-US', 'de', 'rum', 'rus', 'be-RU', 'uk', '', undefined, null]) assert.equal(core.selectLang(null, l), 'en', String(l))
  assert.equal(core.selectLang(undefined, undefined), 'en')
  assert.equal(core.selectLang(null, ' ru-RU '), 'ru', 'SelectLocale trims the value')
})

test('selectLang: a stored choice wins, any other stored value is ignored', () => {
  assert.equal(core.selectLang('en', 'ru-RU'), 'en')
  assert.equal(core.selectLang('ru', 'en-US'), 'ru')
  assert.equal(core.selectLang('ru', undefined), 'ru')
  for (const s of ['de', '', 'RU', 'ru-RU', 'null', undefined, null]) {
    assert.equal(core.selectLang(s, 'en-US'), 'en', String(s))
    assert.equal(core.selectLang(s, 'ru-RU'), 'ru', String(s))
  }
})

// ---------------------------------------------------------------- tables

const kindOf = (v) => (typeof v === 'string' ? 'string' : typeof v === 'function' ? 'function' : v && typeof v === 'object' ? 'object' : 'other:' + typeof v)

function parity(en, ru, at) {
  assert.deepEqual(Object.keys(en).sort(), Object.keys(ru).sort(), 'keys at ' + at)
  for (const k of Object.keys(en)) {
    const p = at + '.' + k
    assert.equal(kindOf(en[k]), kindOf(ru[k]), 'kind at ' + p)
    assert.doesNotMatch(kindOf(en[k]), /^other/, p)
    if (typeof en[k] === 'object') parity(en[k], ru[k], p)
  }
}

function leaves(t, at = '', out = []) {
  for (const [k, v] of Object.entries(t)) {
    if (v && typeof v === 'object') leaves(v, at + '.' + k, out)
    else out.push([at + '.' + k, v])
  }
  return out
}

// The signatures of the function entries are not part of the spec: try a few argument shapes, keep what returns a text.
function results(fn) {
  const out = []
  const obj = { name: 'x', pid: 'p', kind: 'ai', window_s: 3600 }
  for (const args of [[], ['x', 'y', 'z'], [3, 4, 5], [3600, 'x'], [['x', 'y'], 'z'], [obj, 'x']]) {
    try {
      const r = fn(...args)
      if (typeof r === 'string') out.push(r)
    } catch (_) {}
  }
  return out
}

test('TEXTS.en and TEXTS.ru have the same nested keys and the same kind of value at each', () => {
  assert.deepEqual(Object.keys(core.TEXTS).sort(), ['en', 'ru'])
  parity(core.TEXTS.en, core.TEXTS.ru, 'TEXTS')
})

test('no text is empty; the English table has no Cyrillic, function results included', () => {
  for (const lang of ['en', 'ru']) {
    const all = leaves(core.TEXTS[lang])
    assert.ok(all.length > 20, lang)
    for (const [p, v] of all) {
      const texts = typeof v === 'function' ? results(v) : [v]
      assert.ok(texts.length > 0, lang + p + ' returned no text')
      for (const s of texts) {
        if (typeof v === 'string') assert.notEqual(s.trim(), '', lang + p)
        if (lang === 'en') assert.doesNotMatch(s, CYR, lang + p)
      }
    }
  }
})

test('index.html: English default, no Cyrillic except the Russian option; the switch has its two options', () => {
  assert.match(HTML, /<html lang="en">/)
  const option = /<option value="ru"[^>]*>Русский<\/option>/
  assert.match(HTML, option)
  assert.doesNotMatch(HTML.replace(/<!--[\s\S]*?-->/g, '').replace(option, ''), CYR)
  const select = /<select id="lang"[^>]*>([\s\S]*?)<\/select>/.exec(HTML)
  assert.ok(select, 'no select#lang')
  assert.doesNotMatch(select[0].split('>')[0], /disabled/)
  const options = [...select[1].matchAll(/<option value="([^"]*)"[^>]*>([^<]*)<\/option>/g)].map((m) => [m[1], m[2]])
  assert.deepEqual(options, [['en', 'English'], ['ru', 'Русский']])
})

// ---------------------------------------------------------------- boot

// The other language's text(s) at the key(s) where `lang` has `text`.
function translations(lang, text) {
  const other = lang === 'en' ? 'ru' : 'en'
  const flat = new Map(leaves(core.TEXTS[other]))
  return leaves(core.TEXTS[lang]).filter(([, v]) => v === text).map(([p]) => flat.get(p))
}
const PLACEHOLDER_EN = 'Text for the PC clipboard, or text received from the PC'

tdom('boot with an en-US browser is English; nothing is written to storage', async () => {
  const env = boot()
  await tick()
  assert.equal(env.d.documentElement.lang, 'en')
  assert.equal(env.d.title, 'Support session')
  assert.equal(env.$('menuBtn').getAttribute('aria-label'), 'Menu')
  assert.equal(env.$('clipText').getAttribute('placeholder'), PLACEHOLDER_EN)
  assert.equal(env.$('banner').textContent, 'Connecting…')
  assert.match(env.$('kbdBtn').textContent, /Keyboard/)
  assert.equal(env.$('lang').value, 'en')
  assert.equal(env.$('lang').disabled, false)
  assert.ok(env.$('menu').contains(env.$('lang')))
  assert.ok(env.$('lang').closest('label'), 'the switch has no label')
  assert.doesNotMatch(JSON.stringify(shown(env)), CYR)
  env.ws().push(attachedMsg())
  assert.equal(env.w.localStorage.getItem(KEY), null)
  assert.deepEqual(env.writes.filter(([k]) => k === KEY), [])
})

tdom('boot with a ru-RU browser is Russian; nothing is written to storage', async () => {
  const env = boot({ browser: 'ru-RU' })
  await tick()
  assert.equal(env.d.documentElement.lang, 'ru')
  assert.match(env.d.title, CYR)
  assert.ok(translations('en', 'Support session').includes(env.d.title), env.d.title)
  assert.equal(env.$('menuBtn').getAttribute('aria-label'), 'Меню')
  assert.ok(translations('en', PLACEHOLDER_EN).includes(env.$('clipText').getAttribute('placeholder')))
  assert.equal(env.$('banner').textContent, 'Подключение…')
  assert.match(env.$('kbdBtn').textContent, /Клавиатура/)
  assert.equal(env.$('lang').value, 'ru')
  env.ws().push(attachedMsg())
  assert.equal(env.w.localStorage.getItem(KEY), null)
  assert.deepEqual(env.writes.filter(([k]) => k === KEY), [])
})

tdom('the static texts of index.html are the English table as the script renders it', async () => {
  const raw = new JSDOM(HTML)
  doms.push(raw)
  const env = boot()
  await tick()
  const read = (d) => [...d.querySelectorAll('[data-i18n], [data-i18n-aria-label], [data-i18n-placeholder]')]
    .map((el) => [el.hasAttribute('data-i18n') ? el.textContent : '', el.getAttribute('aria-label'), el.getAttribute('placeholder')])
  assert.deepEqual(read(env.d), read(raw.window.document))
})

tdom('navigator.languages[0] is used only when navigator.language is empty', async () => {
  for (const [browser, languages, want] of [['', ['ru-RU', 'en'], 'ru'], ['', ['de', 'ru'], 'en'], ['', [], 'en'], ['en-US', ['ru-RU'], 'en']]) {
    const env = boot({ browser, languages })
    await tick()
    assert.equal(env.d.documentElement.lang, want, JSON.stringify([browser, languages]))
  }
})

tdom('a stored choice wins over the browser; an invalid one is ignored', async () => {
  for (const [browser, stored, want] of [['ru-RU', 'en', 'en'], ['en-US', 'ru', 'ru'], ['en-US', 'de', 'en'], ['ru-RU', 'xx', 'ru']]) {
    const env = boot({ browser, stored })
    await tick()
    assert.equal(env.d.documentElement.lang, want, browser + ' ' + stored)
    assert.equal(env.$('lang').value, want)
    assert.deepEqual(env.writes.filter(([k]) => k === KEY), [])
  }
})

// ---------------------------------------------------------------- the switch

tdom('the switch stores the choice and a new boot keeps it', async () => {
  const env = boot()
  await tick()
  switchTo(env, 'ru')
  assert.equal(env.w.localStorage.getItem(KEY), 'ru')
  assert.equal(env.d.documentElement.lang, 'ru')
  const next = boot({ stored: env.w.localStorage.getItem(KEY) })
  await tick()
  assert.equal(next.d.documentElement.lang, 'ru')
  switchTo(next, 'en')
  assert.equal(next.w.localStorage.getItem(KEY), 'en')
  const last = boot({ browser: 'ru-RU', stored: next.w.localStorage.getItem(KEY) })
  await tick()
  assert.equal(last.d.documentElement.lang, 'en')
})

for (const storage of ['property', 'methods']) {
  tdom(`a localStorage that throws (${storage}): the page works and the switch still switches`, async () => {
    const env = boot({ browser: 'ru-RU', storage })
    await tick()
    assert.equal(env.d.documentElement.lang, 'ru')
    assert.equal(env.$('banner').textContent, 'Подключение…')
    switchTo(env, 'en')
    assert.equal(env.d.documentElement.lang, 'en')
    assert.equal(env.$('banner').textContent, 'Connecting…')
    env.ws().push(attachedMsg())
    assert.equal(env.$('endBtn').disabled, false)
    switchTo(env, 'ru')
    assert.equal(env.d.documentElement.lang, 'ru')
    assert.match(env.$('endBtn').textContent, /Завершить/)
  })
}

tdom('using the switch keeps the menu open, like the other selects', async () => {
  const env = boot()
  await tick()
  env.ws().push(attachedMsg())
  env.$('menuBtn').click()
  const s = env.$('lang')
  s.dispatchEvent(new env.w.MouseEvent('mousedown', { bubbles: true }))
  s.dispatchEvent(new env.w.MouseEvent('click', { bubbles: true }))
  switchTo(env, 'ru')
  s.dispatchEvent(new env.w.MouseEvent('click', { bubbles: true }))
  assert.equal(env.$('menuBtn').getAttribute('aria-expanded'), 'true')
  assert.equal(env.$('menu').classList.contains('hidden'), false)
  env.d.body.dispatchEvent(new env.w.KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true, cancelable: true }))
  assert.equal(env.$('menuBtn').getAttribute('aria-expanded'), 'false')
})

const fatal = (msg, local) => ({ local, drive: (e) => { const ws = e.ws(); ws.push({ t: 'error', ...msg }); ws.close(4401) } })
const ended = (reason) => ({ local: LK, drive: (e) => { e.ws().push(attachedMsg({ link_reuse_s: 3600 })); e.ws().push({ t: 'state', state: 'ended', reason }) } })
const linkEnded = (...then) => ({ local: LK, drive: (e) => { e.ws().push({ t: 'link_ended', pc_name: 'BUH-PC', reason: 'client_abort' }); then.forEach((f) => f(e)) } })
const click = (id) => (e) => e.$(id).click()
const frame = (msg) => (e) => e.ws().push(msg)

const STATES = {
  'connecting': { drive: () => {} },
  'no ticket in the URL': { opts: { hash: '' }, drive: () => {} },
  'waiting for consent': { drive: frame(attachedMsg({ state: 'pending_consent' })) },
  'active, AI session, several participants, logon screen': { drive: frame(attachedMsg(FULL)) },
  'screen locked': { drive: (e) => { frame(attachedMsg(FULL))(e); frame({ t: 'screen', screen: 'locked', login: 'ivan' })(e) } },
  'desktop with a login': { drive: frame(attachedMsg({ screen: 'desktop', login: 'ivan' })) },
  'reconnecting': { drive: (e) => { frame(attachedMsg())(e); e.ws().close(1006) } },
  'ended: client_abort': ended('client_abort'),
  'ended: consent_required': ended('consent_required'),
  'ended: helper_lost': ended('helper_lost'),
  'ended: user_logoff': ended('user_logoff'),
  'ended: service_stop': ended('service_stop'),
  'ended: denied': ended('denied'),
  'ended: timeout': ended('timeout'),
  'ended: idle': ended('idle'),
  'ended: max_duration': ended('max_duration'),
  'ended: operator_close': ended('operator_close'),
  'ended: closed': ended('closed'),
  'ended: relay_restart': ended('relay_restart'),
  'ended: no_screen_stream': ended('no_screen_stream'),
  'ended: nobody_logged_in': ended('nobody_logged_in'),
  'ended: screen_too_large': ended('screen_too_large'),
  'ended: relay_busy': ended('relay_busy'),
  'ended: recording_limit': ended('recording_limit'),
  'ended: recorder_failed': ended('recorder_failed'),
  'ended: a code the viewer does not know': ended('zz_code_q7'),
  'link_ended': linkEnded(),
  'reopening': linkEnded(click('reopenBtn'), frame({ t: 'reopening', pc_name: 'BUH-PC' })),
  'reopen refused (retry button)': linkEnded(frame({ t: 'error', reason: 'denied', ref: 'reopen' })),
  'reopen failed with a relay message': linkEnded(frame({ t: 'error', reason: 'zz_code_q7', message: 'Relay says Q7', ref: 'reopen' })),
  'reopen: pc_gone': linkEnded(frame({ t: 'error', reason: 'pc_gone', ref: 'reopen' })),
  'reopen: operator_revoked': linkEnded(frame({ t: 'error', reason: 'operator_revoked', ref: 'reopen' })),
  'error: link_secret_required': fatal({ reason: 'link_secret_required' }, LK),
  'error: link_ip_mismatch': fatal({ reason: 'link_ip_mismatch' }, LK),
  'error: link_expired': fatal({ reason: 'link_expired', window_s: 3600 }, LK),
  'error: bad_ticket with a sent secret': fatal({ reason: 'bad_ticket' }, LK),
  'error: bad_ticket': fatal({ reason: 'bad_ticket' }),
  'error: link_idle': fatal({ reason: 'link_idle' }),
  'error: link_check_failed': fatal({ reason: 'link_check_failed' }),
  // not fatal: the socket stays open here, since its close would replace the banner before the switch
  'error: rate_limited': { drive: frame({ t: 'error', reason: 'rate_limited' }) },
  'error: journal_failed': fatal({ reason: 'journal_failed' }),
  'error: unknown code': fatal({ reason: 'zz_code_q7' }),
}

for (const [name, s] of Object.entries(STATES)) {
  tdom(`switch re-renders: ${name}`, async () => {
    for (const to of ['ru', 'en']) await sameAsDirect(to, s.drive, { ...s.opts, local: s.local ? s.local() : {} })
  })
}

const RECORDER_TEXTS = {
  screen_too_large: ["the PC's screen is larger than the server can record", 'экран ПК больше, чем сервер может записать'],
  relay_busy: ['the server has no room to record this screen now', 'на сервере сейчас не хватает места для записи этого экрана'],
  recording_limit: ['the recording reached its size limit', 'запись сеанса достигла предельного размера'],
  recorder_failed: ['the server could not go on recording', 'сервер не смог продолжить запись'],
}

test('the recording end reasons and the refused switch have their texts in both languages', () => {
  for (const [reason, [en, ru]] of Object.entries(RECORDER_TEXTS)) {
    assert.equal(core.TEXTS.en.reasons[reason], en, reason)
    assert.equal(core.TEXTS.ru.reasons[reason], ru, reason)
  }
  assert.equal(core.TEXTS.en.monitorRefused('why'), 'The screen was not switched: why')
  assert.equal(core.TEXTS.ru.monitorRefused('why'), 'Экран не переключён: why')
})

tdom('a session ended by the recording shows the text, not the code', async () => {
  for (const [reason, [en, ru]] of Object.entries(RECORDER_TEXTS)) {
    const env = boot()
    await tick()
    env.ws().push(attachedMsg())
    env.ws().push({ t: 'state', state: 'ended', reason })
    for (const [lang, text] of [['en', en], ['ru', ru]]) {
      switchTo(env, lang)
      const banner = env.$('banner').textContent
      assert.ok(banner.includes(text) && !banner.includes(reason), reason + ' ' + lang + ': ' + banner)
    }
  }
})

tdom('codes and messages from the relay are shown as received', async () => {
  for (const [name, want] of [['error: unknown code', 'zz_code_q7'], ['reopen failed with a relay message', 'Relay says Q7']]) {
    const s = STATES[name]
    const env = boot({ local: s.local ? s.local() : {} })
    await tick()
    s.drive(env)
    for (const lang of ['ru', 'en']) {
      switchTo(env, lang)
      assert.ok(env.$('banner').textContent.includes(want), name + ' ' + lang + ': ' + env.$('banner').textContent)
    }
  }
})

tdom('an error frame after the switch is in the new language, the relay code untouched', async () => {
  const env = boot()
  await tick()
  switchTo(env, 'ru')
  env.ws().push({ t: 'error', reason: 'zz_code_q7' })
  const text = env.$('banner').textContent
  assert.match(text, CYR)
  assert.ok(text.includes('zz_code_q7'), text)
  const direct = boot({ stored: 'ru' })
  await tick()
  direct.ws().push({ t: 'error', reason: 'zz_code_q7' })
  assert.equal(text, direct.$('banner').textContent)
})

tdom('new transfer log lines use the new language', async () => {
  const last = (e) => e.$('transfers').lastElementChild.textContent
  const env = boot()
  await tick()
  env.ws().push(attachedMsg(FULL))
  switchTo(env, 'ru')
  env.ws().push({ t: 'error', reason: 'sas_failed', detail: 'boom' })
  assert.equal(last(env), 'Не удалось отправить Ctrl+Alt+Del: ошибка на ПК')
  switchTo(env, 'en')
  env.ws().push({ t: 'error', reason: 'sas_failed', detail: 'not the console session' })
  assert.doesNotMatch(last(env), CYR)
  assert.match(last(env), /Ctrl\+Alt\+Del/)
})

tdom('switch in a running session: monitor, quality, typed text and focus stay; no frame, no socket change', async () => {
  const env = boot()
  await tick()
  const ws = env.ws()
  ws.push(attachedMsg(FULL))
  for (const [id, value] of [['monitor', '1'], ['quality', '80']]) {
    env.$(id).value = value
    env.$(id).dispatchEvent(new env.w.Event('change', { bubbles: true }))
  }
  env.$('clipToggle').click()
  env.$('clipText').value = 'typed clip'
  env.$('downloadPath').value = 'C:\\x.txt'
  env.$('destDir').value = 'C:\\Temp'
  env.$('clipText').focus()
  await tick(60)
  const sent = ws.sent.length
  switchTo(env, 'ru')
  await tick(60)
  assert.equal(env.$('monitor').value, '1')
  assert.equal(env.$('monitor').options.length, 2)
  assert.equal(env.$('quality').value, '80')
  assert.equal(env.$('clipText').value, 'typed clip')
  assert.equal(env.$('downloadPath').value, 'C:\\x.txt')
  assert.equal(env.$('destDir').value, 'C:\\Temp')
  assert.equal(env.d.activeElement, env.$('clipText'))
  assert.equal(env.$('clipPanel').classList.contains('hidden'), false)
  assert.equal(ws.sent.length, sent)
  assert.equal(ws.closed, 0)
  assert.equal(env.WS.all.length, 1)
})

tdom('switch while the end button is armed: the label is translated and the button stays armed', async () => {
  for (const over of [{}, FULL]) {
    const drive = (e) => { e.ws().push(attachedMsg(over)); e.$('endBtn').click() }
    for (const to of ['ru', 'en']) {
      const { a, b } = await sameAsDirect(to, drive)
      assert.equal(a.$('endBtn').getAttribute('data-armed'), '1')
      // the second click still confirms, with the same frame as on a page that never switched
      const [na, nb] = [a.ws().sent.length, b.ws().sent.length]
      a.$('endBtn').click()
      b.$('endBtn').click()
      assert.ok(a.ws().sent.length > na, 'the confirming click sent nothing')
      assert.deepEqual(a.ws().sent.slice(na), b.ws().sent.slice(nb))
    }
  }
})

tdom('switch with a pending upload: the upload goes on', async () => {
  const env = boot()
  await tick()
  const ws = env.ws()
  ws.push(attachedMsg())
  let release
  const data = new Promise((r) => { release = r })
  const drop = new env.w.Event('drop', { bubbles: true, cancelable: true })
  drop.dataTransfer = { types: ['Files'], files: [{ name: 'a.bin', size: 3, arrayBuffer: () => data }] }
  env.$('screenWrap').dispatchEvent(drop)
  await tick()
  switchTo(env, 'ru')
  release(new ArrayBuffer(3))
  for (let i = 0; i < 50 && !ws.sent.some((s) => typeof s !== 'string'); i++) await tick()
  assert.equal(ws.json().filter((m) => m.t === 'file_put').length, 1)
  assert.equal(ws.sent.filter((s) => typeof s !== 'string').length, 1)
})

tdom('the switch works before the session is attached and after it ended', async () => {
  const env = boot({ local: LK() })
  await tick()
  assert.equal(env.$('lang').disabled, false)
  switchTo(env, 'ru')
  assert.equal(env.$('banner').textContent, 'Подключение…')
  env.ws().push(attachedMsg({ link_reuse_s: 3600 }))
  env.ws().push({ t: 'state', state: 'ended', reason: 'client_abort' })
  assert.equal(env.$('lang').disabled, false)
  assert.equal(env.$('reopenBtn').textContent, 'Запросить новый сеанс')
  switchTo(env, 'en')
  assert.doesNotMatch(env.$('banner').textContent, CYR)
  assert.doesNotMatch(env.$('reopenBtn').textContent, CYR)
  assert.equal(env.$('reopenBtn').classList.contains('hidden'), false)
})
