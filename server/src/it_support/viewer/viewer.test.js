// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
'use strict'
// node --test server/src/it_support/viewer/
// The DOM part runs in jsdom (`npm ci` at the repository root, resolvable from this directory); skipped when it is absent.
// tools/ci/viewer-tests.sh runs this file and fails on any skipped test.
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const nodeCrypto = require('node:crypto')
const core = require('./viewer.js')

let JSDOM = null
try {
  JSDOM = require('jsdom').JSDOM
} catch (_) {}

// ---------------------------------------------------------------- pure helpers

function tileFrame({ flags = 1, monitor = 0, seq = 7, x = 64, y = 128, w = 64, h = 64, sw = 1920, sh = 1080, body = [0xff, 0xd8, 0xff, 0xd9] } = {}) {
  const b = Buffer.alloc(20 + body.length)
  b.writeUInt8(0x01, 0); b.writeUInt8(flags, 1); b.writeUInt8(monitor, 2); b.writeUInt8(0, 3)
  b.writeUInt32BE(seq, 4); b.writeUInt16BE(x, 8); b.writeUInt16BE(y, 10); b.writeUInt16BE(w, 12); b.writeUInt16BE(h, 14)
  b.writeUInt16BE(sw, 16); b.writeUInt16BE(sh, 18)
  Buffer.from(body).copy(b, 20)
  return b.buffer.slice(b.byteOffset, b.byteOffset + b.length)
}

test('parseTile reads the 20-byte big-endian header and the JPEG body', () => {
  const t = core.parseTile(tileFrame({ flags: 3, monitor: 2, seq: 0x01020304, x: 300, y: 400, w: 64, h: 32, sw: 2560, sh: 1440 }))
  assert.deepEqual({ ...t, jpeg: Array.from(t.jpeg) }, {
    keyframe: true, eof: true, monitor: 2, seq: 0x01020304, x: 300, y: 400, w: 64, h: 32, screenW: 2560, screenH: 1440,
    jpeg: [0xff, 0xd8, 0xff, 0xd9],
  })
  assert.equal(core.parseTile(tileFrame({ flags: 0 })).keyframe, false)
})

test('parseTile rejects short frames and other frame types', () => {
  assert.equal(core.parseTile(new ArrayBuffer(19)), null)
  const chunk = new Uint8Array(40); chunk[0] = 2
  assert.equal(core.parseTile(chunk.buffer), null)
})

test('buildChunk writes the 28-byte header and parseChunkHeader reads it back', () => {
  const id = '123e4567-e89b-42d3-a456-426614174000'
  const data = Uint8Array.from([1, 2, 3])
  const c = core.buildChunk(id, 5 * 4294967296 + 9, true, data)
  assert.equal(c.length, 28 + 3)
  assert.equal(c[0], 2)
  assert.equal(c[1], 1)
  assert.deepEqual(Array.from(c.subarray(2, 4)), [0, 0])
  assert.equal(Buffer.from(c.subarray(4, 20)).toString('hex'), id.replace(/-/g, ''))
  assert.equal(Buffer.from(c).readBigUInt64BE(20), BigInt(5 * 4294967296 + 9))
  const h = core.parseChunkHeader(c.buffer.slice(c.byteOffset, c.byteOffset + c.length))
  assert.deepEqual(h, { last: true, transferId: id, offset: 5 * 4294967296 + 9, size: 3 })
  assert.equal(core.buildChunk(id, 0, false, data)[1], 0)
})

test('buildChunk refuses more than 262144 bytes', () => {
  assert.throws(() => core.buildChunk('123e4567-e89b-42d3-a456-426614174000', 0, false, new Uint8Array(262145)))
  assert.doesNotThrow(() => core.buildChunk('123e4567-e89b-42d3-a456-426614174000', 0, false, new Uint8Array(262144)))
})

test('newTransferId is a uuid4 with and without crypto.randomUUID', () => {
  const re = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/
  assert.match(core.newTransferId({ randomUUID: () => '123e4567-e89b-42d3-a456-426614174000' }), re)
  assert.match(core.newTransferId({ getRandomValues: (b) => nodeCrypto.randomFillSync(b) }), re)
  assert.match(core.newTransferId({}), re)
})

test('mapPoint scales to physical pixels and clamps', () => {
  const rect = { left: 10, top: 20, width: 960, height: 540 }
  assert.deepEqual(core.mapPoint(10, 20, rect, 1920, 1080), { x: 0, y: 0 })
  assert.deepEqual(core.mapPoint(490, 290, rect, 1920, 1080), { x: 960, y: 540 })
  assert.deepEqual(core.mapPoint(-50, 9999, rect, 1920, 1080), { x: 0, y: 1079 })
  assert.deepEqual(core.mapPoint(5000, 5000, rect, 1920, 1080), { x: 1919, y: 1079 })
  assert.deepEqual(core.mapPoint(1, 1, { left: 0, top: 0, width: 0, height: 0 }, 1920, 1080), { x: 0, y: 0 })
})

test('fitSize fits by width and by height keeping the aspect', () => {
  // wide screen in a tall box: width is the limit
  assert.deepEqual(core.fitSize(800, 1000, 1920, 1080), { w: 800, h: 450 })
  // tall screen in a wide box: height is the limit
  assert.deepEqual(core.fitSize(1000, 500, 1080, 1920), { w: 281, h: 500 })
  // wide screen in a wide, short box: height is the limit
  assert.deepEqual(core.fitSize(2000, 540, 1920, 1080), { w: 960, h: 540 })
})

test('fitSize: exact fit, upscale of a small screen, floor to whole pixels', () => {
  assert.deepEqual(core.fitSize(1920, 1080, 1920, 1080), { w: 1920, h: 1080 })
  assert.deepEqual(core.fitSize(1280, 720, 640, 360), { w: 1280, h: 720 }) // small screen is upscaled, no cap
  assert.deepEqual(core.fitSize(1000, 1000, 640, 480), { w: 1000, h: 750 })
  const f = core.fitSize(1000, 333, 1920, 1080)
  assert.ok(Number.isInteger(f.w) && Number.isInteger(f.h) && f.h <= 333 && f.w <= 1000)
})

test('fitSize: any zero, negative or non-finite input gives 0x0', () => {
  const zero = { w: 0, h: 0 }
  assert.deepEqual(core.fitSize(0, 500, 1920, 1080), zero)
  assert.deepEqual(core.fitSize(500, 0, 1920, 1080), zero)
  assert.deepEqual(core.fitSize(500, 500, 0, 1080), zero)
  assert.deepEqual(core.fitSize(500, 500, 1920, 0), zero)
  assert.deepEqual(core.fitSize(0, 0, 0, 0), zero)
  assert.deepEqual(core.fitSize(-5, 500, 1920, 1080), zero)
  assert.deepEqual(core.fitSize(NaN, 500, 1920, 1080), zero)
  assert.deepEqual(core.fitSize(Infinity, 500, 1920, 1080), zero)
})

test('keyToEvents: code for ordinary keys, text for non-ASCII printables, nothing for IME and codeless', () => {
  assert.deepEqual(core.keyToEvents({ key: 'a', code: 'KeyA' }, true), [{ k: 'key', code: 'KeyA', down: true }])
  assert.deepEqual(core.keyToEvents({ key: 'a', code: 'KeyA' }, false), [{ k: 'key', code: 'KeyA', down: false }])
  assert.deepEqual(core.keyToEvents({ key: 'ы', code: 'KeyS' }, true), [{ k: 'text', s: 'ы' }])
  assert.deepEqual(core.keyToEvents({ key: 'ы', code: 'KeyS' }, false), [])
  assert.deepEqual(core.keyToEvents({ key: 'ы', code: 'KeyS', ctrlKey: true }, true), [{ k: 'key', code: 'KeyS', down: true }])
  assert.deepEqual(core.keyToEvents({ key: 'Enter', code: 'Enter' }, true), [{ k: 'key', code: 'Enter', down: true }])
  assert.deepEqual(core.keyToEvents({ key: 'a', code: 'KeyA', isComposing: true }, true), [])
  assert.deepEqual(core.keyToEvents({ key: 'Unidentified', code: '', keyCode: 229 }, true), [])
  assert.deepEqual(core.keyToEvents({ key: 'Unidentified', code: '' }, true), [])
})

