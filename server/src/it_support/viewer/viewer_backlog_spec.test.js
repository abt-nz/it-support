// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
'use strict'
// The page behind its own tiles: a waiting tile that a newer one covers is skipped, a newer tile never ends under an older one, what
// became obsolete is not drawn, the page says when it is late (PROTOCOL.md R→V), and at 64 MiB of waiting tiles it asks for a full
// picture. The clock, the timers and every decode are driven by the test.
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
const tick = () => new Promise((r) => setTimeout(r, 0))

const LATE = {
  en: 'The picture is late: the PC may already show something else.',
  ru: 'Изображение отстаёт: на экране ПК уже может быть другое.',
}
const ON = { t: 'picture_late', late: true }
const OFF = { t: 'picture_late', late: false }
const FAILURE = { t: 'screen_error', code: 'capture', step: 'bitblt', errno: 5 }
const MIB4 = 4 * 1024 * 1024
const KEY = 1 // tile flags: a tile of a full picture
const END = 2 // the last tile of a frame

const ATTACHED = {
  t: 'attached', session_id: 's1', pc_name: 'BUH-PC', operator: 'John', mode: 'ask', kind: 'manual', state: 'active', resume_token: 'RT1',
  participant_id: 'p1',
  monitors: [{ i: 0, x: 0, y: 0, w: 1920, h: 1080, primary: true }, { i: 1, x: 1920, y: 0, w: 1920, h: 1080 }],
}

// ---------------------------------------------------------------- harness

