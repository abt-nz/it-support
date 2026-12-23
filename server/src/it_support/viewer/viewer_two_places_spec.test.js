// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
'use strict'
// WP-A (from the plan only): the participants list tells two places of one operator apart by kind.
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

async function boot(attached) {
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
  ws.push({ t: 'attached', session_id: 's1', pc_name: 'PC', operator: 'Иван', mode: 'ask', kind: 'manual', state: 'active', monitors: [{ i: 0, x: 0, y: 0, w: 1920, h: 1080, primary: true }], resume_token: 'R', ...attached })
  return { ws, d: w.document }
}

const MAN = { pid: 'p1', name: 'Иван', kind: 'manual' }
const AI = { pid: 'p2', name: 'Иван', kind: 'ai' }

tdom('same name twice: both entries appear and the AI one is marked as AI, the manual one is not', async () => {
  const { d } = await boot({ participant_id: 'p1', participants: [MAN, AI] })
  const list = d.getElementById('participants')
  assert.equal(list.classList.contains('hidden'), false)
  const t = list.textContent
  assert.equal((t.match(/Иван/g) || []).length, 2, t)
  assert.match(t, /ИИ/)
  assert.equal((t.match(/ИИ/g) || []).length, 1, t)
})

tdom('the participants message re-renders the same-name pair and then a single place', async () => {
  const { ws, d } = await boot({ participant_id: 'p1', participants: [MAN] })
  const list = d.getElementById('participants')
  assert.equal(list.textContent, '')
  ws.push({ t: 'participants', list: [MAN, AI] })
  assert.equal((list.textContent.match(/Иван/g) || []).length, 2, list.textContent)
  assert.match(list.textContent, /ИИ/)
  ws.push({ t: 'participants', list: [AI] })
  assert.doesNotMatch(list.textContent.replace(/ИИ/g, ''), /Иван.*Иван/)
})

tdom('the viewer marks only its own place as «вы» when the name is shared with the AI place', async () => {
  const { d } = await boot({ participant_id: 'p1', participants: [MAN, AI] })
  const t = d.getElementById('participants').textContent
  assert.equal((t.match(/вы/g) || []).length, 1, t)
})