test('wheelDy normalises line and page modes', () => {
  assert.equal(core.wheelDy({ deltaY: 100, deltaMode: 0 }), 100)
  assert.equal(core.wheelDy({ deltaY: 3, deltaMode: 1 }), 120)
  assert.equal(core.wheelDy({ deltaY: -1, deltaMode: 2 }), -400)
})

test('InputBatcher collapses moves, sums wheels, keeps order, flushes on size', () => {
  const sent = []
  let fn = null
  const b = core.InputBatcher((ev) => sent.push(ev), (f) => ((fn = f), 1), () => {})
  b.push({ k: 'move', x: 1, y: 1 })
  b.push({ k: 'move', x: 2, y: 2 })
  b.push({ k: 'down', b: 'left' })
  b.push({ k: 'move', x: 3, y: 3 })
  b.push({ k: 'wheel', dy: 10 })
  b.push({ k: 'wheel', dy: 5 })
  assert.equal(sent.length, 0)
  fn()
  assert.deepEqual(sent, [[{ k: 'move', x: 2, y: 2 }, { k: 'down', b: 'left' }, { k: 'move', x: 3, y: 3 }, { k: 'wheel', dy: 15 }]])
  const big = []
  const b2 = core.InputBatcher((ev) => big.push(ev), () => 1, () => {})
  for (let i = 0; i < 64; i++) b2.push({ k: 'key', code: 'KeyA', down: i % 2 === 0 })
  assert.equal(big.length, 1)
  assert.equal(big[0].length, 64)
})

function gestureRig() {
  const out = []
  const timers = []
  const g = core.TouchGestures({
    map: (x, y) => ({ x: x * 2, y: y * 2 }),
    scaleY: () => 2,
    emit: (e) => out.push(e),
    setTimer: (fn) => timers.push(fn) && timers.length,
    clearTimer: (id) => { timers[id - 1] = null },
  })
  return { g, out, fire: () => timers.forEach((f) => f && f()) }
}

test('touch: tap is a left click', () => {
  const { g, out } = gestureRig()
  g.down(1, 10, 20); g.up(1)
  assert.deepEqual(out, [{ k: 'move', x: 20, y: 40 }, { k: 'down', b: 'left' }, { k: 'up', b: 'left' }])
  assert.equal(g.mode, 'idle')
})

test('touch: long press is a right click and the lift adds nothing', () => {
  const { g, out, fire } = gestureRig()
  g.down(1, 10, 20); fire(); g.up(1)
  assert.deepEqual(out, [{ k: 'move', x: 20, y: 40 }, { k: 'down', b: 'right' }, { k: 'up', b: 'right' }])
})

test('touch: one-finger drag presses at the start point and releases on lift; small jitter stays a tap', () => {
  const { g, out } = gestureRig()
  g.down(1, 10, 10); g.move(1, 12, 11); g.move(1, 40, 10); g.move(1, 50, 10); g.up(1)
  assert.deepEqual(out, [
    { k: 'move', x: 20, y: 20 }, { k: 'down', b: 'left' }, { k: 'move', x: 80, y: 20 }, { k: 'move', x: 100, y: 20 }, { k: 'up', b: 'left' },
  ])
  const t = gestureRig()
  t.g.down(1, 10, 10); t.g.move(1, 13, 12); t.g.up(1)
  assert.deepEqual(t.out.map((e) => e.k), ['move', 'down', 'up'])
})

test('touch: two-finger drag is a wheel (finger up = scroll down), scaled to screen pixels', () => {
  const { g, out, fire } = gestureRig()
  g.down(1, 10, 100); g.down(2, 30, 100)
  g.move(1, 10, 90); g.move(2, 30, 90)
  assert.deepEqual(out.filter((e) => e.k === 'wheel').reduce((s, e) => s + e.dy, 0), 20)
  fire(); g.up(2); g.up(1)
  assert.equal(out.some((e) => e.k === 'down'), false)
})

test('touch: a second finger cancels a drag in flight', () => {
  const { g, out } = gestureRig()
  g.down(1, 10, 10); g.move(1, 50, 10); g.down(2, 60, 60)
  assert.deepEqual(out[out.length - 1], { k: 'up', b: 'left' })
  assert.equal(g.mode, 'scroll')
})

test('sha256: fallback matches node for empty, short and block-boundary inputs; subtle path agrees', async () => {
  for (const n of [0, 1, 3, 55, 56, 63, 64, 65, 119, 1000]) {
    const d = nodeCrypto.randomBytes(n)
    const want = nodeCrypto.createHash('sha256').update(d).digest('hex')
    assert.equal(core.sha256Js(new Uint8Array(d)), want, 'len ' + n)
  }
  const d = new Uint8Array([1, 2, 3])
  assert.equal(await core.sha256Hex(d, nodeCrypto.webcrypto.subtle), core.sha256Js(d))
  assert.equal(await core.sha256Hex(d, null), core.sha256Js(d))
})

test('basePrefix / wsUrl / ticketFromHash / safeName', () => {
  assert.equal(core.basePrefix('/t/1001/support/view'), '/t/1001/support')
  assert.equal(core.basePrefix('/t/1001/support/view/'), '/t/1001/support')
  assert.equal(core.basePrefix('/support/view/index.html'), '/support')
  assert.equal(core.basePrefix('/view'), '')
  assert.equal(core.wsUrl({ protocol: 'https:', host: 'a.b:8443', pathname: '/support/view' }), 'wss://a.b:8443/support/viewer/ws')
  assert.equal(core.wsUrl({ protocol: 'http:', host: 'h:8130', pathname: '/view' }), 'ws://h:8130/viewer/ws')
  assert.equal(core.ticketFromHash('#k=abc_-9'), 'abc_-9')
  assert.equal(core.ticketFromHash(''), '')
  assert.equal(core.ticketFromHash('#x=1'), '')
  assert.equal(core.safeName('C:\\a\\b\\c.txt'), 'c.txt')
  assert.equal(core.safeName('../../etc/passwd'), 'passwd')
  assert.equal(core.safeName(''), 'file')
})

test('the page has no inline script or style (site CSP is script-src self, style-src self)', () => {
  const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8')
  assert.equal(/<script(?![^>]*\bsrc=)/i.test(html), false)
  assert.equal(/<style/i.test(html), false)
  assert.equal(/\sstyle=/i.test(html), false)
  assert.equal(/\son[a-z]+=/i.test(html), false)
})

// ---------------------------------------------------------------- app in jsdom

const tdom = JSDOM ? test : test.skip

class FakeWS {
  static all = []
  constructor(url) {
    this.url = url; this.readyState = 0; this.sent = []; this.bufferedAmount = 0
    FakeWS.all.push(this)
    // A 0 ms timer, not setImmediate: it fires before the tests' own `await tick()` (a later 0 ms timer, FIFO), whereas
    // setImmediate races setTimeout(0) and lost on a loaded host (the DOM tests were flaky once they actually ran).
    setTimeout(() => { this.readyState = 1; this.onopen && this.onopen() }, 0)
  }
  send(d) { this.sent.push(d) }
  close(code = 1000) { if (this.readyState === 3) return; this.readyState = 3; this.onclose && this.onclose({ code }) }
  push(obj) { this.onmessage({ data: typeof obj === 'string' || obj instanceof ArrayBuffer ? obj : JSON.stringify(obj) }) }
  json() { return this.sent.filter((s) => typeof s === 'string').map((s) => JSON.parse(s)) }
}

