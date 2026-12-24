// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
'use strict'
// The end reason `pc_other` (a reason of the PC that the relay does not know) and the lookup of an end reason's text.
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
const tick = (ms = 10) => new Promise((r) => setTimeout(r, ms))
const doms = []
test.after(() => doms.forEach((d) => d.window.close()))

function boot(browser) {
  const dom = new JSDOM(HTML, { url: 'https://acme.test:8443/view#k=TICKET1', runScripts: 'outside-only', pretendToBeVisual: true })
  doms.push(dom)
  const w = dom.window
  Object.defineProperty(w.navigator, 'language', { configurable: true, get: () => browser })
  Object.defineProperty(w.navigator, 'languages', { configurable: true, get: () => [browser] })
  const sockets = []
  w.WebSocket = class {
    static OPEN = 1
    constructor() {
      this.readyState = 0; this.bufferedAmount = 0
      sockets.push(this)
      setTimeout(() => { if (this.readyState !== 0) return; this.readyState = 1; this.onopen && this.onopen({}) }, 0)
    }
    send() {}
    close(code = 1000) { if (this.readyState === 3) return; this.readyState = 3; this.onclose && this.onclose({ code }) }
    push(o) { this.onmessage({ data: JSON.stringify(o) }) }
  }
  w.HTMLCanvasElement.prototype.getContext = () => ({ drawImage() {} })
  w.createImageBitmap = async () => ({ close() {} })
  w.eval(JS)
  return { banner: () => w.document.getElementById('banner').textContent, ws: () => sockets[sockets.length - 1] }
}

async function endedBanner(browser, reason) {
  const env = boot(browser)
  await tick()
  env.ws().push({ t: 'attached', session_id: 's1', pc_name: 'BUH-PC', operator: 'John', mode: 'ask', kind: 'manual', state: 'active',
    monitors: [{ i: 0, w: 1920, h: 1080, primary: true }], resume_token: 'RT1' })
  env.ws().push({ t: 'state', state: 'ended', reason })
  return env.banner()
}

test('pc_other has a text in both languages', () => {
  const en = core.TEXTS.en.reasons.pc_other
  const ru = core.TEXTS.ru.reasons.pc_other
  assert.ok(typeof en === 'string' && en.length > 0)
  assert.ok(typeof ru === 'string' && /[\u0400-\u04FF]/.test(ru), String(ru))
})

tdom('a session ended with pc_other shows the text, not the code', async () => {
  for (const [browser, lang] of [['en-US', 'en'], ['ru-RU', 'ru']]) {
    const texts = core.TEXTS[lang]
    const banner = await endedBanner(browser, 'pc_other')
    assert.ok(banner.includes(texts.ended + ': ' + texts.reasons.pc_other) && !banner.includes('pc_other'), banner)
  }
})

tdom('a reason that is no own key of the table of texts is shown as received', async () => {
  for (const reason of ['constructor', 'toString', 'hasOwnProperty', '__proto__']) {
    const banner = await endedBanner('en-US', reason)
    assert.ok(banner.includes(core.TEXTS.en.ended + ': ' + reason), reason + ': ' + banner)
  }
})