/** An attached page. `env.clock` is its time, `advance` runs its timers, every decode waits until the test ends it. */
function boot(t, { lang = 'en', state = 'active', attach = {} } = {}) {
  const dom = new JSDOM(HTML, { url: 'https://acme.test:8443/t/1001/support/view#k=TICKET1', runScripts: 'outside-only', pretendToBeVisual: true })
  const w = dom.window
  t.after(() => w.close())
  w.localStorage.setItem(LANG_KEY, lang)
  const env = { w, sockets: [], timers: [], decodes: [], drawn: [], places: [], clock: 100000, serial: 100, peak: 0, throwing: new Set() }
  env.$ = (id) => w.document.getElementById(id)
  env.ws = () => env.sockets[env.sockets.length - 1]
  env.banner = () => env.$('banner').textContent
  env.level = () => env.$('banner').getAttribute('data-level')
  env.canvas = () => [env.$('screen').width, env.$('screen').height]

  // the clock and the timers
  Object.defineProperty(w.performance, 'now', { configurable: true, value: () => env.clock })
  w.Date.now = () => env.clock
  let timerId = 0
  w.setTimeout = (fn, ms = 0, ...args) => {
    timerId += 1
    env.timers.push({ id: timerId, at: env.clock + Number(ms), run: () => fn(...args) })
    return timerId
  }
  w.clearTimeout = (id) => { env.timers = env.timers.filter((x) => x.id !== id) }
  env.advance = (ms) => {
    const end = env.clock + ms
    for (let runs = 0; ; runs++) {
      assert.ok(runs < 10000, 'the timers of the page do not stop')
      const due = env.timers.filter((x) => x.at <= end).sort((a, b) => a.at - b.at || a.id - b.id)[0]
      if (!due) break
      env.timers.splice(env.timers.indexOf(due), 1)
      env.clock = Math.max(env.clock, due.at)
      due.run()
    }
    env.clock = end
  }

  // the decodes: a tile is known by the length of its JPEG
  w.createImageBitmap = (blob) => {
    const d = { id: blob.size, end: null, closed: 0 }
    env.decodes.push(d)
    env.peak = Math.max(env.peak, env.decodes.filter((x) => x.end !== 'fail' && !x.closed).length)
    if (env.throwing.has(d.id)) {
      d.end = 'fail'
      throw new Error('cannot decode')
    }
    return new Promise((resolve, reject) => {
      d.ok = () => { d.end = 'ok'; resolve({ id: d.id, close() { d.closed += 1 } }) }
      d.fail = () => { d.end = 'fail'; reject(new Error('bad JPEG')) }
    })
  }
  w.HTMLCanvasElement.prototype.getContext = () => ({
    drawImage(bmp, x, y) {
      env.drawn.push(bmp.id)
      env.places.push([x, y])
    },
  })
  w.HTMLCanvasElement.prototype.getBoundingClientRect = () => ({ left: 0, top: 0, width: 960, height: 540 })
  w.WebSocket = class FakeWS {
    static OPEN = 1
    constructor() { this.readyState = 0; this.sent = []; this.bufferedAmount = 0; env.sockets.push(this) }
    send(d) { this.sent.push(d) }
    close() { this.readyState = 3 }
    open() { this.readyState = 1; this.onopen && this.onopen({}) }
    lose(code) { this.readyState = 3; this.onclose && this.onclose({ code }) }
    push(o) { this.onmessage({ data: JSON.stringify(o) }) }
  }

  /** A SCREEN_TILE arrives. Returns its name: the length of its JPEG, its own unless `bytes` is given. */
  env.tile = ({ x = 0, y = 0, w: tw = 64, h: th = 64, sw = 1920, sh = 1080, monitor = 0, flags = 0, bytes } = {}) => {
    const id = bytes === undefined ? ++env.serial : bytes
    const buf = new w.ArrayBuffer(20 + id)
    const v = new DataView(buf)
    v.setUint8(0, 1); v.setUint8(1, flags); v.setUint8(2, monitor); v.setUint32(4, 1)
    ;[x, y, tw, th, sw, sh].forEach((n, i) => v.setUint16(8 + 2 * i, n))
    env.ws().onmessage({ data: buf })
    return id
  }
  /** Eight tiles far from the tested area: they take the eight decode slots, so that what follows waits. */
  env.plugs = (o = {}) => Array.from({ length: 8 }, (_, i) => env.tile({ x: i * 64, y: 960, ...o }))
  /** `n` tiles side by side, none covering another, 4 MiB each unless `bytes` is given. */
  env.fill = (n = 16, o = {}) => Array.from({ length: n }, (_, i) => env.tile({ x: i * 64, bytes: MIB4, ...o }))

  env.started = () => env.decodes.map((d) => d.id)
  env.pending = () => env.decodes.filter((d) => d.end === null)
  env.finish = async (...ids) => {
    for (const id of ids) {
      const d = env.pending().find((x) => x.id === id)
      assert.ok(d, `no decode of tile ${id} is under way`)
      d.ok()
      await tick()
    }
  }
  env.fail = async (id) => {
    const d = env.pending().find((x) => x.id === id)
    assert.ok(d, `no decode of tile ${id} is under way`)
    d.fail()
    await tick()
  }
  /** Ends every decode, those that start meanwhile too; `reverse`: the newest of those under way first. */
  env.finishAll = async ({ reverse = false } = {}) => {
    for (let n = 0; env.pending().length; n++) {
      assert.ok(n < 1000, 'the decodes do not stop')
      const p = env.pending()
      p[reverse ? p.length - 1 : 0].ok()
      await tick()
    }
  }
  env.allClosed = () => {
    for (const d of env.decodes) if (d.end === 'ok') assert.equal(d.closed, 1, `bitmap of tile ${d.id}`)
  }
  env.messages = () => env.sockets.reduce((n, s) => n + s.sent.length, 0)
  env.configs = () => env.sockets.flatMap((s) => s.sent)
    .filter((s) => typeof s === 'string').map((s) => JSON.parse(s)).filter((m) => m.t === 'screen_config')

  w.eval(JS)
  env.ws().open()
  env.ws().push({ ...ATTACHED, state, ...attach })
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

function watchSettled(env) {
  const s = { done: false }
  env.w.supportViewer.settled().then(() => { s.done = true })
  return s
}

/** The connection breaks, the page connects again and is attached to the same session. */
function reconnect(env) {
  const before = env.sockets.length
  env.ws().lose(1011)
  env.advance(1000)
  assert.equal(env.sockets.length, before + 1)
  env.ws().open()
  env.ws().push(ATTACHED)
  env.ws().push({ t: 'state', state: 'active' })
}

// ---------------------------------------------------------------- placeTile (pure)

const rect = (name, x, y, w, h, since = 0) => ({ name, x, y, w, h, since })
const names = (list) => list.map((q) => q.name)
const covers = (a, b) => b.x >= a.x && b.y >= a.y && b.x + b.w <= a.x + a.w && b.y + b.h <= a.y + a.h
const overlaps = (a, b) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h

test('the limits of the backlog', () => {
  assert.equal(core.PAGE_LATE_MS, 5000)
  assert.equal(core.PAGE_CAUGHT_UP_MS, 1000)
  assert.equal(core.MAX_WAITING_BYTES, 67108864)
  assert.equal(core.FULL_PICTURE_MIN_MS, 3000)
})

test('placeTile: a covering tile takes the turn and the waiting time of the covered one', () => {
  const a = rect('a', 0, 0, 64, 64, 10)
  const x = rect('x', 200, 0, 64, 64, 20)
  const c = rect('c', 0, 0, 64, 64, 30) // the same rectangle
  const waiting = [a, x]
  const removed = core.placeTile(waiting, c)
  assert.deepEqual(names(waiting), ['c', 'x'])
  assert.deepEqual(names(removed), ['a'])
  assert.equal(removed[0], a)
  assert.equal(c.since, 10)
})

test('placeTile: several covered ones leave, the place of the first and the oldest time of all go to the new one', () => {
  const waiting = [rect('x', 500, 0, 8, 8, 1000), rect('a', 0, 0, 8, 8, 30), rect('y', 600, 0, 8, 8, 40),
    rect('b', 8, 0, 8, 8, 10), rect('z', 700, 0, 8, 8, 50)]
  const c = rect('c', 0, 0, 16, 8, 90)
  assert.deepEqual(names(core.placeTile(waiting, c)), ['a', 'b'])
  assert.deepEqual(names(waiting), ['x', 'c', 'y', 'z'])
  assert.equal(c.since, 10)
})

test('placeTile: a tile covered only in part stays, also when one pixel sticks out, and the new one goes last', () => {
  for (const [name, x, y, w, h] of [['left', 9, 10, 20, 20], ['top', 10, 9, 20, 20], ['right', 11, 10, 20, 20],
    ['bottom', 10, 11, 20, 20], ['larger', 0, 0, 100, 100]]) {
    const waiting = [rect(name, x, y, w, h, 5), rect('apart', 300, 0, 8, 8, 6)]
    const c = rect('c', 10, 10, 20, 20, 50)
    assert.deepEqual(core.placeTile(waiting, c), [], name)
    assert.deepEqual(names(waiting), [name, 'apart', 'c'], name)
    assert.equal(c.since, 50, name)
  }
  const waiting = []
  assert.deepEqual(core.placeTile(waiting, rect('c', 0, 0, 8, 8)), [])
  assert.deepEqual(names(waiting), ['c'])
})

test('placeTile: edges that only touch are no overlap', () => {
  const waiting = [rect('a', 64, 64, 64, 64), rect('left', 0, 64, 64, 64), rect('right', 128, 64, 64, 64),
    rect('above', 64, 0, 64, 64), rect('below', 64, 128, 64, 64)]
  core.placeTile(waiting, rect('c', 64, 64, 64, 64))
  assert.deepEqual(names(waiting), ['c', 'left', 'right', 'above', 'below'])
})

test('placeTile: the new tile never goes before a kept tile that it overlaps', () => {
  const a = () => rect('a', 0, 0, 64, 64, 1)
  const b = (name = 'b') => rect(name, 96, 0, 64, 64, 2) // partly under c
  const x = (name = 'x') => rect(name, 400, 0, 64, 64, 3)
  const c = () => rect('c', 0, 0, 128, 64, 9)
  for (const [before, after] of [
    [[a(), b()], ['b', 'c']],
    [[a(), b(), x()], ['b', 'c', 'x']],
    [[b(), a()], ['b', 'c']],
    [[b(), x(), a(), x('y')], ['b', 'x', 'c', 'y']], // the overlapped one is ahead anyway: the old turn
    [[a(), b('b1'), x(), b('b2'), x('y')], ['b1', 'x', 'b2', 'c', 'y']], // behind the last of them
    [[a(), rect('pixel', 127, 63, 64, 64), x()], ['pixel', 'c', 'x']],
  ]) {
    const t = c()
    const waiting = before.slice()
    assert.deepEqual(names(core.placeTile(waiting, t)), ['a'])
    assert.deepEqual(names(waiting), after, names(before).join())
    assert.equal(t.since, 1)
  }
})

test('placeTile: random tiles drawn in the meantime never put a newer pixel under an older one, and the picture is whole', () => {
  const SIDE = 8
  let movedBack = 0
  let skipped = 0
  for (let seed = 1; seed <= 500; seed++) {
    let state = seed
    const int = (n) => {
      state = (Math.imul(state, 1664525) + 1013904223) >>> 0
      return Math.floor((state / 4294967296) * n)
    }
    const shown = new Array(SIDE * SIDE).fill(0)
    const whole = new Array(SIDE * SIDE).fill(0)
    const paint = (canvas, q) => {
      for (let y = q.y; y < q.y + q.h; y++) {
        for (let x = q.x; x < q.x + q.w; x++) {
          assert.ok(canvas[y * SIDE + x] < q.name, `seed ${seed}: tile ${q.name} drawn over a newer one`)
          canvas[y * SIDE + x] = q.name
        }
      }
    }
    const waiting = []
    for (let n = 1; n <= 40; n++) {
      const w = 1 + int(5)
      const h = 1 + int(5)
      const t = rect(n, int(SIDE - w + 1), int(SIDE - h + 1), w, h, n * 10)
      const before = waiting.slice()
      const inside = before.filter((q) => covers(t, q))
      const kept = before.filter((q) => !inside.includes(q))
      let at = kept.length
      if (inside.length) {
        at = before.indexOf(inside[0])
        const turn = at
        kept.forEach((q, i) => { if (i >= turn && overlaps(t, q)) at = i + 1 })
        if (at > turn) movedBack++
      }
      const since = Math.min(t.since, ...inside.map((q) => q.since))
      const removed = core.placeTile(waiting, t)
      skipped += removed.length
      assert.deepEqual(names(removed), names(inside), `seed ${seed}`)
      assert.deepEqual(names(waiting), names([...kept.slice(0, at), t, ...kept.slice(at)]), `seed ${seed}`)
      assert.equal(t.since, since, `seed ${seed}`)
      paint(whole, t)
      while (waiting.length && int(10) < 3) paint(shown, waiting.shift())
    }
    while (waiting.length) paint(shown, waiting.shift())
    assert.deepEqual(shown, whole, `seed ${seed}`)
  }
  assert.ok(skipped > 0 && movedBack > 0, 'the random tiles reach the cases')
})

// ---------------------------------------------------------------- the page: what is skipped

tdom('a waiting tile that a newer one covers is neither decoded nor drawn; a partly covered one is', async (t) => {
  const env = boot(t)
  const plugs = env.plugs()
  const a = env.tile({ x: 0 })
  const b = env.tile({ x: 128 })
  const p = env.tile({ x: 256, w: 128 })
  const c = env.tile({ x: 0 }) // covers a
  const d = env.tile({ x: 320, w: 128 }) // covers a half of p
  assert.deepEqual(env.started(), plugs, 'eight decodes at a time, the rest waits')
  await env.finishAll()
  assert.deepEqual(env.drawn, [...plugs, c, b, p, d])
  assert.ok(!env.started().includes(a))
  assert.equal(env.w.supportViewer.stats().tilesDrawn, 12)
  env.allClosed()
})

tdom('an area that changes all the time keeps its turn and is drawn with its newest content', async (t) => {
  const env = boot(t)
  const plugs = env.plugs()
  env.tile({ x: 0 })
  const x = env.tile({ x: 128 })
  let area = 0
  const y = env.tile({ x: 256 })
  for (let i = 0; i < 20; i++) area = env.tile({ x: 0 })
  await env.finish(plugs[0])
  assert.deepEqual(env.started().slice(8), [area], 'the first free slot is that of the area')
  const next = env.tile({ x: 0 }) // the decode of `area` has started: it is drawn, then this one
  await env.finishAll()
  assert.deepEqual(env.drawn, [...plugs, area, x, y, next])
})

tdom('an area that changes faster than the page decodes is still drawn, again and again', async (t) => {
  const env = boot(t)
  env.plugs()
  const area = new Set()
  let other = 0
  for (let round = 0; round < 60; round++) {
    area.add(env.tile({ x: 0 }))
    area.add(env.tile({ x: 0 }))
    env.tile({ x: 64 + 64 * (other++ % 3), y: 64 }) // the rest of the screen changes too
    await env.finish(env.pending()[0].id)
  }
  const drawn = env.drawn.filter((id) => area.has(id))
  assert.ok(drawn.length >= 10, `the area was drawn ${drawn.length} times in 60 turns`)
  assert.deepEqual(drawn, drawn.slice().sort((p, q) => p - q), 'never back to older content')
})

tdom('a covering tile does not pass a waiting one that it overlaps in part, also with decodes that end in reverse order', async (t) => {
  const env = boot(t)
  const plugs = env.plugs()
  const a = env.tile({ x: 0 })
  const b = env.tile({ x: 96 }) // 96..160
  const c = env.tile({ x: 0, w: 128 }) // covers a, and b in part
  await env.finish(...plugs)
  assert.deepEqual(env.started().slice(8), [b, c])
  await env.finish(c)
  assert.deepEqual(env.drawn, plugs, 'c waits for b')
  await env.finish(b)
  assert.deepEqual(env.drawn, [...plugs, b, c])
  assert.ok(!env.started().includes(a))
  env.allClosed()
})

tdom('a tile whose decode has started is drawn before the newer one that covers it, also when the newer is decoded first', async (t) => {
  const env = boot(t)
  const a = env.tile({ x: 0 })
  const c = env.tile({ x: 0 })
  assert.deepEqual(env.started(), [a, c])
  await env.finish(c)
  assert.deepEqual(env.drawn, [])
  await env.finish(a)
  assert.deepEqual(env.drawn, [a, c])
  env.allClosed()
})

tdom('decodes that end in any order: drawn in the order of arrival, never more than 8 bitmaps, all closed', async (t) => {
  const env = boot(t)
  const ids = Array.from({ length: 30 }, (_, i) => env.tile({ x: i * 64 }))
  await env.finishAll({ reverse: true })
  assert.deepEqual(env.drawn, ids)
  assert.equal(env.peak, 8)
  env.allClosed()
})

for (const [how, spoil] of [['rejected', () => {}], ['thrown at once', (env, id) => env.throwing.add(id)]]) {
  tdom(`a tile that cannot be decoded (${how}) is skipped: its slot is free and nothing hangs`, async (t) => {
    const env = boot(t)
    spoil(env, env.serial + 1) // the first tile
    const a = env.tile({ x: 0 })
    const rest = Array.from({ length: 9 }, (_, i) => env.tile({ x: 64 + i * 64 }))
    await tick()
    if (how === 'rejected') await env.fail(a)
    await env.finishAll({ reverse: true })
    assert.deepEqual(env.drawn, rest)
    assert.equal(env.w.supportViewer.stats().tilesDrawn, 9)
    const s = watchSettled(env)
    await tick()
    assert.equal(s.done, true)
    env.advance(20000)
    isActive(env)
    env.allClosed()
  })
}

tdom('eight tiles that cannot be decoded free all eight slots', async (t) => {
  const env = boot(t)
  const plugs = env.plugs()
  const a = env.tile({ x: 0 })
  const b = env.tile({ x: 64 })
  for (const id of plugs) await env.fail(id)
  await env.finish(b, a)
  assert.deepEqual(env.drawn, [a, b])
})

tdom('settled() waits for everything undrawn, also for what arrives after the call, and not for what was skipped', async (t) => {
  const env = boot(t)
  const now = watchSettled(env)
  await tick()
  assert.equal(now.done, true, 'nothing to draw')
  const plugs = env.plugs()
  env.tile({ x: 0 })
  const s = watchSettled(env)
  const c = env.tile({ x: 0 })
  const d = env.tile({ x: 64 })
  await env.finish(...plugs)
  assert.equal(s.done, false)
  await env.finish(c)
  assert.equal(s.done, false)
  await env.finish(d)
  assert.equal(s.done, true)
})

// ---------------------------------------------------------------- the page: what became obsolete

for (const [sw, sh] of [[1280, 1080], [1920, 1200]]) {
  tdom(`a new screen size ${sw}x${sh}: nothing that was not drawn before is drawn, started or waiting`, async (t) => {
    const env = boot(t)
    const first = env.tile({ x: 0 })
    await env.finish(first)
    const plugs = env.plugs()
    env.tile({ y: 64 })
    env.tile({ y: 128 })
    await env.finish(plugs[2]) // decoded, its turn has not come
    const n = env.tile({ sw, sh })
    assert.deepEqual(env.started(), [first, ...plugs, n], 'the slot of the dropped bitmap is free at once')
    assert.deepEqual(env.canvas(), [1920, 1080], 'no blank canvas before there is something to draw')
    const s = watchSettled(env)
    await env.finish(n)
    assert.deepEqual(env.drawn, [first, n])
    assert.deepEqual(env.canvas(), [sw, sh])
    assert.equal(s.done, true, 'the dropped decodes are not waited for')
    await env.finishAll()
    assert.deepEqual(env.drawn, [first, n])
    assert.deepEqual(env.canvas(), [sw, sh])
    assert.ok(env.peak <= 8, `${env.peak} decodes and bitmaps at once`)
    env.allClosed()
  })
}

tdom('a new screen size while dropped decodes hold all slots: the new tile starts when one of them ends', async (t) => {
  const env = boot(t)
  const plugs = env.plugs()
  env.tile({ x: 0 })
  const n = env.tile({ sw: 1280, sh: 1024 })
  const m = env.tile({ x: 64, sw: 1280, sh: 1024 })
  assert.deepEqual(env.started(), plugs)
  await env.finish(plugs[5])
  assert.deepEqual(env.started(), [...plugs, n])
  await env.finishAll({ reverse: true })
  assert.deepEqual(env.drawn, [n, m])
  assert.deepEqual(env.canvas(), [1280, 1024])
  assert.ok(env.peak <= 8, `${env.peak} decodes and bitmaps at once`)
  env.allClosed()
})

tdom('a size that changes and changes back before anything is drawn leaves only the newest', async (t) => {
  const env = boot(t)
  const first = env.tile({ x: 0 })
  await env.finish(first)
  env.tile({ x: 64, sw: 1280, sh: 1024 })
  const n = env.tile({ x: 128 })
  await env.finishAll()
  assert.deepEqual(env.drawn, [first, n])
  assert.deepEqual(env.canvas(), [1920, 1080])
  env.allClosed()
})

tdom('another monitor: nothing of the old one is drawn, the new one is, and the late notice goes with what was dropped', async (t) => {
  const env = boot(t)
  const plugs = env.plugs()
  env.tile({ x: 0 })
  env.advance(5000)
  isLate(env)
  choose(env, 'monitor', '1')
  isActive(env)
  assert.deepEqual(env.configs(), [{ t: 'screen_config', monitor: 1, quality: 60 }])
  const n = env.tile({ x: 64, monitor: 1 })
  await env.finishAll()
  assert.deepEqual(env.drawn, [n])
  assert.deepEqual(env.started(), [...plugs, n])
  const s = watchSettled(env)
  await tick()
  assert.equal(s.done, true)
  env.allClosed()
})

tdom('a refused switch: what arrived of the other monitor is not drawn, the shown one is', async (t) => {
  const env = boot(t)
  choose(env, 'monitor', '1')
  const plugs = env.plugs({ monitor: 1 })
  env.tile({ x: 0, monitor: 1 })
  env.ws().push({ t: 'error', ref: 'screen_config', monitor: 0, reason: 'no_such_monitor' })
  const n = env.tile({ x: 64, monitor: 0 })
  await env.finishAll()
  assert.deepEqual(env.drawn, [n])
  assert.deepEqual(env.started(), [...plugs, n])
  env.allClosed()
})

tdom('a reconnect: what was left of the old connection is not drawn over the new picture, and nothing hangs', async (t) => {
  const env = boot(t)
  const plugs = env.plugs()
  env.tile({ x: 0 })
  env.advance(5000)
  isLate(env)
  reconnect(env)
  isActive(env)
  const n = env.tile({ x: 64, flags: KEY | END })
  await env.finishAll({ reverse: true })
  assert.deepEqual(env.drawn, [n])
  assert.deepEqual(env.started(), [...plugs, n])
  const s = watchSettled(env)
  await tick()
  assert.equal(s.done, true)
  env.advance(20000)
  isActive(env)
  env.allClosed()
})

tdom('a new session asked for after the end: the tiles of the old one are not drawn into it', async (t) => {
  const link = { link_secret: 'SECRET', link_reuse_s: 3600 }
  const env = boot(t, { attach: link })
  const plugs = env.plugs()
  env.tile({ x: 0 })
  env.ws().push({ t: 'state', state: 'ended', reason: 'client_abort' })
  env.$('reopenBtn').click()
  env.ws().open()
  env.ws().push({ t: 'link_ended', pc_name: 'BUH-PC' })
  env.ws().push({ ...ATTACHED, ...link, session_id: 's2' })
  env.ws().push({ t: 'state', state: 'active' })
  const n = env.tile({ x: 64 })
  await env.finishAll()
  assert.deepEqual(env.drawn, [n])
  assert.deepEqual(env.started(), [...plugs, n])
  env.allClosed()
})

tdom('a lost connection: the rest is drawn, and neither the start nor the end of lateness replaces that banner', async (t) => {
  for (const lateFirst of [true, false]) {
    const env = boot(t)
    const plugs = env.plugs()
    const a = env.tile({ x: 0 })
    if (lateFirst) env.advance(5000)
    env.ws().lose(1011)
    env.advance(6000)
    assert.equal(env.banner(), core.TEXTS.en.lost)
    await env.finishAll()
    assert.deepEqual(env.drawn, [...plugs, a])
    assert.equal(env.banner(), core.TEXTS.en.lost)
    assert.equal(env.level(), 'warn')
    env.allClosed()
  }
})

tdom('the end of the session: the rest is drawn, the banner of the end stays, nothing is sent', async (t) => {
  for (const lateFirst of [true, false]) {
    const env = boot(t)
    const plugs = env.plugs()
    const a = env.tile({ x: 0 })
    if (lateFirst) env.advance(5000)
    env.ws().push({ t: 'state', state: 'ended', reason: 'client_abort' })
    const ended = env.banner()
    assert.ok(ended.startsWith(core.TEXTS.en.ended))
    const sent = env.messages()
    env.advance(6000)
    assert.equal(env.banner(), ended)
    const s = watchSettled(env)
    await env.finishAll()
    assert.deepEqual(env.drawn, [...plugs, a])
    assert.equal(env.banner(), ended)
    assert.equal(env.level(), 'error')
    assert.equal(env.messages(), sent)
    assert.equal(s.done, true)
    env.allClosed()
  }
})

// ---------------------------------------------------------------- the page: the notice

for (const lang of ['en', 'ru']) {
  tdom(`${lang}: content over 5 s old is said by a timer, without any message, and unsaid when the page has caught up`, async (t) => {
    const env = boot(t, { lang })
    const sent = env.messages()
    env.plugs()
    env.tile({ x: 0 })
    env.advance(4900)
    isActive(env)
    env.advance(100)
    isLate(env)
    env.advance(30000)
    isLate(env)
    await env.finishAll()
    isActive(env)
    assert.equal(env.messages(), sent, 'nothing is told to the relay')
  })
}

tdom('a timer set for content that is drawn by then does not stop the notice for newer content', async (t) => {
  const env = boot(t)
  env.plugs()
  env.advance(3000)
  await env.finishAll()
  env.advance(1000)
  env.plugs()
  env.advance(1000) // 5 s after the first tiles, 1 s after these
  isActive(env)
  env.advance(3900)
  isActive(env)
  env.advance(100)
  isLate(env)
})

tdom('the next tile says it when the timer has not run', (t) => {
  const env = boot(t)
  env.plugs()
  env.clock += 6000
  env.tile({ x: 0 })
  isLate(env)
})

tdom('the next finished decode says it when the timer has not run', async (t) => {
  const env = boot(t)
  const plugs = env.plugs()
  env.clock += 6000
  await env.finish(plugs[0])
  isLate(env)
})

tdom('the notice stays while something is 1 s old, goes under 1 s, and can come again', async (t) => {
  const env = boot(t)
  const plugs = env.plugs()
  env.advance(4000)
  const b = env.tile({ x: 0 })
  env.advance(1)
  const c = env.tile({ x: 64 })
  env.advance(999)
  isLate(env)
  await env.finish(...plugs)
  isLate(env) // b is 1000 ms old
  await env.finish(b)
  isActive(env) // c is 999 ms old
  env.advance(4000)
  isActive(env)
  env.advance(1)
  isLate(env)
  await env.finish(c)
  isActive(env)
})

tdom('a tile that takes the turn of another is as old as the one it removed', async (t) => {
  const env = boot(t)
  const plugs = env.plugs()
  env.tile({ x: 0 })
  env.advance(2000)
  env.tile({ x: 0 })
  env.advance(2000)
  const last = env.tile({ x: 0 })
  await env.finish(...plugs) // only the last one of the area is undrawn, its decode under way
  env.advance(900)
  isActive(env)
  env.advance(100)
  isLate(env)
  await env.finish(last)
  isActive(env)
})

tdom('the oldest content counts, also when it waits behind a younger tile', async (t) => {
  const env = boot(t)
  const plugs = env.plugs()
  env.tile({ x: 0 })
  env.advance(3000)
  env.tile({ x: 96 }) // overlaps the next one, so it stays ahead of it
  env.tile({ x: 0, w: 128 }) // removes the tile of 3 s ago
  await env.finish(...plugs)
  env.advance(1900)
  isActive(env)
  env.advance(100)
  isLate(env)
})

for (const relayFirst of [true, false]) {
  for (const relayEndsFirst of [true, false]) {
    const order = `${relayFirst ? 'relay' : 'page'} first, ${relayEndsFirst ? 'relay' : 'page'} ends first`
    tdom(`the relay's picture_late and the page's lateness are two reasons (${order})`, async (t) => {
      const env = boot(t)
      env.plugs()
      if (relayFirst) env.ws().push(ON)
      env.advance(5000)
      if (!relayFirst) env.ws().push(ON)
      isLate(env)
      if (relayEndsFirst) env.ws().push(OFF)
      else await env.finishAll()
      isLate(env)
      if (relayEndsFirst) await env.finishAll()
      else env.ws().push(OFF)
      isActive(env)
    })
  }
}

tdom('a failure of the screen goes before the lateness of the page, whenever either starts or ends', async (t) => {
  const failed = core.TEXTS.en.screenErrorNow(core.TEXTS.en.screenCodes.capture + ' (capture/bitblt, ' + core.TEXTS.en.screenErrno(5) + ')')
  for (const errorFirst of [true, false]) {
    const env = boot(t)
    env.plugs()
    if (errorFirst) env.ws().push(FAILURE)
    env.advance(5000)
    if (!errorFirst) env.ws().push(FAILURE)
    assert.equal(env.banner(), failed)
    assert.equal(env.level(), 'warn')
    env.tile({ x: 0 }) // the failure is over, the page is still behind
    isLate(env)
    env.ws().push(FAILURE)
    await env.finishAll()
    assert.equal(env.banner(), failed, 'the end of the lateness leaves the failure')
  }
})

tdom('before the session is active its banner stays; the lateness is said when the session starts', (t) => {
  const env = boot(t, { state: 'pending_consent' })
  const waiting = env.banner()
  env.plugs()
  env.advance(6000)
  assert.equal(env.banner(), waiting)
  env.ws().push({ t: 'state', state: 'active' })
  isLate(env)
})

// ---------------------------------------------------------------- the page: 64 MiB of waiting tiles

tdom('64 MiB of waiting JPEG bytes: what waits is dropped and one full picture of the shown monitor is asked for', async (t) => {
  const env = boot(t)
  env.$('quality').value = '80'
  const plugs = env.plugs({ monitor: 1, bytes: MIB4 }) // their decodes have started: they do not count
  env.fill(15, { monitor: 1 })
  env.tile({ x: 960, monitor: 1, bytes: MIB4 - 1 }) // one byte short; the headers do not count
  assert.deepEqual(env.configs(), [])
  const after = env.tile({ x: 1024, monitor: 1 })
  assert.deepEqual(env.configs(), [{ t: 'screen_config', monitor: 1, quality: 80 }])
  const n = env.tile({ x: 0, monitor: 1 })
  const s = watchSettled(env)
  await env.finishAll()
  assert.deepEqual(env.drawn, [...plugs, n], 'the started ones and what came later, nothing that was dropped')
  assert.ok(!env.started().includes(after), 'the tile that reached the limit is dropped too')
  assert.equal(s.done, true)
  env.allClosed()
})

tdom('exactly 64 MiB is the limit', async (t) => {
  const env = boot(t)
  const plugs = env.plugs()
  env.fill(15)
  assert.deepEqual(env.configs(), [])
  env.tile({ x: 960, bytes: MIB4 })
  assert.equal(env.configs().length, 1)
  await env.finishAll()
  assert.deepEqual(env.drawn, plugs)
})

tdom('covered tiles and tiles whose decode starts give their bytes back', async (t) => {
  const env = boot(t)
  env.plugs()
  for (let i = 0; i < 40; i++) env.tile({ x: 0, bytes: MIB4 })
  await env.finishAll()
  assert.deepEqual(env.configs(), [], 'an area that changes all the time does not fill the queue')
  env.plugs()
  for (let i = 0; i < 40; i++) {
    env.tile({ x: (i % 20) * 64, bytes: MIB4 })
    await env.finish(env.pending()[0].id)
  }
  assert.deepEqual(env.configs(), [], 'a queue that moves does not fill up')
})

tdom('drops within 3 s of a request give one more request when the 3 s are over, without any message', (t) => {
  const env = boot(t)
  env.plugs()
  env.fill()
  assert.equal(env.configs().length, 1)
  env.advance(1000)
  env.fill()
  env.advance(500)
  env.fill()
  assert.equal(env.configs().length, 1)
  env.advance(1499)
  assert.equal(env.configs().length, 1)
  env.advance(1)
  assert.deepEqual(env.configs()[1], { t: 'screen_config', monitor: 0, quality: 60 })
  env.advance(30000)
  assert.equal(env.configs().length, 2)
})

tdom('a drop 3 s after the last request asks at once; after a drop the queue starts empty', async (t) => {
  const env = boot(t)
  env.plugs()
  env.fill()
  env.advance(3000)
  env.fill(15)
  assert.equal(env.configs().length, 1, '60 MiB after a drop are under the limit')
  env.tile({ x: 960, bytes: MIB4 })
  assert.equal(env.configs().length, 2)
  env.advance(30000)
  assert.equal(env.configs().length, 2)
})

tdom('a screen_config of the person goes at once, replaces a held request and starts the 3 s anew', (t) => {
  const env = boot(t)
  env.plugs()
  env.fill()
  env.advance(1000)
  env.fill() // held
  choose(env, 'quality', '40')
  assert.equal(env.configs().length, 2)
  env.advance(2500) // past the 3 s of the first request, and no request is owed
  assert.equal(env.configs().length, 2)
  env.fill()
  assert.equal(env.configs().length, 2, 'within 3 s of what the person sent')
  env.advance(499)
  assert.equal(env.configs().length, 2)
  env.advance(1)
  assert.deepEqual(env.configs()[2], { t: 'screen_config', monitor: 0, quality: 40 })
  env.advance(30000)
  assert.equal(env.configs().length, 3)
})

tdom('a reconnect forgets a held request', (t) => {
  const env = boot(t)
  env.plugs()
  env.fill()
  env.fill() // held
  reconnect(env)
  env.advance(30000)
  assert.equal(env.configs().length, 1)
})

tdom('after a drop the notice stays until the last tile of a full picture is drawn, which covers older waiting ones', async (t) => {
  const env = boot(t)
  const plugs = env.plugs()
  env.fill()
  env.advance(1000)
  await env.finishAll() // nothing waits, but the picture has holes
  env.advance(3900)
  isActive(env)
  env.advance(100)
  isLate(env)
  for (const flags of [0, KEY, END]) {
    await env.finish(env.tile({ x: 0, flags })) // not the end of a full picture
    isLate(env)
  }
  const busy = env.plugs()
  env.tile({ x: 64, y: 64 }) // waiting, inside the first strip
  const strip = (y, flags) => env.tile({ x: 0, y, w: 1920, h: 128, flags })
  const s1 = strip(0, KEY)
  const s2 = strip(128, KEY)
  const s3 = strip(256, KEY | END)
  await env.finish(...busy, s1, s2)
  isLate(env)
  await env.finish(s3)
  isActive(env)
  assert.deepEqual(env.drawn.slice(-3), [s1, s2, s3])
  assert.equal(env.decodes.length, plugs.length + 3 + busy.length + 3)
  env.advance(30000)
  isActive(env)
})

tdom('a full picture that arrives before the held request is sent does not end the notice', async (t) => {
  const env = boot(t)
  env.plugs()
  env.fill()
  env.advance(1000)
  env.fill() // the request for this drop is held
  await env.finishAll()
  await env.finish(env.tile({ flags: KEY | END }))
  env.advance(4000)
  assert.equal(env.configs().length, 2)
  isLate(env)
  await env.finish(env.tile({ flags: KEY | END }))
  isActive(env)
})

for (const [name, change] of [
  ['another monitor', (env) => choose(env, 'monitor', '1')],
  ['a reconnect', reconnect],
]) {
  tdom(`after a drop, ${name} ends the notice: what was dropped no longer counts`, async (t) => {
    const env = boot(t)
    env.plugs()
    env.fill()
    await env.finishAll()
    env.advance(5000)
    isLate(env)
    change(env)
    isActive(env)
    env.advance(30000)
    isActive(env)
  })
}

tdom('after a drop, a new screen size ends the notice', async (t) => {
  const env = boot(t)
  env.plugs()
  env.fill()
  env.advance(5000)
  isLate(env)
  const n = env.tile({ sw: 1280, sh: 1024 })
  isActive(env)
  await env.finishAll()
  assert.deepEqual(env.drawn, [n])
  env.advance(30000)
  isActive(env)
})