const tick = (ms = 0) => new Promise((r) => setTimeout(r, ms))

const doms = []
test.after(() => doms.forEach((d) => d.window.close()))

function boot({ hash = '#k=TICKET1', storage = {}, local = {} } = {}) {
  FakeWS.all = []
  const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8')
  const dom = new JSDOM(html, { url: 'https://acme.test:8443/t/1001/support/view' + hash, runScripts: 'outside-only', pretendToBeVisual: true })
  doms.push(dom)
  const w = dom.window
  w.localStorage.setItem('it-support-viewer-lang', 'ru') // the assertions below are on the Russian texts
  Object.entries(storage).forEach(([k, v]) => w.sessionStorage.setItem(k, v))
  Object.entries(local).forEach(([k, v]) => w.localStorage.setItem(k, v))
  const draws = []
  w.HTMLCanvasElement.prototype.getContext = () => ({ drawImage: (...a) => draws.push(a) })
  w.WebSocket = FakeWS
  w.createImageBitmap = async () => ({ close() {} })
  w.HTMLCanvasElement.prototype.getBoundingClientRect = () => ({ left: 0, top: 0, width: 960, height: 540 })
  w.eval(fs.readFileSync(path.join(__dirname, 'viewer.js'), 'utf8'))
  return { dom, w, draws, d: w.document }
}

async function attach(env, over = {}) {
  await tick()
  const ws = FakeWS.all[FakeWS.all.length - 1]
  ws.push({ t: 'attached', session_id: 's1', pc_name: 'BUH-PC', operator: 'Иван', mode: 'ask', kind: 'manual', state: 'pending_consent', monitors: [{ i: 0, x: 0, y: 0, w: 1920, h: 1080, primary: true }, { i: 1, x: 1920, y: 0, w: 1280, h: 1024, primary: false }], resume_token: 'RT1', ...over })
  return ws
}

function ptr(w, el, type, props) {
  const e = new w.Event(type, { bubbles: true, cancelable: true })
  Object.assign(e, { pointerId: 1, pointerType: 'mouse', button: 0, clientX: 0, clientY: 0 }, props)
  el.dispatchEvent(e)
}

function inputs(ws) {
  return ws.json().filter((m) => m.t === 'input').flatMap((m) => m.ev)
}

tdom('attach with the ticket from the URL fragment; relay prefix is kept in the ws URL', async () => {
  const env = boot()
  await tick()
  const ws = FakeWS.all[0]
  assert.equal(ws.url, 'wss://acme.test:8443/t/1001/support/viewer/ws')
  assert.deepEqual(ws.json(), [{ t: 'attach', ticket: 'TICKET1' }])
  assert.equal(env.d.getElementById('banner').textContent, 'Подключение…')
})

tdom('attached: header, monitors, resume token stored, pending_consent keeps controls and input off', async () => {
  const env = boot()
  const ws = await attach(env)
  assert.equal(env.d.getElementById('pcName').textContent, 'BUH-PC')
  assert.match(env.d.getElementById('who').textContent, /Иван/)
  assert.equal(env.d.getElementById('monitor').options.length, 2)
  assert.equal(env.w.sessionStorage.getItem('it-support-resume:TICKET1'), 'RT1')
  assert.match(env.d.getElementById('banner').textContent, /Ожидание разрешения/)
  assert.equal(env.d.getElementById('endBtn').disabled, true)
  ptr(env.w, env.d.getElementById('screen'), 'pointerdown', { clientX: 5, clientY: 5 })
  await tick(30)
  assert.equal(inputs(ws).length, 0)
})

tdom('active: controls on; mouse becomes move/down/up in screen pixels; wheel and keys are sent', async () => {
  const env = boot()
  const ws = await attach(env)
  ws.push({ t: 'state', state: 'active' })
  assert.equal(env.d.getElementById('endBtn').disabled, false)
  // tile defines the screen size
  ws.push(tileFrame({ sw: 1920, sh: 1080 }))
  await env.w.supportViewer.settled()
  const c = env.d.getElementById('screen')
  assert.equal(c.width, 1920)
  c.focus()
  ptr(env.w, c, 'pointerdown', { clientX: 480, clientY: 270, button: 0 })
  ptr(env.w, c, 'pointerup', { clientX: 480, clientY: 270, button: 0 })
  const wheel = new env.w.Event('wheel', { bubbles: true, cancelable: true }); Object.assign(wheel, { clientX: 480, clientY: 270, deltaY: 120, deltaMode: 0 })
  c.dispatchEvent(wheel)
  assert.equal(wheel.defaultPrevented, true)
  const kd = new env.w.KeyboardEvent('keydown', { code: 'KeyA', key: 'a', bubbles: true, cancelable: true })
  c.dispatchEvent(kd)
  c.dispatchEvent(new env.w.KeyboardEvent('keyup', { code: 'KeyA', key: 'a', bubbles: true }))
  c.dispatchEvent(new env.w.KeyboardEvent('keydown', { code: 'KeyS', key: 'ы', bubbles: true }))
  await tick(40)
  assert.deepEqual(inputs(ws), [
    { k: 'move', x: 960, y: 540 }, { k: 'down', b: 'left' }, { k: 'move', x: 960, y: 540 }, { k: 'up', b: 'left' },
    { k: 'move', x: 960, y: 540 }, { k: 'wheel', dy: 120 },
    { k: 'key', code: 'KeyA', down: true }, { k: 'key', code: 'KeyA', down: false }, { k: 'text', s: 'ы' },
  ])
  assert.equal(kd.defaultPrevented, true)
})

tdom('tiles are drawn in order at their position; tiles of another monitor are ignored until selected', async () => {
  const env = boot()
  const ws = await attach(env)
  ws.push({ t: 'state', state: 'active' })
  ws.push(tileFrame({ monitor: 0, x: 0, y: 0 }))
  ws.push(tileFrame({ monitor: 0, x: 64, y: 128 }))
  ws.push(tileFrame({ monitor: 1, x: 5, y: 5, sw: 1280, sh: 1024 }))
  await env.w.supportViewer.settled()
  assert.deepEqual(env.draws.map((a) => [a[1], a[2]]), [[0, 0], [64, 128]])
  const sel = env.d.getElementById('monitor')
  sel.value = '1'
  sel.dispatchEvent(new env.w.Event('change'))
  assert.deepEqual(ws.json().pop(), { t: 'screen_config', monitor: 1, quality: 60 })
  ws.push(tileFrame({ monitor: 0, x: 9, y: 9 }))
  ws.push(tileFrame({ monitor: 1, x: 7, y: 7, sw: 1280, sh: 1024 }))
  await env.w.supportViewer.settled()
  assert.deepEqual(env.draws.map((a) => [a[1], a[2]]).slice(2), [[7, 7]])
  assert.equal(env.d.getElementById('screen').width, 1280)
})

tdom('tiles are drawn in arrival order even when a later tile decodes faster', async () => {
  const env = boot()
  const ws = await attach(env)
  ws.push({ t: 'state', state: 'active' })
  // decode delay depends on the call order: the first tile is the slowest to decode, the last the fastest
  const delays = [60, 30, 0]
  let n = 0
  env.w.createImageBitmap = () => new Promise((res) => setTimeout(() => res({ close() {} }), delays[n++]))
  ws.push(tileFrame({ x: 1, y: 1, body: [0xff, 1, 0xff, 0xd9] }))
  ws.push(tileFrame({ x: 2, y: 2, body: [0xff, 2, 0xff, 0xd9] }))
  ws.push(tileFrame({ x: 3, y: 3, body: [0xff, 3, 0xff, 0xd9] }))
  await env.w.supportViewer.settled()
  assert.deepEqual(env.draws.map((a) => [a[1], a[2]]), [[1, 1], [2, 2], [3, 3]])
})

tdom('at most 8 tiles are decoded (and held undrawn) at once; all are still drawn in order', async () => {
  const env = boot()
  const ws = await attach(env)
  ws.push({ t: 'state', state: 'active' })
  let live = 0
  let peak = 0
  env.w.createImageBitmap = () => {
    live += 1
    peak = Math.max(peak, live)
    return new Promise((res) => setTimeout(() => res({ close() { live -= 1 } }), 5))
  }
  for (let i = 1; i <= 30; i++) ws.push(tileFrame({ x: i, y: i, body: [0xff, i, 0xff, 0xd9] }))
  await env.w.supportViewer.settled()
  assert.ok(peak <= 8, 'peak decodes in flight: ' + peak)
  assert.ok(peak > 1, 'decodes still run in parallel')
  assert.deepEqual(env.draws.map((a) => a[1]), Array.from({ length: 30 }, (_, i) => i + 1))
})

tdom('quality change sends screen_config', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  const q = env.d.getElementById('quality')
  q.value = '80'
  q.dispatchEvent(new env.w.Event('change'))
  assert.deepEqual(ws.json().pop(), { t: 'screen_config', monitor: 0, quality: 80 })
})

tdom('state ended: banner with reason, controls off, token dropped, socket closed, no reconnect', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  ws.push({ t: 'state', state: 'ended', reason: 'client_abort' })
  assert.match(env.d.getElementById('banner').textContent, /Сеанс завершён: пользователь прервал/)
  assert.equal(env.d.getElementById('endBtn').disabled, true)
  assert.equal(env.w.sessionStorage.getItem('it-support-resume:TICKET1'), null)
  assert.equal(ws.readyState, 3)
  await tick(1200)
  assert.equal(FakeWS.all.length, 1)
})

tdom('reload: a stored resume token is used instead of the spent ticket', async () => {
  boot({ storage: { 'it-support-resume:TICKET1': 'RT9' } })
  await tick()
  assert.deepEqual(FakeWS.all[0].json(), [{ t: 'resume', resume_token: 'RT9' }])
})

tdom('expired ticket: close 4401 before attach shows a clear message and does not retry', async () => {
  const env = boot()
  await tick()
  FakeWS.all[0].close(4401)
  assert.match(env.d.getElementById('banner').textContent, /недействительна или устарела/)
  await tick(1200)
  assert.equal(FakeWS.all.length, 1)
})

tdom('error frame before attach is the same clear message', async () => {
  const env = boot()
  await tick()
  FakeWS.all[0].push({ t: 'error', reason: 'bad_ticket' })
  assert.match(env.d.getElementById('banner').textContent, /недействительна или устарела/)
})

tdom('rate_limited before attach is not reported as an invalid link and retries', async () => {
  const env = boot()
  await tick()
  FakeWS.all[0].push({ t: 'error', reason: 'rate_limited' })
  assert.match(env.d.getElementById('banner').textContent, /Слишком много попыток/)
  FakeWS.all[0].close(1013)
  await tick(1200)
  assert.equal(FakeWS.all.length, 2)
})

tdom('journal_failed before attach is fatal with its own message', async () => {
  const env = boot()
  await tick()
  FakeWS.all[0].push({ t: 'error', reason: 'journal_failed' })
  assert.match(env.d.getElementById('banner').textContent, /журнал/)
  FakeWS.all[0].close(1011)
  await tick(1200)
  assert.equal(FakeWS.all.length, 1)
})

tdom('a repeated relay error after attach is listed once', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  for (let i = 0; i < 5; i++) ws.push({ t: 'error', reason: 'unknown monitor', ref: 'input' })
  assert.equal(env.d.getElementById('transfers').children.length, 1)
})

tdom('no ticket and no stored token: message, no socket', () => {
  const env = boot({ hash: '' })
  assert.equal(FakeWS.all.length, 0)
  assert.match(env.d.getElementById('banner').textContent, /нет ключа доступа/)
})

tdom('a dropped connection reconnects with resume and keeps the screen', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  ws.close(1006)
  assert.match(env.d.getElementById('banner').textContent, /Связь потеряна/)
  assert.equal(env.d.getElementById('endBtn').disabled, true)
  await tick(1100)
  assert.equal(FakeWS.all.length, 2)
  await tick()
  assert.deepEqual(FakeWS.all[1].json(), [{ t: 'resume', resume_token: 'RT1', reconnect: true }])
  FakeWS.all[1].push({ t: 'attached', session_id: 's1', pc_name: 'BUH-PC', operator: 'Иван', state: 'active', monitors: [{ i: 0, primary: true }], resume_token: 'RT2' })
  assert.equal(env.w.sessionStorage.getItem('it-support-resume:TICKET1'), 'RT2')
  assert.equal(env.d.getElementById('endBtn').disabled, false)
})

tdom('End needs a second click; the first only arms', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  const b = env.d.getElementById('endBtn')
  b.click()
  assert.equal(ws.json().some((m) => m.t === 'end'), false)
  assert.equal(b.getAttribute('data-armed'), '1')
  b.click()
  assert.deepEqual(ws.json().pop(), { t: 'end' })
})

tdom('clipboard: send uses the field; fetch fills it from clip{text}', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  env.d.getElementById('clipText').value = 'привет'
  env.d.getElementById('clipSend').click()
  await tick()
  assert.deepEqual(ws.json().pop(), { t: 'clip_send', text: 'привет' })
  env.d.getElementById('clipFetch').click()
  assert.deepEqual(ws.json().pop(), { t: 'clip_fetch' })
  ws.push({ t: 'clip', text: 'с пк' })
  await tick()
  assert.equal(env.d.getElementById('clipText').value, 'с пк')
})

tdom('clipboard: a refusal of sending is listed each time, the sent line stays', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  const count = (text) => Array.from(env.d.getElementById('transfers').children).filter((li) => li.textContent === text).length
  const sent = 'Текст отправлен в буфер обмена ПК (6 симв.)'
  const refusal = { t: 'error', reason: "clipboard_busy: the PC's clipboard could not be opened", ref: 'clip_send' }
  const other = { t: 'error', reason: 'unknown monitor', ref: 'input' }
  env.d.getElementById('clipText').value = 'привет'
  ws.push(other)
  for (let i = 0; i < 2; i++) {
    env.d.getElementById('clipSend').click()
    await tick()
    ws.push(refusal)
  }
  assert.equal(count(sent), 2)
  assert.equal(count('Ошибка: ' + refusal.reason), 2)
  ws.push(other) // the refusals in between do not unfold an error of another request
  assert.equal(count('Ошибка: unknown monitor'), 1)
})

tdom('clipboard: a refusal of fetching is listed each time, other repeated errors stay folded', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  const count = (text) => Array.from(env.d.getElementById('transfers').children).filter((li) => li.textContent === text).length
  const refusal = { t: 'error', reason: "clipboard_busy: the PC's clipboard could not be opened", ref: 'clip_fetch' }
  const other = { t: 'error', reason: 'unknown monitor', ref: 'input' }
  const bare = { t: 'error', reason: 'no such session' }
  ws.push(other)
  for (let i = 0; i < 2; i++) {
    env.d.getElementById('clipFetch').click()
    ws.push(refusal)
  }
  assert.equal(count('Ошибка: ' + refusal.reason), 2)
  ws.push(other) // the refusals in between do not unfold an error of another request
  assert.equal(count('Ошибка: unknown monitor'), 1)
  ws.push(bare)
  ws.push(bare)
  assert.equal(count('Ошибка: no such session'), 1)
})

tdom('upload: file_put with sha256, then in-order chunks of <=256 KiB, last flagged', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  const bytes = nodeCrypto.randomBytes(262144 * 2 + 10)
  const file = { name: 'отчёт.bin', size: bytes.length, arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.length) }
  env.d.getElementById('destDir').value = 'C:\\Temp'
  const drop = new env.w.Event('drop', { bubbles: true, cancelable: true })
  drop.dataTransfer = { types: ['Files'], files: [file] }
  env.d.getElementById('screenWrap').dispatchEvent(drop)
  for (let i = 0; i < 50 && ws.sent.length < 4; i++) await tick(10)
  const put = ws.json().find((m) => m.t === 'file_put')
  assert.equal(put.name, 'отчёт.bin')
  assert.equal(put.size, bytes.length)
  assert.equal(put.sha256, nodeCrypto.createHash('sha256').update(bytes).digest('hex'))
  assert.equal(put.dest_dir, 'C:\\Temp')
  assert.match(put.transfer_id, /^[0-9a-f-]{36}$/)
  const chunks = ws.sent.filter((s) => typeof s !== 'string').map((s) => ({ h: core.parseChunkHeader(s.buffer.slice(s.byteOffset, s.byteOffset + s.byteLength)), body: s.subarray(28) }))
  assert.deepEqual(chunks.map((c) => [c.h.offset, c.h.size, c.h.last]), [[0, 262144, false], [262144, 262144, false], [524288, 10, true]])
  assert.ok(chunks.every((c) => c.h.transferId === put.transfer_id))
  assert.equal(Buffer.concat(chunks.map((c) => Buffer.from(c.body))).equals(bytes), true)
})

tdom('upload: an empty file is one empty last chunk; an over-limit file is refused locally', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  const mk = (size) => ({ name: 'x', size, arrayBuffer: async () => new ArrayBuffer(size) })
  const drop = (f) => { const e = new env.w.Event('drop', { bubbles: true, cancelable: true }); e.dataTransfer = { types: ['Files'], files: [f] }; env.d.getElementById('screenWrap').dispatchEvent(e) }
  drop(mk(0))
  drop({ name: 'big', size: 104857601, arrayBuffer: async () => { throw new Error('must not read') } })
  await tick(80)
  const chunks = ws.sent.filter((s) => typeof s !== 'string')
  assert.equal(chunks.length, 1)
  assert.equal(chunks[0].length, 28)
  assert.equal(chunks[0][1], 1)
  assert.equal(ws.json().filter((m) => m.t === 'file_put').length, 1)
  assert.match(env.d.getElementById('transfers').textContent, /больше 100 МБ/)
})

tdom('download: file_get, then fetch with the resume header and a saved blob', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  const calls = []
  env.w.fetch = async (url, init) => (calls.push([url, init]), { ok: true, status: 200, blob: async () => ({ size: 5 }) })
  env.w.URL.createObjectURL = () => 'blob:x'
  env.w.URL.revokeObjectURL = () => {}
  const clicked = []
  env.w.HTMLAnchorElement.prototype.click = function () { clicked.push([this.download, this.href]) }
  env.d.getElementById('downloadPath').value = 'C:\\Windows\\win.ini'
  env.d.getElementById('downloadGo').click()
  assert.deepEqual(ws.json().pop(), { t: 'file_get', path: 'C:\\Windows\\win.ini' })
  ws.push({ t: 'file_ready', transfer_id: '123e4567-e89b-42d3-a456-426614174000', name: 'C:\\Windows\\win.ini', size: 5 })
  await tick(20)
  assert.equal(calls[0][0], '/t/1001/support/viewer/download/123e4567-e89b-42d3-a456-426614174000')
  assert.equal(calls[0][1].headers['X-Support-Resume'], 'RT1')
  assert.deepEqual(clicked, [['win.ini', 'blob:x']])
})

const NOT_LOCAL = {
  en: "Only files on the PC's own drives can be downloaded. Copy the file to the PC, then download it.",
  ru: 'Скачать можно только файлы с дисков самого ПК. Скопируйте файл на ПК, затем скачайте его.',
}

test('the text of a refused download path, in both languages', () => {
  assert.equal(core.TEXTS.en.downloadNotLocal, NOT_LOCAL.en)
  assert.equal(core.TEXTS.ru.downloadNotLocal, NOT_LOCAL.ru)
})

tdom('download refused with path_not_local: the own text, as an error, every time', async () => {
  for (const lang of ['en', 'ru']) {
    const env = boot({ local: { 'it-support-viewer-lang': lang } })
    const ws = await attach(env, { state: 'active' })
    const items = () => Array.from(env.d.getElementById('transfers').children)
    for (const times of [1, 2]) { // the same refusal twice is listed twice
      env.d.getElementById('downloadPath').value = '\\\\server\\share\\a.txt'
      env.d.getElementById('downloadGo').click()
      assert.deepEqual(ws.json().pop(), { t: 'file_get', path: '\\\\server\\share\\a.txt' })
      ws.push({ t: 'error', reason: 'path_not_local', ref: 'file_get' })
      assert.equal(items().filter((li) => li.textContent === NOT_LOCAL[lang] && li.getAttribute('data-level') === 'error').length, times, lang)
    }
    assert.equal(items().some((li) => li.textContent.includes('path_not_local')), false, lang)
  }
})

tdom('download refused for another reason does not show the text of path_not_local', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  ws.push({ t: 'error', reason: 'not_found: no such file', ref: 'file_get' })
  const text = env.d.getElementById('transfers').textContent
  assert.match(text, /not_found: no such file/)
  assert.equal(text.includes(NOT_LOCAL.ru), false)
})

tdom('AI session shows the badge; the remote cursor is placed in percent of the screen', async () => {
  const env = boot()
  const ws = await attach(env, { kind: 'ai', state: 'active' })
  assert.equal(env.d.getElementById('kindBadge').classList.contains('hidden'), false)
  ws.push(tileFrame({ sw: 1920, sh: 1080 }))
  await env.w.supportViewer.settled()
  ws.push({ t: 'cursor', x: 960, y: 270 })
  const cur = env.d.getElementById('remoteCursor')
  assert.equal(cur.style.left, '50%')
  assert.equal(cur.style.top, '25%')
})

tdom('virtual keyboard: input events on the hidden field become text / Backspace / Enter', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  const k = env.d.getElementById('kbd')
  const fire = (props) => { const e = new env.w.Event('input', { bubbles: true }); Object.assign(e, props); k.dispatchEvent(e) }
  fire({ inputType: 'insertText', data: 'q' })
  fire({ inputType: 'deleteContentBackward', data: null })
  fire({ inputType: 'insertLineBreak', data: null })
  await tick(40)
  assert.deepEqual(inputs(ws), [
    { k: 'text', s: 'q' }, { k: 'key', code: 'Backspace', down: true }, { k: 'key', code: 'Backspace', down: false },
    { k: 'key', code: 'Enter', down: true }, { k: 'key', code: 'Enter', down: false },
  ])
})

tdom('blur releases held keys and buttons', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  const c = env.d.getElementById('screen')
  c.dispatchEvent(new env.w.KeyboardEvent('keydown', { code: 'ShiftLeft', key: 'Shift', bubbles: true }))
  ptr(env.w, c, 'pointerdown', { clientX: 1, clientY: 1, button: 2 })
  await tick(30)
  env.w.dispatchEvent(new env.w.Event('blur'))
  await tick(5)
  const evs = inputs(ws)
  assert.deepEqual(evs.slice(-2), [{ k: 'key', code: 'ShiftLeft', down: false }, { k: 'up', b: 'right' }])
})

// ---------------------------------------------------------------- several operators: the participants list and Leave

const ME = { pid: 'p_me', name: 'Иван', kind: 'manual' }
const PETR = { pid: 'p_petr', name: 'Пётр', kind: 'manual' }
const MARIA_AI = { pid: 'p_ai', name: 'Мария', kind: 'ai' }

tdom('participants: a lone operator sees no list and the button says End', async () => {
  const env = boot()
  await attach(env, { state: 'active', participant_id: 'p_me', participants: [ME] })
  const list = env.d.getElementById('participants')
  assert.equal(list.textContent, '')
  assert.equal(list.classList.contains('hidden'), true)
  assert.equal(env.d.getElementById('endBtn').textContent, 'Завершить')
})

tdom('participants: attached with others lists everybody, marks me, labels AI, and the button says Leave', async () => {
  const env = boot()
  await attach(env, { state: 'active', participant_id: 'p_me', participants: [ME, PETR, MARIA_AI] })
  const list = env.d.getElementById('participants')
  assert.equal(list.textContent, 'на сеансе: Иван (вы), Пётр, ИИ Мария')
  assert.equal(list.classList.contains('hidden'), false)
  assert.equal(env.d.getElementById('endBtn').textContent, 'Выйти')
})

tdom('participants: one operator in two places shows both, the AI one labelled, and only my own place gets the «вы» mark', async () => {
  const env = boot()
  const ME_AI = { pid: 'p_me_ai', name: 'Иван', kind: 'ai' }
  const ws = await attach(env, { state: 'active', participant_id: 'p_me', participants: [ME, ME_AI] })
  const list = env.d.getElementById('participants')
  assert.equal(list.textContent, 'на сеансе: Иван (вы), ИИ Иван')
  assert.equal(list.classList.contains('hidden'), false)
  assert.equal(env.d.getElementById('endBtn').textContent, 'Выйти')
  ws.push({ t: 'participants', list: [ME] }) // the AI place left
  assert.equal(list.textContent, '')
})

tdom('participants message re-renders the list on a join and a leave', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active', participant_id: 'p_me', participants: [ME] })
  const list = env.d.getElementById('participants')
  ws.push({ t: 'participants', list: [ME, PETR] })
  assert.equal(list.textContent, 'на сеансе: Иван (вы), Пётр')
  assert.equal(env.d.getElementById('endBtn').textContent, 'Выйти')
  ws.push({ t: 'participants', list: [ME, PETR, MARIA_AI] })
  assert.equal(list.textContent, 'на сеансе: Иван (вы), Пётр, ИИ Мария')
  ws.push({ t: 'participants', list: [PETR, ME] }) // order is the relay's: shown as sent
  assert.equal(list.textContent, 'на сеансе: Пётр, Иван (вы)')
  ws.push({ t: 'participants', list: [ME] }) // everybody else left: back to a plain session
  assert.equal(list.textContent, '')
  assert.equal(list.classList.contains('hidden'), true)
  assert.equal(env.d.getElementById('endBtn').textContent, 'Завершить')
})

tdom('participants: only my own pid gets the «вы» mark', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active', participant_id: 'p_petr', participants: [ME, PETR] })
  assert.equal(env.d.getElementById('participants').textContent, 'на сеансе: Иван, Пётр (вы)')
  ws.push({ t: 'participants', list: [{ pid: 'p_x', name: 'Пётр', kind: 'manual' }, PETR] }) // the same name is not me
  assert.equal(env.d.getElementById('participants').textContent, 'на сеансе: Пётр, Пётр (вы)')
})

tdom('participants: names are text, never markup; malformed entries and a bad list are ignored', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active', participant_id: 'p_me', participants: [ME] })
  const list = env.d.getElementById('participants')
  ws.push({ t: 'participants', list: [ME, { pid: 'p_e', name: '<img src=x onerror=alert(1)>', kind: 'manual' }, null, { pid: 'p_n' }, 7] })
  assert.equal(list.querySelector('img'), null)
  assert.equal(list.textContent, 'на сеансе: Иван (вы), <img src=x onerror=alert(1)>')
  ws.push({ t: 'participants', list: 'nope' })
  assert.equal(list.textContent, '')
  assert.equal(list.classList.contains('hidden'), true)
})

tdom('Leave: with others connected the two-click button says Leave twice and sends end', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active', participant_id: 'p_me', participants: [ME, PETR] })
  const b = env.d.getElementById('endBtn')
  b.click()
  assert.equal(b.textContent, 'Точно выйти?')
  assert.equal(ws.json().some((m) => m.t === 'end'), false)
  b.click()
  assert.deepEqual(ws.json().pop(), { t: 'end' })
  assert.equal(b.textContent, 'Выйти')
})

tdom('Leave: alone, the armed button says «Точно завершить?»', async () => {
  const env = boot()
  await attach(env, { state: 'active', participant_id: 'p_me', participants: [ME] })
  const b = env.d.getElementById('endBtn')
  b.click()
  assert.equal(b.textContent, 'Точно завершить?')
})

tdom('Leave: a participants message while the button is armed does not overwrite the confirmation, the label follows after it', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active', participant_id: 'p_me', participants: [ME, PETR] })
  const b = env.d.getElementById('endBtn')
  b.click()
  assert.equal(b.textContent, 'Точно выйти?')
  ws.push({ t: 'participants', list: [ME] }) // Peter left meanwhile
  assert.equal(b.textContent, 'Точно выйти?')
  assert.equal(b.getAttribute('data-armed'), '1')
  await tick(4100) // the arm times out: the label is the one for a lone operator
  assert.equal(b.getAttribute('data-armed'), null)
  assert.equal(b.textContent, 'Завершить')
})

tdom('participants: a reconnect (resume) takes the list from the new attached message', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active', participant_id: 'p_me', participants: [ME, PETR] })
  ws.close(1006)
  await tick(1100)
  await tick()
  const ws2 = FakeWS.all[1]
  ws2.push({ t: 'attached', session_id: 's1', pc_name: 'BUH-PC', operator: 'Иван', state: 'active', monitors: [{ i: 0, primary: true }], resume_token: 'RT2',
    participant_id: 'p_me', participants: [ME] })
  assert.equal(env.d.getElementById('participants').textContent, '')
  assert.equal(env.d.getElementById('endBtn').textContent, 'Завершить')
})

// ---------------------------------------------------------------- reusable viewer links

const LK = (secret = 'S1', at = Date.now()) => ({ 'it-support-link:TICKET1': JSON.stringify({ s: secret, at }) })
const banner = (env) => env.d.getElementById('banner').textContent
const reopenBtn = (env) => env.d.getElementById('reopenBtn')

test('pruneLinkSecrets keeps fresh and unrelated keys, drops old and garbage ones', () => {
  const m = new Map()
  const st = { get length() { return m.size }, key: (i) => [...m.keys()][i] ?? null, getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: (k) => m.delete(k) }
  const now = 10 * 24 * 3600 * 1000
  core.writeLinkSecret(st, 'fresh', 'A', now - 1000)
  core.writeLinkSecret(st, 'old', 'B', now - 3 * 24 * 3600 * 1000)
  m.set('it-support-link:garbage', 'not json')
  m.set('it-support-link:nos', JSON.stringify({ at: now }))
  m.set('other', 'keep')
  m.set('it-support-resume:x', 'keep')
  core.pruneLinkSecrets(st, now)
  assert.deepEqual([...m.keys()].sort(), ['it-support-link:fresh', 'it-support-resume:x', 'other'])
  assert.equal(core.readLinkSecret(st, 'fresh'), 'A')
  assert.equal(core.readLinkSecret(st, 'gone'), '')
  core.dropLinkSecret(st, 'fresh')
  assert.equal(core.readLinkSecret(st, 'fresh'), '')
  assert.equal(core.readLinkSecret({ getItem() { throw new Error('x') } }, 't'), '')
})

test('firstFrame: secret beats resume token beats plain attach', () => {
  assert.deepEqual(core.firstFrame('T', 'S', 'R'), { t: 'attach', ticket: 'T', link_secret: 'S' })
  assert.deepEqual(core.firstFrame('T', '', 'R'), { t: 'resume', resume_token: 'R' })
  assert.deepEqual(core.firstFrame('T', '', ''), { t: 'attach', ticket: 'T' })
  assert.deepEqual(core.firstFrame('', 'S', ''), { t: 'attach', ticket: '' })
})

tdom('attached with link_secret stores it in localStorage', async () => {
  const env = boot()
  await attach(env, { state: 'active', link_secret: 'SEC', link_reuse_s: 3600 })
  assert.equal(core.readLinkSecret(env.w.localStorage, 'TICKET1'), 'SEC')
})

tdom('boot with a stored secret sends attach + secret even with a resume token; a reconnect does too', async () => {
  const env = boot({ local: LK(), storage: { 'it-support-resume:TICKET1': 'RT9' } })
  await tick()
  assert.deepEqual(FakeWS.all[0].json(), [{ t: 'attach', ticket: 'TICKET1', link_secret: 'S1' }])
  const ws = await attach(env, { state: 'active', link_reuse_s: 3600 })
  ws.close(1006)
  await tick(1200)
  assert.deepEqual(FakeWS.all[1].json(), [{ t: 'attach', ticket: 'TICKET1', link_secret: 'S1', reconnect: true }])
  assert.equal(env.d.getElementById('reopenBtn').classList.contains('hidden'), true)
})

tdom('link_secret_required without a sent secret: the secret written by another tab within 2 s is used', async () => {
  const env = boot()
  await tick()
  FakeWS.all[0].push({ t: 'error', reason: 'link_secret_required' })
  FakeWS.all[0].close(4401)
  await tick(300)
  env.w.localStorage.setItem('it-support-link:TICKET1', JSON.stringify({ s: 'S2', at: Date.now() }))
  await tick(500)
  assert.equal(FakeWS.all.length, 2)
  assert.deepEqual(FakeWS.all[1].json(), [{ t: 'attach', ticket: 'TICKET1', link_secret: 'S2' }])
})

tdom('link_secret_required without a sent secret and nothing written: the other-browser message, no extra sockets', async () => {
  const env = boot()
  await tick()
  FakeWS.all[0].push({ t: 'error', reason: 'link_secret_required' })
  FakeWS.all[0].close(4401)
  await tick(2400)
  assert.match(banner(env), /открыта в другом браузере/)
  assert.equal(FakeWS.all.length, 1)
})

for (const [reason, extra, re, dropped] of [
  ['link_secret_required', {}, /открыта в другом браузере/, false],
  ['link_ip_mismatch', {}, /с того же IP-адреса/, false],
  ['link_expired', { window_s: 3600 }, /действует 60 мин после последнего отключения/, true],
  ['bad_ticket', {}, /Ссылка больше не действует/, true],
]) {
  tdom('with a sent secret, ' + reason + ' shows its message' + (dropped ? ' and forgets the secret' : ''), async () => {
    const env = boot({ local: LK() })
    await tick()
    FakeWS.all[0].push({ t: 'error', reason, ...extra })
    FakeWS.all[0].close(4401)
    assert.match(banner(env), re)
    assert.equal(core.readLinkSecret(env.w.localStorage, 'TICKET1') === '', dropped)
    await tick(300)
    assert.equal(FakeWS.all.length, 1)
  })
}

tdom('link_ip_mismatch with a resume token (live session, new IP) falls back to resume instead of failing', async () => {
  const env = boot({ local: LK(), storage: { 'it-support-resume:TICKET1': 'RT9' } })
  await tick()
  assert.deepEqual(FakeWS.all[0].json(), [{ t: 'attach', ticket: 'TICKET1', link_secret: 'S1' }])
  FakeWS.all[0].push({ t: 'error', reason: 'link_ip_mismatch' })
  FakeWS.all[0].close(4401)
  await tick(100)
  assert.equal(FakeWS.all.length, 2)
  assert.deepEqual(FakeWS.all[1].json(), [{ t: 'resume', resume_token: 'RT9' }])
  assert.doesNotMatch(banner(env), /с того же IP-адреса/)
})

tdom('state ended with a reusable link shows the button; click reconnects with the secret and requests a new session', async () => {
  const env = boot({ local: LK() })
  const ws = await attach(env, { state: 'active', link_reuse_s: 3600 })
  ws.push({ t: 'state', state: 'ended', reason: 'client_abort' })
  assert.equal(reopenBtn(env).classList.contains('hidden'), false)
  assert.equal(reopenBtn(env).textContent, 'Запросить новый сеанс')
  reopenBtn(env).click()
  await tick()
  assert.equal(FakeWS.all.length, 2)
  const w2 = FakeWS.all[1]
  assert.deepEqual(w2.json(), [{ t: 'attach', ticket: 'TICKET1', link_secret: 'S1' }])
  w2.push({ t: 'link_ended', pc_name: 'BUH-PC', reason: 'client_abort' })
  assert.deepEqual(w2.json().slice(1), [{ t: 'reopen' }])
  w2.push({ t: 'reopening', pc_name: 'BUH-PC' })
  assert.match(banner(env), /Запрошен новый сеанс/)
  w2.push({ t: 'attached', session_id: 's2', pc_name: 'BUH-PC', operator: 'Иван', mode: 'ask', kind: 'manual', state: 'active', monitors: [{ i: 0, primary: true }], resume_token: 'RT2', link_reuse_s: 3600 })
  assert.equal(env.d.getElementById('endBtn').disabled, false)
  assert.equal(reopenBtn(env).classList.contains('hidden'), true)
})

tdom('page load into link_ended: button, no reopen until the click, then reopen on the same socket', async () => {
  const env = boot({ local: LK() })
  await tick()
  const ws = FakeWS.all[0]
  ws.push({ t: 'link_ended', pc_name: 'BUH-PC', reason: 'client_abort' })
  assert.match(banner(env), /Сеанс на ПК BUH-PC завершён: пользователь прервал/)
  assert.equal(reopenBtn(env).classList.contains('hidden'), false)
  await tick(50)
  assert.equal(ws.json().filter((m) => m.t === 'reopen').length, 0)
  reopenBtn(env).click()
  assert.equal(ws.json().filter((m) => m.t === 'reopen').length, 1)
  assert.equal(FakeWS.all.length, 1)
})

tdom('reopen error: message and a retry button; pc_gone is fatal without a button', async () => {
  const env = boot({ local: LK() })
  await tick()
  const ws = FakeWS.all[0]
  ws.push({ t: 'link_ended', pc_name: 'BUH-PC', reason: 'client_abort' })
  ws.push({ t: 'error', reason: 'denied', ref: 'reopen', message: 'x' })
  assert.match(banner(env), /отклонил подключение/)
  assert.equal(reopenBtn(env).textContent, 'Повторить запрос')
  assert.equal(reopenBtn(env).classList.contains('hidden'), false)
  assert.equal(ws.readyState, 1)
  reopenBtn(env).click()
  assert.equal(ws.json().filter((m) => m.t === 'reopen').length, 1)
  ws.push({ t: 'error', reason: 'pc_gone', ref: 'reopen' })
  assert.match(banner(env), /ПК удалён или это была разовая поддержка/)
  ws.close(4401)
  await tick(300)
  assert.equal(FakeWS.all.length, 1)
})

tdom('reopen error session_ended: its own text in both languages and a retry button', async () => {
  assert.equal(core.TEXTS.en.reopenErrors.session_ended, 'The session on the PC ended before the user answered.')
  assert.equal(core.TEXTS.ru.reopenErrors.session_ended, 'Сеанс на ПК завершился до ответа пользователя.')
  const env = boot({ local: LK() })
  await tick()
  const ws = FakeWS.all[0]
  ws.push({ t: 'link_ended', pc_name: 'BUH-PC', reason: 'client_abort' })
  reopenBtn(env).click()
  ws.push({ t: 'error', reason: 'session_ended', ref: 'reopen', message: 'x' })
  assert.equal(banner(env), core.TEXTS.ru.reopenErrors.session_ended)
  assert.equal(reopenBtn(env).textContent, 'Повторить запрос')
  assert.equal(reopenBtn(env).classList.contains('hidden'), false)
  assert.equal(ws.readyState, 1)
})

tdom('reopen: operator_revoked is fatal without a button; link_idle ends the page without a reconnect', async () => {
  const env = boot({ local: LK() })
  await tick()
  const ws = FakeWS.all[0]
  ws.push({ t: 'link_ended', pc_name: 'BUH-PC', reason: 'client_abort' })
  ws.push({ t: 'error', reason: 'operator_revoked', ref: 'reopen' })
  assert.match(banner(env), /Доступ оператора отозван/)
  assert.equal(reopenBtn(env).classList.contains('hidden'), true)
  ws.close(4401)
  await tick(1200)
  assert.equal(FakeWS.all.length, 1)
  const env2 = boot({ local: LK() })
  await tick()
  FakeWS.all[0].push({ t: 'error', reason: 'link_idle' })
  FakeWS.all[0].close(4401)
  await tick(1200)
  assert.equal(FakeWS.all.length, 1)
  assert.notEqual(banner(env2), 'Подключение…')
})

tdom('a first open without a stored secret never sends reopen and shows no reopen button', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  ws.push({ t: 'state', state: 'ended', reason: 'client_abort' })
  assert.equal(ws.json().filter((m) => m.t === 'reopen').length, 0)
  assert.equal(reopenBtn(env).classList.contains('hidden'), true)
})

tdom('screen badge: logon, locked, desktop with login, absent; R->V screen updates it; unknown t is ignored', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active', screen: 'logon', login: null })
  const b = env.d.getElementById('screenBadge')
  assert.equal(b.textContent, 'Экран входа Windows')
  assert.equal(b.classList.contains('hidden'), false)
  ws.push({ t: 'screen', screen: 'locked', login: 'ivan' })
  assert.equal(b.textContent, 'Экран заблокирован')
  ws.push({ t: 'screen', screen: 'desktop', login: 'ivan' })
  assert.equal(b.textContent, 'Рабочий стол: ivan')
  ws.push({ t: 'something_new', screen: 'logon' })
  assert.equal(b.textContent, 'Рабочий стол: ivan')
  const env2 = boot()
  await attach(env2, { state: 'active' })
  assert.equal(env2.d.getElementById('screenBadge').classList.contains('hidden'), true)
})

tdom('Ctrl+Alt+Del button: hidden without the sas feature, sends input {k:sas} with it', async () => {
  const env = boot()
  await attach(env, { state: 'active', features: [] })
  assert.equal(env.d.getElementById('sasBtn').classList.contains('hidden'), true)
  const env2 = boot()
  const ws = await attach(env2, { state: 'active', features: ['sas'] })
  const btn = env2.d.getElementById('sasBtn')
  assert.equal(btn.classList.contains('hidden'), false)
  assert.equal(btn.disabled, false)
  btn.click()
  await tick(80)
  assert.deepEqual(inputs(ws).filter((e) => e.k === 'sas'), [{ k: 'sas' }])
})

tdom('REASONS: no_screen_stream and nobody_logged_in have Russian texts', async () => {
  for (const reason of ['no_screen_stream', 'nobody_logged_in']) {
    const env = boot()
    const ws = await attach(env, { state: 'active' })
    ws.push({ t: 'state', state: 'ended', reason })
    const txt = env.d.getElementById('banner').textContent
    assert.equal(txt.includes(reason), false)
    assert.match(txt, /[а-я]/)
  }
})

tdom('consent_required: its own Russian text in the ended banner, the reopen button as after client_abort', async () => {
  const shown = {}
  for (const reason of ['client_abort', 'consent_required']) {
    const env = boot({ local: LK() })
    const ws = await attach(env, { state: 'active', link_reuse_s: 3600 })
    ws.push({ t: 'state', state: 'ended', reason })
    shown[reason] = banner(env)
    assert.equal(banner(env).includes(reason), false)
    assert.equal(env.d.getElementById('endBtn').disabled, true)
    assert.equal(env.w.sessionStorage.getItem('it-support-resume:TICKET1'), null)
    assert.equal(reopenBtn(env).classList.contains('hidden'), false)
  }
  assert.match(shown.consent_required, /согласи/)
  assert.notEqual(shown.consent_required, shown.client_abort)
})

tdom('consent_required: link_ended shows its text and offers to reopen', async () => {
  const env = boot({ local: LK() })
  await tick()
  const ws = FakeWS.all[0]
  ws.push({ t: 'link_ended', pc_name: 'BUH-PC', reason: 'consent_required' })
  assert.match(banner(env), /Сеанс на ПК BUH-PC завершён: .*согласи/)
  assert.equal(banner(env).includes('consent_required'), false)
  assert.equal(reopenBtn(env).classList.contains('hidden'), false)
  reopenBtn(env).click()
  assert.equal(ws.json().filter((m) => m.t === 'reopen').length, 1)
})

tdom('sas_failed shows a Russian text by the cause, in the transfers list', async () => {
  const cases = [
    ['policy: SoftwareSASGeneration=0 does not allow services', 'Не удалось отправить Ctrl+Alt+Del: политика ПК запрещает (SoftwareSASGeneration)'],
    ['not the console session', 'Не удалось отправить Ctrl+Alt+Del: сеанс не на консоли ПК'],
    ['boom', 'Не удалось отправить Ctrl+Alt+Del: ошибка на ПК'],
  ]
  for (const [detail, want] of cases) {
    const env = boot()
    const ws = await attach(env, { state: 'active', features: ['sas'] })
    ws.push({ t: 'error', reason: 'sas_failed', detail })
    const items = Array.from(env.d.getElementById('transfers').children).map((li) => li.textContent)
    assert.deepEqual(items.filter((t) => t.startsWith('Не удалось')), [want])
    assert.equal(items.some((t) => t.includes('sas_failed')), false)
  }
})

tdom('a refused monitor switch puts the selector back and the old screen is drawn again', async () => {
  const env = boot()
  const ws = await attach(env, { state: 'active' })
  const select = env.d.getElementById('monitor')
  const lines = () => Array.from(env.d.getElementById('transfers').children).map((li) => li.textContent)
  const drawn = async (monitor) => {
    ws.push(tileFrame({ monitor, sw: 1920, sh: 1080 }))
    await env.w.supportViewer.settled()
    return env.w.supportViewer.stats().tilesDrawn
  }
  assert.equal(await drawn(0), 1)
  for (const times of [1, 2]) { // the same refusal twice is listed twice
    select.value = '1'
    select.dispatchEvent(new env.w.Event('change', { bubbles: true }))
    assert.equal(ws.json().filter((m) => m.t === 'screen_config' && m.monitor === 1).length, times)
    assert.equal(await drawn(0), times) // waiting for the other screen
    ws.push({ t: 'error', reason: 'screen_too_large', ref: 'screen_config', monitor: 0 })
    assert.deepEqual(ws.json().pop(), { t: 'screen_config', monitor: 0, quality: 60 }) // asks for a whole picture
    assert.equal(select.value, '0')
    assert.equal(env.w.supportViewer.stats().monitor, 0)
    assert.equal(await drawn(0), times + 1)
    assert.equal(lines().filter((t) => t.includes('Экран не переключён: экран ПК больше, чем сервер может записать')).length, times)
  }
  assert.equal(await drawn(1), 3) // tiles of the refused screen stay out
  assert.equal(lines().some((t) => t.includes('screen_too_large')), false)
})
