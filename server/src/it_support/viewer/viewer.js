// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov
/* IT Support viewer. Plain JS, no build step, no inline code (the site CSP is script-src 'self').
 * Protocol: PROTOCOL.md §B (binary frames) and §D (viewer WS). The file doubles as a CommonJS module for its tests:
 * the pure helpers are exported, the DOM part starts only when the page has #screen. */
'use strict'
;(function (root) {
  // ---------------------------------------------------------------- core (pure)

  const T_TILE = 0x01
  const T_CHUNK = 0x02
  const TILE_HDR = 20
  const CHUNK_HDR = 28
  const CHUNK_MAX = 262144
  const FILE_MAX = 104857600

  /** SCREEN_TILE: 20-byte big-endian header, then JPEG bytes. null when the frame is not a tile. */
  function parseTile(buf) {
    if (!buf || buf.byteLength < TILE_HDR) return null
    const v = new DataView(buf)
    if (v.getUint8(0) !== T_TILE) return null
    const fl = v.getUint8(1)
    return {
      keyframe: (fl & 1) !== 0,
      eof: (fl & 2) !== 0,
      monitor: v.getUint8(2),
      seq: v.getUint32(4),
      x: v.getUint16(8),
      y: v.getUint16(10),
      w: v.getUint16(12),
      h: v.getUint16(14),
      screenW: v.getUint16(16),
      screenH: v.getUint16(18),
      jpeg: new Uint8Array(buf, TILE_HDR),
    }
  }

  function uuidToBytes(s) {
    const hex = String(s).replace(/-/g, '')
    if (!/^[0-9a-fA-F]{32}$/.test(hex)) throw new Error('bad uuid')
    const out = new Uint8Array(16)
    for (let i = 0; i < 16; i++) out[i] = parseInt(hex.substr(i * 2, 2), 16)
    return out
  }

  function bytesToUuid(b) {
    const h = Array.prototype.map.call(b, (x) => (x < 16 ? '0' : '') + x.toString(16)).join('')
    return h.slice(0, 8) + '-' + h.slice(8, 12) + '-' + h.slice(12, 16) + '-' + h.slice(16, 20) + '-' + h.slice(20)
  }

  function newTransferId(cryptoObj) {
    const c = cryptoObj || root.crypto
    if (c && typeof c.randomUUID === 'function') return c.randomUUID()
    const b = new Uint8Array(16)
    if (c && c.getRandomValues) c.getRandomValues(b)
    else for (let i = 0; i < 16; i++) b[i] = Math.floor(Math.random() * 256)
    b[6] = (b[6] & 0x0f) | 0x40
    b[8] = (b[8] & 0x3f) | 0x80
    return bytesToUuid(b)
  }

  /** CHUNK: 28-byte big-endian header (type, flags bit0=last, u16 0, 16B transfer id, u64 offset), then <= 262144 bytes. */
  function buildChunk(transferId, offset, last, data) {
    if (data.byteLength > CHUNK_MAX) throw new Error('chunk too large')
    const out = new Uint8Array(CHUNK_HDR + data.byteLength)
    const v = new DataView(out.buffer)
    v.setUint8(0, T_CHUNK)
    v.setUint8(1, last ? 1 : 0)
    out.set(uuidToBytes(transferId), 4)
    v.setUint32(20, Math.floor(offset / 4294967296))
    v.setUint32(24, offset >>> 0)
    out.set(data, CHUNK_HDR)
    return out
  }

  function parseChunkHeader(buf) {
    if (!buf || buf.byteLength < CHUNK_HDR) return null
    const v = new DataView(buf)
    if (v.getUint8(0) !== T_CHUNK) return null
    return {
      last: (v.getUint8(1) & 1) !== 0,
      transferId: bytesToUuid(new Uint8Array(buf, 4, 16)),
      offset: v.getUint32(20) * 4294967296 + v.getUint32(24),
      size: buf.byteLength - CHUNK_HDR,
    }
  }

  /** Puts tile `t` into `waiting` (draw order): the tiles it covers completely leave, and it takes the turn of the first of
   *  them, but never before a kept older tile it overlaps. Changes `waiting` and `t.since`; returns the tiles that left. */
  function placeTile(waiting, t) {
    const covered = []
    let at = -1
    let kept = 0
    for (let i = 0; i < waiting.length; i++) {
      const q = waiting[i]
      if (q.x >= t.x && q.y >= t.y && q.x + q.w <= t.x + t.w && q.y + q.h <= t.y + t.h) {
        if (at < 0) at = kept
        covered.push(q)
        t.since = Math.min(t.since, q.since)
        continue
      }
      waiting[kept++] = q
      if (at >= 0 && q.x < t.x + t.w && t.x < q.x + q.w && q.y < t.y + t.h && t.y < q.y + q.h) at = kept
    }
    waiting.length = kept
    if (at < 0) waiting.push(t)
    else waiting.splice(at, 0, t)
    return covered
  }

  // The page's own backlog: tiles that arrived and are not drawn yet.
  const PAGE_LATE_MS = 5000 // the picture is late when the oldest undrawn content is this old
  const PAGE_CAUGHT_UP_MS = 1000 // and no longer late when nothing undrawn is this old; the gap keeps the banner from flickering
  const MAX_WAITING_BYTES = 67108864 // JPEG bytes of the waiting tiles at which they are dropped and a full picture is asked for
  const FULL_PICTURE_MIN_MS = 3000 // at most one such request in this time

  /** Client point -> physical pixel of the monitor (the tile header's screen_w/screen_h), clamped to the screen. */
  function mapPoint(cx, cy, rect, sw, sh) {
    if (!rect || !rect.width || !rect.height || !sw || !sh) return { x: 0, y: 0 }
    const x = Math.round(((cx - rect.left) / rect.width) * sw)
    const y = Math.round(((cy - rect.top) / rect.height) * sh)
    return { x: Math.min(Math.max(x, 0), sw - 1), y: Math.min(Math.max(y, 0), sh - 1) }
  }

  /** Largest size with the remote screen's aspect that fits availW x availH (whole px, floor). No cap: a screen smaller
   *  than the stage is upscaled. Any zero / non-finite input gives 0x0 (nothing to fit yet). */
  function fitSize(availW, availH, sw, sh) {
    if (!(availW > 0 && availH > 0 && sw > 0 && sh > 0) || ![availW, availH, sw, sh].every(Number.isFinite)) return { w: 0, h: 0 }
    const k = Math.min(availW / sw, availH / sh)
    return { w: Math.floor(sw * k), h: Math.floor(sh * k) }
  }

  /** Keyboard event -> input events. A non-ASCII printable character travels as `text` (the remote layout would
   *  turn a physical key code into the wrong letter); everything else as a DOM `code` down/up. IME and virtual
   *  keyboards without a code go through the hidden input instead. */
  function keyToEvents(e, down) {
    if (e.isComposing || e.keyCode === 229) return []
    const k = e.key
    if (typeof k === 'string' && Array.from(k).length === 1 && k.charCodeAt(0) > 127 && !e.ctrlKey && !e.metaKey && !e.altKey) {
      return down ? [{ k: 'text', s: k }] : []
    }
    if (!e.code) return []
    return [{ k: 'key', code: e.code, down: !!down }]
  }

  function wheelDy(e) {
    const mult = e.deltaMode === 1 ? 40 : e.deltaMode === 2 ? 400 : 1
    return Math.round(e.deltaY * mult)
  }

  /** Coalesces input into one `input {ev}` frame per tick: consecutive moves collapse to the last, wheel deltas add up.
   *  Order of everything else is kept. */
  function InputBatcher(send, schedule, cancel) {
    let q = []
    let timer = null
    const self = {
      push(ev) {
        const last = q[q.length - 1]
        if (ev.k === 'move' && last && last.k === 'move') q[q.length - 1] = ev
        else if (ev.k === 'wheel' && last && last.k === 'wheel') last.dy += ev.dy
        else q.push(ev)
        if (q.length >= 64) self.flush()
        else if (timer === null) timer = schedule(self.flush, 16)
      },
      flush() {
        if (timer !== null) {
          cancel(timer)
          timer = null
        }
        if (!q.length) return
        const ev = q
        q = []
        send(ev)
      },
    }
    return self
  }

  /** Touch -> mouse: tap = left click, long press = right click, one-finger drag = left-button drag,
   *  two-finger drag = wheel. Coordinates come in as client pixels; `map` turns them into screen pixels. */
  function TouchGestures(o) {
    const slop = o.slop || 8
    const longMs = o.longPressMs || 500
    const pts = new Map() // id -> {sx, sy, x, y}
    let mode = 'idle' // idle | pending | drag | long | scroll
    let timer = null
    let lastAvgY = 0

    function clearTimer() {
      if (timer !== null) {
        o.clearTimer(timer)
        timer = null
      }
    }
    function click(p, b) {
      const m = o.map(p.x, p.y)
      o.emit({ k: 'move', x: m.x, y: m.y })
      o.emit({ k: 'down', b })
      o.emit({ k: 'up', b })
    }
    function avgY() {
      let s = 0
      pts.forEach((p) => (s += p.y))
      return s / pts.size
    }

    return {
      get mode() {
        return mode
      },
      down(id, x, y) {
        pts.set(id, { sx: x, sy: y, x, y })
        clearTimer()
        if (pts.size >= 2) {
          // a second finger cancels any one-finger action in flight
          if (mode === 'drag') o.emit({ k: 'up', b: 'left' })
          mode = 'scroll'
          lastAvgY = avgY()
          return
        }
        mode = 'pending'
        timer = o.setTimer(() => {
          timer = null
          if (mode !== 'pending') return
          mode = 'long'
          click(pts.get(id) || { x, y }, 'right')
        }, longMs)
      },
      move(id, x, y) {
        const p = pts.get(id)
        if (!p) return
        p.x = x
        p.y = y
        if (mode === 'scroll') {
          const a = avgY()
          const dy = Math.round(-(a - lastAvgY) * o.scaleY())
          lastAvgY = a
          if (dy) o.emit({ k: 'wheel', dy })
        } else if (mode === 'pending') {
          if (Math.hypot(x - p.sx, y - p.sy) > slop) {
            clearTimer()
            mode = 'drag'
            const s = o.map(p.sx, p.sy)
            o.emit({ k: 'move', x: s.x, y: s.y })
            o.emit({ k: 'down', b: 'left' })
            const m = o.map(p.x, p.y)
            o.emit({ k: 'move', x: m.x, y: m.y })
          }
        } else if (mode === 'drag') {
          const m = o.map(p.x, p.y)
          o.emit({ k: 'move', x: m.x, y: m.y })
        }
      },
      up(id) {
        const p = pts.get(id)
        pts.delete(id)
        clearTimer()
        if (!p) return
        if (mode === 'pending') click(p, 'left')
        else if (mode === 'drag') o.emit({ k: 'up', b: 'left' })
        // a lone finger left after a scroll does nothing until it lifts
        if (mode !== 'scroll' || pts.size < 2) mode = 'idle'
      },
      cancel() {
        clearTimer()
        if (mode === 'drag') o.emit({ k: 'up', b: 'left' })
        pts.clear()
        mode = 'idle'
      },
    }
  }

  // ---- SHA-256 (fallback for pages without crypto.subtle, e.g. a plain-http dev host)
  const K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be,
    0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa,
    0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85,
    0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3,
    0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f,
    0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ])

  function sha256Js(data) {
    const len = data.length
    const total = (((len + 9 + 63) >> 6) << 6)
    const buf = new Uint8Array(total)
    buf.set(data)
    buf[len] = 0x80
    const dv = new DataView(buf.buffer)
    dv.setUint32(total - 8, Math.floor((len * 8) / 4294967296))
    dv.setUint32(total - 4, (len * 8) >>> 0)
    const H = new Uint32Array([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19])
    const W = new Uint32Array(64)
    const rotr = (x, n) => (x >>> n) | (x << (32 - n))
    for (let off = 0; off < total; off += 64) {
      for (let i = 0; i < 16; i++) W[i] = dv.getUint32(off + i * 4)
      for (let i = 16; i < 64; i++) {
        const s0 = rotr(W[i - 15], 7) ^ rotr(W[i - 15], 18) ^ (W[i - 15] >>> 3)
        const s1 = rotr(W[i - 2], 17) ^ rotr(W[i - 2], 19) ^ (W[i - 2] >>> 10)
        W[i] = (W[i - 16] + s0 + W[i - 7] + s1) >>> 0
      }
      let a = H[0], b = H[1], c = H[2], d = H[3], e = H[4], f = H[5], g = H[6], h = H[7]
      for (let i = 0; i < 64; i++) {
        const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)
        const ch = (e & f) ^ (~e & g)
        const t1 = (h + S1 + ch + K[i] + W[i]) >>> 0
        const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)
        const mj = (a & b) ^ (a & c) ^ (b & c)
        const t2 = (S0 + mj) >>> 0
        h = g; g = f; f = e; e = (d + t1) >>> 0; d = c; c = b; b = a; a = (t1 + t2) >>> 0
      }
      H[0] = (H[0] + a) >>> 0; H[1] = (H[1] + b) >>> 0; H[2] = (H[2] + c) >>> 0; H[3] = (H[3] + d) >>> 0
      H[4] = (H[4] + e) >>> 0; H[5] = (H[5] + f) >>> 0; H[6] = (H[6] + g) >>> 0; H[7] = (H[7] + h) >>> 0
    }
    return Array.from(H, (x) => ('00000000' + x.toString(16)).slice(-8)).join('')
  }

  async function sha256Hex(bytes, subtle) {
    const sub = subtle === undefined ? root.crypto && root.crypto.subtle : subtle
    if (sub && typeof sub.digest === 'function') {
      const d = new Uint8Array(await sub.digest('SHA-256', bytes))
      return Array.from(d, (x) => (x < 16 ? '0' : '') + x.toString(16)).join('')
    }
    return sha256Js(bytes)
  }

  /** `/t/1001/support/view/` -> `/t/1001/support`; `/view` -> ``. The viewer is served under whatever prefix the edge strips. */
  function basePrefix(pathname) {
    return String(pathname).replace(/\/view(?:\/index\.html)?\/?$/, '').replace(/\/+$/, '')
  }

  function wsUrl(loc) {
    return (loc.protocol === 'https:' ? 'wss:' : 'ws:') + '//' + loc.host + basePrefix(loc.pathname) + '/viewer/ws'
  }

  function ticketFromHash(hash) {
    try {
      return new URLSearchParams(String(hash || '').replace(/^#/, '')).get('k') || ''
    } catch (_) {
      return ''
    }
  }

  function safeName(name) {
    const n = String(name || '').split(/[\\/]/).pop().replace(/[\x00-\x1f]/g, '').trim()
    return n || 'file'
  }

  // Reusable viewer links (PROTOCOL.md "Reusable viewer links"): the browser secret of a link lives in localStorage, per ticket.
  const LINK_PREFIX = 'it-support-link:'
  const LINK_MAX_AGE_MS = 2 * 24 * 3600 * 1000
  const linkStoreKey = (ticket) => LINK_PREFIX + ticket

  function readLinkSecret(storage, ticket) {
    try {
      const o = JSON.parse(storage.getItem(linkStoreKey(ticket)) || 'null')
      return o && typeof o.s === 'string' ? o.s : ''
    } catch (_) {
      return ''
    }
  }

  function writeLinkSecret(storage, ticket, secret, nowMs) {
    try {
      storage.setItem(linkStoreKey(ticket), JSON.stringify({ s: secret, at: nowMs }))
    } catch (_) {}
  }

  function dropLinkSecret(storage, ticket) {
    try {
      storage.removeItem(linkStoreKey(ticket))
    } catch (_) {}
  }

  /** Forget secrets of links not used for two days (and unparsable ones); other keys are never touched. */
  function pruneLinkSecrets(storage, nowMs, maxAgeMs = LINK_MAX_AGE_MS) {
    try {
      const keys = []
      for (let i = 0; i < storage.length; i++) {
        const k = storage.key(i)
        if (k && k.startsWith(LINK_PREFIX)) keys.push(k)
      }
      keys.forEach((k) => {
        let keep = false
        try {
          const o = JSON.parse(storage.getItem(k) || 'null')
          keep = !!o && typeof o.s === 'string' && typeof o.at === 'number' && nowMs - o.at <= maxAgeMs
        } catch (_) {}
        if (!keep) storage.removeItem(k)
      })
    } catch (_) {}
  }

  /** The first frame of a socket: the link secret wins (it names the link's own place), then the resume token. `again` marks a
   * connection the page makes by itself. */
  function firstFrame(ticket, secret, resumeToken, again) {
    const frame = ticket && secret ? { t: 'attach', ticket, link_secret: secret }
      : resumeToken ? { t: 'resume', resume_token: resumeToken }
        : { t: 'attach', ticket }
    if (again) frame.reconnect = true
    return frame
  }

  // ---- reconnect
  const SHORT_ATTACH_MS = 30000 // a connection attached for less than this, then closed with 1011 or 1013, is a short one
  const MAX_SHORT_ATTACHES = 5 // short connections in a row after which the page stops reconnecting
  /** The pause before the n-th reconnect in a row (n from 1): 1, 2, 4, 8, 10, 10... s. */
  const retryDelay = (n) => Math.min(1000 * Math.pow(2, n - 1), 10000)

  // ---- UI texts
  const LANG_KEY = 'it-support-viewer-lang'

  /** The stored choice wins, else the browser language: Russian for "ru", "ru-*", "ru_*", English for anything else. */
  function selectLang(stored, browserLang) {
    if (stored === 'en' || stored === 'ru') return stored
    return /^ru(?:$|[-_])/i.test(String(browserLang || '').trim()) ? 'ru' : 'en'
  }

  // Ctrl+Alt+Del failure (R->V error sas_failed {detail}); detail is the daemon's text: `policy: ...`, `not the console session`, `unsupported`
  const sasCause = (detail) => {
    const d = String(detail || '')
    return d.startsWith('policy') ? 'policy' : d.startsWith('not the console') ? 'console' : d === 'unsupported' ? 'unsupported' : 'other'
  }

  const TEXTS = {
    en: {
      title: 'Support session',
      participantsAria: 'Connected operators',
      menu: 'Menu',
      menuAria: 'Session controls',
      screenLabel: 'Screen',
      qualityLabel: 'Quality',
      qualityLow: 'Low',
      qualityMedium: 'Medium',
      qualityHigh: 'High',
      langLabel: 'Language',
      keyboard: 'Keyboard',
      clipboard: 'Clipboard',
      sendFile: 'Send file',
      downloadFile: 'Download file',
      clipPlaceholder: 'Text for the PC clipboard, or text received from the PC',
      clipSend: 'Send to PC',
      clipFetch: 'Get from PC',
      downloadPlaceholder: 'Path on the PC, for example C:\\Users\\Public\\log.txt',
      download: 'Download',
      uploadAria: 'Sending a file',
      destPlaceholder: "Folder on the PC (by default the user's Desktop)",
      screenAria: 'Remote PC screen',
      dropHint: 'Drop the file to send it to the PC',
      focusHint: 'Click the screen to control it with the keyboard',
      transfersAria: 'File transfers',
      connecting: 'Connecting…',
      pending: 'Waiting for the user on the PC to allow the session…',
      active: 'Session is active',
      pictureLate: 'The picture is late: the PC may already show something else.',
      ended: 'Session ended',
      lost: 'Connection lost. Reconnecting…',
      unstable: 'The connection keeps breaking, so this page has stopped reconnecting. Reload the page or open the link again.',
      noTicket: 'The link has no access key. Ask the agent for a new link.',
      badTicket: 'The link is invalid or has expired (it must first be opened within 10 minutes). Ask the agent for a new one.',
      linkOtherBrowser: 'This link is already open in another browser. It can be reopened only in the browser that first opened it. Ask the agent for a new link.',
      linkIp: 'The link can be reopened only from the IP address that first opened it, and your address has changed. Ask the agent for a new link.',
      linkExpired: (s) => 'The time to reopen the link has run out (it works for ' + Math.round((s || 3600) / 60) + ' min after the last disconnect). Ask the agent for a new one.',
      linkGone: 'The link no longer works (it has expired or the server was restarted). Ask the agent for a new one.',
      linkClosed: 'The link was closed. Ask the agent for a new one.',
      linkTooOld: (s) => 'The link has expired (it works for ' + Math.round((s || 86400) / 3600) + ' hours after it was first opened). Ask the agent for a new one.',
      linkIdle: 'The page has been waiting for a long time. Reload it to request a new session.',
      linkCheckFailed: 'The server could not check the link. Try again later.',
      linkEnded: (pc, why) => 'The session on PC ' + pc + ' has ended' + (why ? ': ' + why : '') + '. You can request a new session: the PC user will have to allow the connection.',
      placeLeft: (why) => 'Your connection has ended' + (why ? ': ' + why : '') + '. The session goes on for the other participants.',
      reopening: 'New session requested. Waiting for the user on the PC to allow it…',
      reopenBtn: 'Request a new session',
      reopenAgain: 'Connect again',
      reopenRetry: 'Request again',
      reopenFailed: (why) => 'Could not request a new session: ' + why,
      reopenErrors: {
        pc_offline: 'The PC is offline now. A new session cannot be requested, try again later.',
        session_ended: 'The session on the PC ended before the user answered.',
        denied: 'The user on the PC denied the connection.',
        timeout: 'The user on the PC did not answer in time.',
        no_user: 'Nobody is signed in on the PC.',
        busy: 'The PC is busy: a session is running and there is no free place.',
        helper_failed: 'The helper on the PC did not start.',
        helper_blocked: 'The helper on the PC did not start.',
        journal_unavailable: 'The server cannot record the session, so the connection was refused.',
        recorder_unavailable: 'The server cannot record the session, so the connection was refused.',
        disk_full: 'The server cannot record the session, so the connection was refused.',
        rate_limited: 'Wait a few seconds before the next request.',
        pc_gone: 'The PC was removed or this was one-time support: a new session is not possible through this link.',
        operator_revoked: "The operator's access was revoked: the link no longer works.",
      },
      reasons: {
        client_abort: 'the user aborted the session on the PC',
        consent_required: "the PC requires its user's consent to connect (set by the PC administrator)",
        helper_lost: 'lost contact with the helper on the PC',
        user_logoff: 'the user signed out',
        service_stop: 'the service on the PC was stopped',
        pc_other: 'the PC ended the session for another reason',
        denied: 'the user denied access',
        timeout: 'the waiting time ran out',
        idle: 'no activity for 30 minutes',
        max_duration: 'the 8-hour limit was reached',
        operator_close: 'the operator closed the session',
        closed: 'the session was closed',
        relay_restart: 'the server was restarted',
        no_screen_stream: 'no screen image came from the PC',
        nobody_logged_in: 'nobody is signed in on the PC, so there is no one to allow the session',
        screen_too_large: "the PC's screen is larger than the server can record",
        relay_busy: 'the server has no room to record this screen now',
        recording_limit: 'the recording reached its size limit',
        recorder_failed: 'the server could not go on recording',
        access_revoked: 'access was revoked',
        operator_revoked: "the operator's access was revoked",
        viewer_gone: 'the viewer page was closed or lost its connection',
        unclaimed: 'nobody used the session after it was allowed',
      },
      pcAsked: 'The PC user is being asked about another operator. Your mouse and keyboard do nothing until they answer.',
      screenErrorNow: (why) => 'No screen image from the PC: ' + why + '. The PC keeps trying.',
      noPicture: {
        reported: (why) => 'no screen image came from the PC: ' + why,
        none_reported: 'no screen image came from the PC, and the PC reported no failure',
        agent_too_old: 'no screen image came from the PC; the program on the PC cannot report the cause, update it',
      },
      screenCodes: {
        monitors: 'Windows does not list the screen to show',
        desktop: 'the program on the PC has no access to the current Windows desktop',
        capture: 'Windows did not let the program copy the screen',
        encode: 'the picture could not be encoded',
        other: 'error on the PC',
      },
      screenErrno: (n) => 'Windows error ' + n,
      monitorRefused: (why) => 'The screen was not switched: ' + why,
      noConnect: 'Cannot connect to the server.',
      rateLimited: 'Too many connection attempts. Wait a minute.',
      journalFailed: 'The server could not write the session journal, so the connection was refused. Ask the agent for a new link.',
      rejected: (reason) => 'Connection refused: ' + reason,
      errorLine: (reason) => 'Error: ' + (reason || 'unknown'),
      kindAi: 'AI on behalf of the operator',
      operator: (name) => 'operator: ' + name,
      endArm: 'Really end?',
      end: 'End',
      leaveArm: 'Really leave?',
      leave: 'Leave',
      participants: 'in the session',
      you: 'you',
      ai: 'AI',
      monitor: (n) => 'Screen ' + n,
      primary: 'primary',
      tooBig: 'the file is larger than 100 MB',
      noPcReply: 'no reply from the PC',
      screenLogon: 'Windows sign-in screen',
      screenLocked: 'Screen is locked',
      screenDesktop: (login) => 'Desktop: ' + login,
      sasFailed: (detail) => 'Could not send Ctrl+Alt+Del: ' + {
        policy: 'the PC policy does not allow it (SoftwareSASGeneration)',
        console: 'the session is not on the PC console',
        unsupported: 'the service on the PC does not support it',
        other: 'error on the PC',
      }[sasCause(detail)],
      clipEmpty: 'The clipboard is empty: type the text in the field',
      clipTooBig: 'Clipboard: the text is larger than 1 MB',
      clipSent: (n) => 'Text sent to the PC clipboard (' + n + ' chars)',
      clipCopied: (n) => 'PC clipboard copied to your clipboard (' + n + ' chars)',
      clipReceived: 'PC clipboard received: copy the text from the field by hand',
      fileError: 'error',
      delivered: 'delivered to the PC',
      preparing: 'preparing…',
      notActive: 'the session is not active',
      connectionLost: 'connection lost',
      sentToServer: 'sent to the server',
      noServer: 'No connection to the server',
      fileRequest: (path) => 'Requesting file: ' + path,
      downloading: 'downloading…',
      downloaded: (n) => 'downloaded (' + n + ' bytes)',
      downloadError: 'download failed',
      downloadNotLocal: "Only files on the PC's own drives can be downloaded. Copy the file to the PC, then download it.",
    },
    ru: {
      title: 'Сеанс поддержки',
      participantsAria: 'Подключённые операторы',
      menu: 'Меню',
      menuAria: 'Управление сеансом',
      screenLabel: 'Экран',
      qualityLabel: 'Качество',
      qualityLow: 'Низкое',
      qualityMedium: 'Среднее',
      qualityHigh: 'Высокое',
      langLabel: 'Язык',
      keyboard: 'Клавиатура',
      clipboard: 'Буфер обмена',
      sendFile: 'Отправить файл',
      downloadFile: 'Скачать файл',
      clipPlaceholder: 'Текст для буфера обмена ПК или полученный с ПК',
      clipSend: 'Отправить на ПК',
      clipFetch: 'Получить с ПК',
      downloadPlaceholder: 'Путь на ПК, например C:\\Users\\Public\\log.txt',
      download: 'Скачать',
      uploadAria: 'Отправка файла',
      destPlaceholder: 'Папка на ПК (по умолчанию Рабочий стол пользователя)',
      screenAria: 'Экран удалённого ПК',
      dropHint: 'Отпустите файл, чтобы отправить его на ПК',
      focusHint: 'Нажмите на экран, чтобы управлять клавиатурой',
      transfersAria: 'Передача файлов',
      connecting: 'Подключение…',
      pending: 'Ожидание разрешения пользователя на ПК…',
      active: 'Сеанс активен',
      pictureLate: 'Изображение отстаёт: на экране ПК уже может быть другое.',
      ended: 'Сеанс завершён',
      lost: 'Связь потеряна. Переподключение…',
      unstable: 'Соединение постоянно обрывается, поэтому страница больше не переподключается. Обновите страницу или откройте ссылку ещё раз.',
      noTicket: 'В ссылке нет ключа доступа. Запросите новую ссылку у агента.',
      badTicket: 'Ссылка недействительна или устарела (впервые её нужно открыть в течение 10 минут). Запросите новую у агента.',
      linkOtherBrowser: 'Эта ссылка уже открыта в другом браузере. Повторно её можно открыть только в том браузере, где её открыли впервые. Запросите новую ссылку у агента.',
      linkIp: 'Повторно открыть ссылку можно только с того же IP-адреса, с которого её открыли впервые, а ваш адрес изменился. Запросите новую ссылку у агента.',
      linkExpired: (s) => 'Срок повторного открытия ссылки истёк (она действует ' + Math.round((s || 3600) / 60) + ' мин после последнего отключения). Запросите новую у агента.',
      linkGone: 'Ссылка больше не действует (истёк срок или сервер перезапускался). Запросите новую у агента.',
      linkClosed: 'Ссылка закрыта. Запросите новую у агента.',
      linkTooOld: (s) => 'Срок действия ссылки истёк (она действует ' + Math.round((s || 86400) / 3600) + ' ч с первого открытия). Запросите новую у агента.',
      linkIdle: 'Страница долго ждала. Обновите её, чтобы запросить новый сеанс.',
      linkCheckFailed: 'Сервер не смог проверить ссылку. Попробуйте позже.',
      linkEnded: (pc, why) => 'Сеанс на ПК ' + pc + ' завершён' + (why ? ': ' + why : '') + '. Можно запросить новый сеанс: пользователь ПК должен будет подтвердить подключение.',
      placeLeft: (why) => 'Ваше подключение завершено' + (why ? ': ' + why : '') + '. Сеанс продолжается для других участников.',
      reopening: 'Запрошен новый сеанс. Ожидание подтверждения пользователя на ПК…',
      reopenBtn: 'Запросить новый сеанс',
      reopenAgain: 'Подключиться снова',
      reopenRetry: 'Повторить запрос',
      reopenFailed: (why) => 'Не удалось запросить новый сеанс: ' + why,
      reopenErrors: {
        pc_offline: 'ПК сейчас не в сети. Новый сеанс запросить нельзя, попробуйте позже.',
        session_ended: 'Сеанс на ПК завершился до ответа пользователя.',
        denied: 'Пользователь на ПК отклонил подключение.',
        timeout: 'Пользователь на ПК не ответил вовремя.',
        no_user: 'На ПК никто не вошёл в систему.',
        busy: 'ПК занят: идёт сеанс, свободного места нет.',
        helper_failed: 'Помощник на ПК не запустился.',
        helper_blocked: 'Помощник на ПК не запустился.',
        journal_unavailable: 'Сервер не может записать сеанс, подключение отклонено.',
        recorder_unavailable: 'Сервер не может записать сеанс, подключение отклонено.',
        disk_full: 'Сервер не может записать сеанс, подключение отклонено.',
        rate_limited: 'Подождите несколько секунд перед новым запросом.',
        pc_gone: 'ПК удалён или это была разовая поддержка: по этой ссылке новый сеанс невозможен.',
        operator_revoked: 'Доступ оператора отозван: ссылка больше не действует.',
      },
      reasons: {
        client_abort: 'пользователь прервал сеанс на ПК',
        consent_required: 'ПК требует согласия пользователя на подключение (настройка администратора ПК)',
        helper_lost: 'потеряна связь с помощником на ПК',
        user_logoff: 'пользователь вышел из системы',
        service_stop: 'служба на ПК остановлена',
        pc_other: 'ПК завершил сеанс по другой причине',
        denied: 'пользователь отказал в доступе',
        timeout: 'время ожидания истекло',
        idle: 'нет активности 30 минут',
        max_duration: 'достигнут лимит 8 часов',
        operator_close: 'сеанс закрыт оператором',
        closed: 'сеанс закрыт',
        relay_restart: 'сервер перезапущен',
        no_screen_stream: 'с ПК не пришло изображение экрана',
        nobody_logged_in: 'на ПК никто не вошёл в систему, подтвердить сеанс некому',
        screen_too_large: 'экран ПК больше, чем сервер может записать',
        relay_busy: 'на сервере сейчас не хватает места для записи этого экрана',
        recording_limit: 'запись сеанса достигла предельного размера',
        recorder_failed: 'сервер не смог продолжить запись',
        access_revoked: 'доступ отозван',
        operator_revoked: 'доступ оператора отозван',
        viewer_gone: 'страница просмотра закрыта или потеряла связь',
        unclaimed: 'после разрешения сеансом никто не воспользовался',
      },
      pcAsked: 'Пользователя ПК спрашивают о подключении ещё одного оператора. До его ответа ваши мышь и клавиатура не действуют.',
      screenErrorNow: (why) => 'С ПК нет изображения экрана: ' + why + '. ПК продолжает попытки.',
      noPicture: {
        reported: (why) => 'с ПК не пришло изображение экрана: ' + why,
        none_reported: 'с ПК не пришло изображение экрана, и ПК не сообщил об ошибке',
        agent_too_old: 'с ПК не пришло изображение экрана; программа на ПК не умеет сообщать причину, обновите её',
      },
      screenCodes: {
        monitors: 'Windows не показывает нужный экран в списке',
        desktop: 'у программы на ПК нет доступа к текущему рабочему столу Windows',
        capture: 'Windows не дала программе скопировать экран',
        encode: 'не удалось сжать изображение',
        other: 'ошибка на ПК',
      },
      screenErrno: (n) => 'ошибка Windows ' + n,
      monitorRefused: (why) => 'Экран не переключён: ' + why,
      noConnect: 'Не удаётся подключиться к серверу.',
      rateLimited: 'Слишком много попыток подключения. Подождите минуту.',
      journalFailed: 'Сервер не смог записать журнал сеанса, подключение отклонено. Запросите новую ссылку у агента.',
      rejected: (reason) => 'Подключение отклонено: ' + reason,
      errorLine: (reason) => 'Ошибка: ' + (reason || 'неизвестная'),
      kindAi: 'ИИ от имени оператора',
      operator: (name) => 'оператор: ' + name,
      endArm: 'Точно завершить?',
      end: 'Завершить',
      leaveArm: 'Точно выйти?',
      leave: 'Выйти',
      participants: 'на сеансе',
      you: 'вы',
      ai: 'ИИ',
      monitor: (n) => 'Экран ' + n,
      primary: 'основной',
      tooBig: 'файл больше 100 МБ',
      noPcReply: 'нет ответа от ПК',
      screenLogon: 'Экран входа Windows',
      screenLocked: 'Экран заблокирован',
      screenDesktop: (login) => 'Рабочий стол: ' + login,
      sasFailed: (detail) => 'Не удалось отправить Ctrl+Alt+Del: ' + {
        policy: 'политика ПК запрещает (SoftwareSASGeneration)',
        console: 'сеанс не на консоли ПК',
        unsupported: 'служба на ПК это не поддерживает',
        other: 'ошибка на ПК',
      }[sasCause(detail)],
      clipEmpty: 'Буфер пуст: введите текст в поле',
      clipTooBig: 'Буфер: текст больше 1 МБ',
      clipSent: (n) => 'Текст отправлен в буфер обмена ПК (' + n + ' симв.)',
      clipCopied: (n) => 'Буфер ПК скопирован в ваш буфер (' + n + ' симв.)',
      clipReceived: 'Буфер ПК получен: скопируйте текст из поля вручную',
      fileError: 'ошибка',
      delivered: 'доставлен на ПК',
      preparing: 'подготовка…',
      notActive: 'сеанс не активен',
      connectionLost: 'связь потеряна',
      sentToServer: 'отправлено на сервер',
      noServer: 'Нет связи с сервером',
      fileRequest: (path) => 'Запрос файла: ' + path,
      downloading: 'скачивание…',
      downloaded: (n) => 'скачан (' + n + ' байт)',
      downloadError: 'ошибка скачивания',
      downloadNotLocal: 'Скачать можно только файлы с дисков самого ПК. Скопируйте файл на ПК, затем скачайте его.',
    },
  }

  const core = {
    LANG_KEY, selectLang, TEXTS,
    SHORT_ATTACH_MS, MAX_SHORT_ATTACHES, retryDelay,
    linkStoreKey, readLinkSecret, writeLinkSecret, dropLinkSecret, pruneLinkSecrets, firstFrame,
    T_TILE, T_CHUNK, TILE_HDR, CHUNK_HDR, CHUNK_MAX, FILE_MAX,
    placeTile, PAGE_LATE_MS, PAGE_CAUGHT_UP_MS, MAX_WAITING_BYTES, FULL_PICTURE_MIN_MS,
    parseTile, parseChunkHeader, buildChunk, uuidToBytes, bytesToUuid, newTransferId,
    mapPoint, fitSize, keyToEvents, wheelDy, InputBatcher, TouchGestures,
    sha256Js, sha256Hex, basePrefix, wsUrl, ticketFromHash, safeName,
  }

  // ---------------------------------------------------------------- app (DOM)

  function start(win) {
    const doc = win.document
    const $ = (id) => doc.getElementById(id)
    const canvas = $('screen')
    if (!canvas) return null
    const ctx = canvas.getContext ? canvas.getContext('2d') : null
    const WS = win.WebSocket
    const base = basePrefix(win.location.pathname)
    const ticket = ticketFromHash(win.location.hash)
    const skey = 'it-support-resume:' + ticket

    const linkStore = {
      get() {
        try { return readLinkSecret(win.localStorage, ticket) } catch (_) { return '' }
      },
      set(v) {
        try { writeLinkSecret(win.localStorage, ticket, v, Date.now()) } catch (_) {}
      },
      drop() {
        try { dropLinkSecret(win.localStorage, ticket) } catch (_) {}
      },
    }
    try { pruneLinkSecrets(win.localStorage, Date.now()) } catch (_) {}

    const store = {
      get() {
        try {
          return win.sessionStorage.getItem(skey) || ''
        } catch (_) {
          return ''
        }
      },
      set(v) {
        try {
          if (v) win.sessionStorage.setItem(skey, v)
          else win.sessionStorage.removeItem(skey)
        } catch (_) {}
      },
    }

    let lang = 'en'
    try {
      const nav = win.navigator
      lang = selectLang(null, nav.language || (nav.languages && nav.languages[0]))
      lang = selectLang(win.localStorage.getItem(LANG_KEY), lang)
    } catch (_) {}
    let T = TEXTS[lang]
    // What is on screen is kept as data, so that a language switch can render it again.
    let bannerText = () => T.connecting
    let reopenKey = 'reopenBtn'
    let armedKey = 'endArm'
    let pcName = ''
    let operator = ''
    let screen = ''
    let screenLogin = ''
    let screenErr = null // why the PC sends no picture now: {code, step, errno} of the relay's `screen_error`
    let pictureLate = false // the picture waits on the PC, of the relay's `picture_late`
    let pageLate = false // it waits in this page: a reason of its own, neither ends the other
    let pcPrompt = false // the PC asks its user about another operator, of the relay's `pc_prompt`
    let monitorList = []

    let ws = null
    let attached = false
    let liveSock = null // the socket that got `attached`: anything but the login messages goes out only there
    // Operators connected to the session (up to 3, all see the screen and all can drive): [{pid, name, kind}], and which one is this tab.
    let participants = []
    let myPid = ''
    let ended = false
    let fatal = false
    let state = 'connecting'
    let resumeToken = store.get()
    let monitor = 0
    let expectedMonitor = null
    let sw = canvas.width
    let sh = canvas.height
    let attempts = 0
    let attachedAt = 0 // when the current connection got `attached`
    let shortRuns = 0 // short connections in a row
    let again = false // the page connects by itself: after the first attach, until the person asks for a new session
    let everAttached = false // a refusal then means that the session has ended, not that the link is invalid
    let retryTimer = null
    let sentSecret = false // the current socket's first frame carried a link secret
    let linkReuse = false // the relay said this link can be reopened (and this browser holds its secret)
    let awaitingReopen = false // the socket sits in link_ended and waits for our {t:'reopen'}
    let wantReopen = false // the user pressed the button: send reopen as soon as the relay says link_ended
    let resumeOnly = false // the link refused this IP while the place is live: reconnect through the (IP-free) resume token
    let resumeFallback = false
    let waitSecret = false // two-tab race: another tab of this browser is first-opening the link, wait for its secret
    let lastSession = ''
    let tilesDrawn = 0
    const held = new Set()
    const buttons = new Set()

    const el = {
      banner: $('banner'), pcName: $('pcName'), who: $('who'), participants: $('participants'), kind: $('kindBadge'), screenBadge: $('screenBadge'), sasBtn: $('sasBtn'), monitor: $('monitor'), quality: $('quality'),
      kbdBtn: $('kbdBtn'), clipToggle: $('clipToggle'), clipPanel: $('clipPanel'), clipText: $('clipText'), clipSend: $('clipSend'),
      clipFetch: $('clipFetch'), uploadBtn: $('uploadBtn'), uploadPanel: $('uploadPanel'), destDir: $('destDir'), fileInput: $('fileInput'),
      downloadToggle: $('downloadToggle'), downloadPanel: $('downloadPanel'), downloadPath: $('downloadPath'), downloadGo: $('downloadGo'),
      reopenBtn: $('reopenBtn'), endBtn: $('endBtn'), endLbl: $('endBtn').querySelector('.lbl'), cursor: $('remoteCursor'), wrap: $('screenWrap'), stage: $('stage'), dropHint: $('dropHint'), focusHint: $('focusHint'),
      kbd: $('kbd'), transfers: $('transfers'),
      menuBtn: $('menuBtn'), menu: $('menu'), menuWrap: $('tools'),
      lang: $('lang'),
    }
    const controls = [el.monitor, el.quality, el.kbdBtn, el.sasBtn, el.clipToggle, el.uploadBtn, el.downloadToggle, el.endBtn]

    function showReopen(key) {
      if (!el.reopenBtn) return
      reopenKey = key
      el.reopenBtn.textContent = T[reopenKey]
      el.reopenBtn.classList.remove('hidden')
    }
    function hideReopen() {
      if (el.reopenBtn) el.reopenBtn.classList.add('hidden')
    }
    function banner(text, level) {
      bannerText = text
      el.banner.textContent = bannerText()
      el.banner.setAttribute('data-level', level || '')
    }
    function setEnabled(on) {
      controls.forEach((c) => (c.disabled = !on))
      if (!on) {
        el.clipPanel.classList.add('hidden')
        el.uploadPanel.classList.add('hidden')
        el.downloadPanel.classList.add('hidden')
      }
      el.focusHint.classList.toggle('hidden', !on || doc.activeElement === canvas)
    }
    // -------- dropdown menu holding the tools row; closes on outside click, Esc and on picking a panel/action
    const menuOpen = () => !el.menu.classList.contains('hidden')
    function setMenu(open) {
      el.menu.classList.toggle('hidden', !open)
      el.menuBtn.setAttribute('aria-expanded', open ? 'true' : 'false')
    }
    el.menuBtn.addEventListener('click', () => setMenu(!menuOpen()))
    doc.addEventListener('mousedown', (e) => {
      if (menuOpen() && !el.menuWrap.contains(e.target)) setMenu(false)
    })
    doc.addEventListener('touchstart', (e) => {
      if (menuOpen() && !el.menuWrap.contains(e.target)) setMenu(false)
    }, { passive: true })
    doc.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && menuOpen()) {
        setMenu(false)
        el.menuBtn.focus()
      }
    })
    ;[el.kbdBtn, el.sasBtn, el.clipToggle, el.uploadBtn, el.downloadToggle].forEach((b) => b.addEventListener('click', () => setMenu(false)))

    const canInput = () => attached && state === 'active' && !ended

    // The relay takes only small messages from a socket it has not attached yet: the first one and `reopen`.
    function sendLogin(obj) {
      if (!ws || ws.readyState !== 1) return false
      ws.send(typeof obj === 'string' || obj instanceof Uint8Array ? obj : JSON.stringify(obj))
      return true
    }
    function send(obj) {
      return ws === liveSock && sendLogin(obj)
    }
    const batcher = InputBatcher(
      (ev) => send({ t: 'input', ev }),
      (fn, ms) => win.setTimeout(fn, ms),
      (id) => win.clearTimeout(id),
    )
    function emit(ev) {
      if (!canInput()) return
      batcher.push(ev)
    }

    // -------- state
    function fail(text) {
      fatal = true
      hideReopen()
      clearLive()
      attached = false
      banner(text, 'error')
      setEnabled(false)
      if (retryTimer) win.clearTimeout(retryTimer)
      if (ws) {
        try { ws.close() } catch (_) {}
      }
    }

    // own keys only: a reason such as 'constructor' is not a text
    const own = (texts, key) => (Object.prototype.hasOwnProperty.call(texts, key) ? texts[key] : undefined)
    const reasonText = (reason) => own(T.reasons, reason) || String(reason)
    // Why there is no picture, in words: the text of the code, then the code, the step and the Windows error number, if given.
    const screenWhy = (e) => (own(T.screenCodes, e.code) || T.screenCodes.other) +
      ' (' + e.code + '/' + e.step + (e.errno ? ', ' + T.screenErrno(e.errno) : '') + ')'
    // The text of an end, from the message that told it: an end without a picture also names the `cause` (a newer relay).
    const endText = (m) => {
      const cause = m.reason === 'no_screen_stream' ? own(T.noPicture, m.cause) : undefined
      if (typeof cause === 'string') return cause
      return cause && m.screen_error ? cause(screenWhy(m.screen_error)) : reasonText(m.reason)
    }
    // Only this place is gone, the session goes on for the others. An ordinary leave needs no reason.
    const placeLeftText = (reason) => T.placeLeft(reason && reason !== 'operator_close' ? reasonText(reason) : '')

    // Once it is over the PC, the operator and the last picture stay; what told about the running session goes.
    function clearLive() {
      setParticipants([])
      setScreen('', '')
      el.kind.classList.add('hidden')
    }

    // The banner of an active session: the PC user is being asked, else why there is no picture, else that the picture is
    // late, else that all is well.
    function liveBanner() {
      const why = screenErr
      if (pcPrompt) banner(() => T.pcAsked, 'warn')
      else if (why) banner(() => T.screenErrorNow(screenWhy(why)), 'warn')
      else if (pictureLate || pageLate) banner(() => T.pictureLate, 'warn')
      else banner(() => T.active, 'ok')
    }

    function applyState(next, m) {
      const reason = m && m.reason
      const goesOn = !!m && m.session_continues === true
      state = next
      if (next === 'pending_consent') {
        banner(() => T.pending, 'warn')
        setEnabled(false)
      } else if (next === 'active') {
        liveBanner()
        setEnabled(true)
      } else if (next === 'ended') {
        ended = true
        store.set('')
        releaseAll()
        setEnabled(false)
        clearLive()
        if (goesOn) banner(() => placeLeftText(reason), 'warn')
        else banner(() => (reason ? T.ended + ': ' + endText(m) : T.ended), 'error')
        if (linkReuse) showReopen(goesOn ? 'reopenAgain' : 'reopenBtn')
        if (ws) {
          try { ws.close() } catch (_) {}
        }
      }
    }

    function onAttached(m) {
      liveSock = ws
      attached = true
      attachedAt = Date.now()
      everAttached = true
      again = true
      attempts = 0
      resumeOnly = false
      if (m.link_secret) linkStore.set(m.link_secret)
      else {
        const known = linkStore.get()
        if (known) linkStore.set(known) // refresh its age
      }
      linkReuse = (m.link_reuse_s || 0) > 0 && !!linkStore.get()
      ended = false
      fatal = false
      wantReopen = false
      awaitingReopen = false
      hideReopen()
      if (m.session_id !== lastSession) expectedMonitor = null
      lastSession = m.session_id || ''
      if (m.resume_token) {
        resumeToken = m.resume_token
        store.set(resumeToken)
      }
      pcName = m.pc_name || ''
      operator = m.operator || ''
      renderNames()
      myPid = m.participant_id || myPid
      setParticipants(m.participants)
      el.kind.textContent = m.kind === 'ai' ? T.kindAi : ''
      el.kind.classList.toggle('hidden', m.kind !== 'ai')
      setScreen(m.screen, m.login)
      setSas(m.features)
      fillMonitors(m.monitors || [])
      screenErr = null // the relay says it again when a cause still stands
      pictureLate = false // and this too
      pcPrompt = false // and this
      obsolete() // a whole picture follows: nothing older is drawn over it
      fullWanted = false
      pageLate = false
      pump()
      applyState(m.state || 'pending_consent')
    }

    // What the PC shows: the Windows logon screen, the lock screen, or the desktop of a user. Absent (old relay) = nothing shown.
    function setScreen(kind, login) {
      screen = kind
      screenLogin = login
      renderScreen()
    }
    function renderScreen() {
      const text = screen === 'logon' ? T.screenLogon : screen === 'locked' ? T.screenLocked
        : screen === 'desktop' && typeof screenLogin === 'string' && screenLogin ? T.screenDesktop(screenLogin) : ''
      el.screenBadge.textContent = text
      el.screenBadge.setAttribute('data-screen', text ? screen : '')
      el.screenBadge.classList.toggle('hidden', !text)
    }
    // Ctrl+Alt+Del: only when the PC's program can send it (the relay lists "sas").
    function setSas(features) {
      el.sasBtn.classList.toggle('hidden', !(Array.isArray(features) && features.includes('sas')))
    }

    // The list next to the operator name: "на сеансе: Иван (вы), Пётр, ИИ Мария". With others connected the end button only
    // LEAVES (the session goes on for them), so it says «Выйти».
    function setParticipants(list) {
      participants = Array.isArray(list) ? list.filter((p) => p && typeof p.name === 'string') : []
      if (el.participants) {
        const names = participants.map((p) => (p.kind === 'ai' ? T.ai + ' ' : '') + p.name + (myPid && p.pid === myPid ? ' (' + T.you + ')' : ''))
        el.participants.textContent = participants.length > 1 ? T.participants + ': ' + names.join(', ') : ''
        el.participants.classList.toggle('hidden', participants.length <= 1)
      }
      refreshEndLabel()
    }

    // An armed button keeps the question it was armed with, whoever joins or leaves meanwhile.
    function refreshEndLabel() {
      const armed = el.endBtn.getAttribute('data-armed') === '1'
      el.endLbl.textContent = T[armed ? armedKey : participants.length > 1 ? 'leave' : 'end']
    }

    const monitorLabel = (mm) =>
      T.monitor(Number(mm.i) + 1) + (mm.w && mm.h ? ' (' + mm.w + '×' + mm.h + ')' : '') + (mm.primary ? ', ' + T.primary : '')

    function fillMonitors(list) {
      monitorList = list.length ? list : [{ i: 0 }]
      el.monitor.textContent = ''
      monitorList.forEach((mm) => {
        const o = doc.createElement('option')
        o.value = String(mm.i)
        o.textContent = monitorLabel(mm)
        el.monitor.appendChild(o)
        if (mm.primary && expectedMonitor === null) el.monitor.value = o.value
      })
      if (expectedMonitor !== null) el.monitor.value = String(expectedMonitor)
      monitor = Number(el.monitor.value) || 0
    }

    // -------- language
    function renderNames() {
      el.pcName.textContent = pcName || T.title
      doc.title = (pcName ? pcName + ' — ' : '') + T.title
      el.who.textContent = operator ? T.operator(operator) : ''
    }

    // Only texts change here: nothing is rebuilt, so selections, typed text and the connection stay as they are.
    function render() {
      doc.documentElement.lang = lang
      el.lang.value = lang
      ;[['data-i18n', 'textContent'], ['data-i18n-aria-label', 'aria-label'], ['data-i18n-placeholder', 'placeholder']].forEach(([data, target]) => {
        doc.querySelectorAll('[' + data + ']').forEach((n) => {
          const text = T[n.getAttribute(data)]
          if (target === 'textContent') n.textContent = text
          else n.setAttribute(target, text)
        })
      })
      renderNames()
      if (!el.kind.classList.contains('hidden')) el.kind.textContent = T.kindAi
      renderScreen()
      setParticipants(participants) // also the end button
      Array.prototype.forEach.call(el.monitor.options, (o, i) => (o.textContent = monitorLabel(monitorList[i])))
      el.banner.textContent = bannerText()
      if (el.reopenBtn) el.reopenBtn.textContent = T[reopenKey]
    }
    el.lang.addEventListener('change', () => {
      lang = el.lang.value === 'ru' ? 'ru' : 'en'
      T = TEXTS[lang]
      try { win.localStorage.setItem(LANG_KEY, lang) } catch (_) {}
      render()
    })

    // -------- connection
    function connect() {
      if (!ticket && !resumeToken) return fail(() => T.noTicket)
      const sock = new WS(wsUrl(win.location))
      sock.binaryType = 'arraybuffer'
      ws = sock
      attached = false // a new socket is not attached, also when the one it replaces was
      awaitingReopen = false
      sock.onopen = () => {
        const secret = linkStore.get()
        sentSecret = !!(ticket && secret) && !resumeOnly
        const key = resumeOnly ? '' : secret
        sock.send(JSON.stringify(firstFrame(ticket, key, resumeToken, again)))
      }
      sock.onmessage = (ev) => {
        if (sock !== ws) return
        if (typeof ev.data === 'string') {
          let m
          try { m = JSON.parse(ev.data) } catch (_) { return }
          onJson(m)
        } else {
          onBinary(ev.data)
        }
      }
      sock.onclose = (ev) => {
        if (sock !== ws || ended || fatal) return
        const wasAttached = attached
        attached = false
        releaseAll()
        if (waitSecret) return pollSecret()
        if (resumeFallback) {
          resumeFallback = false
          return connect()
        }
        const code = ev ? ev.code : 0
        const gone = everAttached
        if (code >= 4000 && code < 5000) return fail(() => (gone ? T.ended : T.badTicket))
        if (wasAttached) {
          // a long connection starts the count again; another close code neither counts nor resets
          if (Date.now() - attachedAt >= SHORT_ATTACH_MS) shortRuns = 0
          else if (code === 1011 || code === 1013) shortRuns += 1
          if (shortRuns >= MAX_SHORT_ATTACHES) return fail(() => T.unstable)
        }
        attempts += 1
        if (!wasAttached && attempts > 6) return fail(() => T.noConnect)
        setEnabled(false)
        banner(() => T.lost, 'warn')
        const delay = retryDelay(attempts + Math.max(shortRuns - 1, 0))
        retryTimer = win.setTimeout(() => {
          resumeToken = store.get() || resumeToken
          connect()
        }, delay)
      }
      sock.onerror = () => {}
    }

    // Two tabs opened the same link at once: the other one got the secret. It lands in localStorage within moments.
    function pollSecret() {
      let left = 8
      const tick = () => {
        if (fatal || ended) return
        if (linkStore.get()) {
          waitSecret = false
          return connect()
        }
        if (--left <= 0) {
          waitSecret = false
          return fail(() => T.linkOtherBrowser)
        }
        retryTimer = win.setTimeout(tick, 250)
      }
      retryTimer = win.setTimeout(tick, 250)
    }

    function requestReopen() {
      // a person asked for something new: the count starts again and a refusal has its own text
      shortRuns = 0
      everAttached = false
      again = false
      if (awaitingReopen && sendLogin({ t: 'reopen' })) {
        awaitingReopen = false
        return
      }
      wantReopen = true
      ended = false
      fatal = false
      attempts = 0
      hideReopen()
      banner(() => T.connecting)
      if (ws) {
        try { ws.close() } catch (_) {}
      }
      connect()
    }

    function onLinkEnded(m) {
      awaitingReopen = true
      clearLive()
      if (wantReopen) {
        wantReopen = false
        awaitingReopen = false
        sendLogin({ t: 'reopen' })
        return
      }
      const goesOn = m.session_continues === true
      if (goesOn && !pcName) {
        pcName = m.pc_name || ''
        renderNames()
      }
      banner(() => (goesOn ? placeLeftText(m.reason) : T.linkEnded(m.pc_name || '', m.reason ? endText(m) : '')), 'warn')
      showReopen(goesOn ? 'reopenAgain' : 'reopenBtn')
    }

    function onJson(m) {
      switch (m && m.t) {
        case 'link_ended': return onLinkEnded(m)
        case 'reopening':
          hideReopen()
          return banner(() => T.reopening, 'warn')
        case 'attached': return onAttached(m)
        case 'state': return applyState(m.state, m)
        case 'screen_error': return onScreenError(m)
        case 'picture_late': return onPictureLate(m)
        case 'pc_prompt': return onPcPrompt(m)
        case 'participants': return setParticipants(m.list)
        case 'screen': return setScreen(m.screen, m.login)
        case 'cursor': return moveRemoteCursor(m.x, m.y)
        case 'clip': return onClip(m.text || '')
        case 'file_ready': return startDownload(m)
        case 'file_done': return onFileDone(m)
        case 'error': return onError(m)
        default: return
      }
    }

    let lastErr = ''
    function onError(m) {
      const reason = String(m.reason || m.error || m.message || '')
      // the link itself is over, on a reopen and on a fresh attach alike
      const tooOld = reason === 'link_expired' && m.max_age_s !== undefined
      if (reason === 'link_closed' || tooOld) {
        linkStore.drop()
        return fail(() => (tooOld ? T.linkTooOld(m.max_age_s) : T.linkClosed))
      }
      if (m.ref === 'reopen') {
        if (reason === 'bad_ticket') {
          linkStore.drop()
          return fail(() => T.linkGone)
        }
        if (reason === 'pc_gone' || reason === 'operator_revoked') return fail(() => T.reopenErrors[reason])
        // the socket stays open in link_ended: the user may ask again
        awaitingReopen = true
        banner(() => own(T.reopenErrors, reason) || T.reopenFailed(m.message || reason), 'error')
        return showReopen('reopenRetry')
      }
      if (!attached) {
        const gone = everAttached
        if (reason === 'link_secret_required') {
          if (sentSecret) return fail(() => T.linkOtherBrowser)
          waitSecret = true // the close handler polls localStorage for the secret of the tab that won the race
          return
        }
        if (reason === 'link_ip_mismatch') {
          // Only REOPENING a link is bound to the first-open IP. A reconnect inside a live session (Wi-Fi to LTE, VPN) keeps working
          // through its resume token; without one, or when the resume is refused too, the clear message follows.
          if (sentSecret && resumeToken && !resumeOnly) {
            resumeOnly = true
            resumeFallback = true
            return
          }
          return fail(() => T.linkIp)
        }
        if (reason === 'link_expired') {
          linkStore.drop()
          return fail(() => T.linkExpired(m.window_s))
        }
        if (reason === 'bad_ticket' && sentSecret) {
          linkStore.drop()
          return fail(() => (gone ? T.ended : T.linkGone))
        }
        if (reason === 'operator_revoked') return fail(() => T.reopenErrors.operator_revoked)
        if (reason === 'link_idle') return fail(() => T.linkIdle)
        if (reason === 'link_check_failed') return fail(() => T.linkCheckFailed)
        // The relay closes right after this frame; only a bad ticket is the 'invalid link' case.
        if (reason === 'rate_limited') return banner(() => T.rateLimited, 'warn') // the close handler retries with backoff
        if (reason === 'unstable') return fail(() => T.unstable)
        if (reason.startsWith('journal_failed')) return fail(() => T.journalFailed)
        if (!reason || reason === 'bad_ticket' || reason === 'bad_attach') return fail(() => (gone ? T.ended : T.badTicket))
        return fail(() => T.rejected(reason))
      }
      if (m.ref === 'screen_config' && Number.isInteger(m.monitor)) {
        // the switch was refused: back to the streamed monitor, or onBinary would drop every one of its tiles
        showMonitor(m.monitor)
        el.monitor.value = String(m.monitor)
        sendScreenConfig() // its tiles were dropped meanwhile: naming the current monitor brings a whole picture again
        addTransfer(T.monitorRefused(reasonText(reason)), 'error')
        return
      }
      if (m.ref === 'file_get' && reason === 'path_not_local') {
        addTransfer(T.downloadNotLocal, 'error') // answers one request: never folded into the line before
        return
      }
      if (m.ref === 'clip_send' || m.ref === 'clip_fetch') {
        addTransfer(T.errorLine(reason), 'error') // answers one request: never folded into the line before
        return
      }
      const line = (t) => (reason === 'sas_failed' ? t.sasFailed(m.detail) : t.errorLine(reason))
      const key = line(TEXTS.en) // the same in every UI language
      if (key === lastErr) return // a refused input repeats per batch: one line, not a flood
      lastErr = key
      addTransfer(line(T), 'error')
    }

    // -------- screen
    // The PC says why it sends no picture; the banner stays until a picture of the shown monitor arrives.
    function onScreenError(m) {
      if (ended) return
      screenErr = { code: m.code, step: m.step, errno: m.errno }
      if (state === 'active') liveBanner()
    }

    // The relay says that the picture is late, and when it is over. Input stays on; tiles do not clear it: late ones keep arriving.
    function onPictureLate(m) {
      if (ended) return
      pictureLate = m.late === true
      if (state === 'active') liveBanner()
    }

    // The PC drops our input while its user is being asked. Input stays on here: the PC decides what it takes.
    function onPcPrompt(m) {
      if (ended) return
      pcPrompt = m.open === true
      if (state === 'active') liveBanner()
    }

    function moveRemoteCursor(x, y) {
      if (!sw || !sh) return
      el.cursor.classList.remove('hidden')
      el.cursor.style.left = (x / sw) * 100 + '%'
      el.cursor.style.top = (y / sh) * 100 + '%'
    }

    async function decode(t) {
      const blob = new win.Blob([t.jpeg], { type: 'image/jpeg' })
      if (typeof win.createImageBitmap === 'function') return win.createImageBitmap(blob)
      const url = win.URL.createObjectURL(blob)
      try {
        const img = new win.Image()
        await new Promise((res, rej) => {
          img.onload = res
          img.onerror = rej
          img.src = url
        })
        return img
      } finally {
        win.URL.revokeObjectURL(url)
      }
    }

    // The whole remote screen is fitted into the stage by width AND height (aspect kept, centred, no page scroll). The
    // wrapper gets exact px sizes and the canvas fills it, so mapPoint (canvas rect) and the %-positioned cursor stay right.
    function applyFit() {
      const stage = el.stage
      if (!stage || !el.wrap) return
      const r = stage.getBoundingClientRect()
      const cs = win.getComputedStyle ? win.getComputedStyle(stage) : null
      const pad = (k) => (cs ? parseFloat(cs[k]) || 0 : 0)
      const aw = r.width - pad('paddingLeft') - pad('paddingRight')
      const ah = r.height - pad('paddingTop') - pad('paddingBottom')
      const f = fitSize(aw, ah, canvas.width, canvas.height)
      if (!f.w || !f.h) return // not laid out yet (or no size): keep the CSS fallback
      el.wrap.style.width = f.w + 'px'
      el.wrap.style.height = f.h + 'px'
    }
    if (typeof win.ResizeObserver === 'function' && el.stage) new win.ResizeObserver(applyFit).observe(el.stage)
    else win.addEventListener('resize', applyFit)
    applyFit()

    function onBinary(buf) {
      const t = parseTile(buf)
      if (!t) return
      if (expectedMonitor === null) {
        expectedMonitor = t.monitor
        el.monitor.value = String(t.monitor)
        monitor = t.monitor
      } else if (t.monitor !== expectedMonitor) {
        return
      }
      if (screenErr) {
        screenErr = null
        if (state === 'active') liveBanner()
      }
      t.since = now()
      // a new screen size: the resize clears the canvas, so what came before is worthless, the dropped content too
      if (t.screenW !== queuedW || t.screenH !== queuedH) obsolete()
      queuedW = t.screenW
      queuedH = t.screenH
      // the last tile of a full picture asked for after a drop stands for the dropped content until it is drawn
      if (t.keyframe && t.eof && !fullWanted) {
        t.since = Math.min(t.since, lost)
        lost = Infinity
      }
      for (const q of placeTile(waiting, t)) waitingBytes -= q.jpeg.byteLength
      waitingBytes += t.jpeg.byteLength
      pump()
      if (waitingBytes >= MAX_WAITING_BYTES) dropWaiting()
      checkLate()
    }

    // Tiles are decoded in parallel and drawn strictly in queue order. `decoding` (decode started, not yet drawn) is all drawn
    // before `waiting`, and nothing is inserted or skipped in it; only waiting tiles are skipped (placeTile).
    const MAX_DECODES = 8
    const decoding = []
    const waiting = []
    let waitingBytes = 0 // JPEG bytes in `waiting`
    let slots = 0 // decodes running and bitmaps not yet closed, those of obsolete tiles too: <= MAX_DECODES
    const idle = [] // resolvers of settled()
    let queuedW = 0 // the screen size of the last tile queued
    let queuedH = 0
    // Ages are taken from the monotonic clock: a step of the system clock must not show or hide the notice.
    const now = () => win.performance.now()
    let lateTimer = null
    let lateDue = 0 // when the oldest undrawn content becomes late
    let lost = Infinity // since when the dropped content has been waiting
    let fullWanted = false // tiles were dropped and the request for a full picture is not sent yet
    let fullAt = -Infinity // the last screen_config
    let fullTimer = null

    function pump() {
      while (slots < MAX_DECODES && waiting.length) {
        const t = waiting.shift()
        waitingBytes -= t.jpeg.byteLength
        slots += 1
        decoding.push(t)
        decode(t).then((bmp) => ready(t, bmp), () => ready(t, null)) // a tile that cannot be decoded is skipped
      }
      if (!decoding.length && !waiting.length) idle.splice(0).forEach((res) => res())
    }

    function ready(t, bmp) {
      t.done = true
      t.bmp = bmp
      if (t.dead) free(t)
      while (decoding.length && decoding[0].done) {
        const d = decoding.shift()
        try { draw(d) } catch (_) {}
        free(d)
      }
      checkLate()
      pump()
    }

    // The slot is given back only here, so decoded bitmaps stay bounded and are closed.
    function free(t) {
      if (t.bmp && typeof t.bmp.close === 'function') t.bmp.close()
      slots -= 1
    }

    function draw(t) {
      if (!t.bmp) return // cannot be decoded
      if (t.screenW && t.screenH && (canvas.width !== t.screenW || canvas.height !== t.screenH)) {
        canvas.width = t.screenW
        canvas.height = t.screenH
        applyFit()
      }
      sw = canvas.width
      sh = canvas.height
      if (ctx) ctx.drawImage(t.bmp, t.x, t.y)
      tilesDrawn += 1
    }

    // Everything undrawn is worthless. A decode still running keeps its slot until it ends.
    function obsolete() {
      decoding.splice(0).forEach((t) => {
        t.dead = true
        if (t.done) free(t)
      })
      waiting.length = 0
      waitingBytes = 0
      lost = Infinity
    }

    function showMonitor(mon) {
      expectedMonitor = mon
      obsolete()
      pump()
      checkLate()
    }

    // Too much waits, in tiles that do not cover each other: drop it and ask for the whole picture again.
    function dropWaiting() {
      for (const q of waiting) lost = Math.min(lost, q.since)
      waiting.length = 0
      waitingBytes = 0
      fullWanted = true
      askFull()
      pump() // nothing may be left to draw
    }

    function askFull() {
      const wait = fullAt + FULL_PICTURE_MIN_MS - now()
      if (wait <= 0) {
        if (attached && state === 'active') sendScreenConfig()
      } else if (fullTimer === null) {
        fullTimer = win.setTimeout(() => {
          fullTimer = null
          if (fullWanted) askFull()
        }, Math.ceil(wait))
      }
    }

    // Is this page's own picture late? Asked at every tile and decode, and by a timer when neither comes.
    function checkLate() {
      if (!pageLate && lateTimer !== null && now() < lateDue) return // the usual case costs nothing
      // a tile can stand behind a newer one and be older: the oldest is searched for, not taken from the head
      let from = lost
      for (const list of [decoding, waiting]) for (const q of list) from = Math.min(from, q.since)
      const late = now() - from >= (pageLate ? PAGE_CAUGHT_UP_MS : PAGE_LATE_MS) // -Infinity when nothing waits
      if (late !== pageLate) {
        pageLate = late
        if (attached && state === 'active') liveBanner() // not over "connection lost" or the end
      }
      if (late || from === Infinity) return
      lateDue = from + PAGE_LATE_MS
      if (lateTimer === null) {
        lateTimer = win.setTimeout(() => {
          lateTimer = null
          checkLate()
        }, Math.max(1, Math.ceil(lateDue - now())))
      }
    }

    // -------- pointer and keyboard
    const rect = () => canvas.getBoundingClientRect()
    const mapPt = (cx, cy) => mapPoint(cx, cy, rect(), sw, sh)
    const BTN = ['left', 'middle', 'right']

    const touch = TouchGestures({
      map: mapPt,
      scaleY: () => {
        const r = rect()
        return r.height ? sh / r.height : 1
      },
      emit,
      setTimer: (fn, ms) => win.setTimeout(fn, ms),
      clearTimer: (id) => win.clearTimeout(id),
    })

    canvas.addEventListener('pointerdown', (e) => {
      canvas.focus({ preventScroll: true })
      if (!canInput()) return
      e.preventDefault()
      try { canvas.setPointerCapture(e.pointerId) } catch (_) {}
      if (e.pointerType === 'touch') return touch.down(e.pointerId, e.clientX, e.clientY)
      const b = BTN[e.button]
      if (!b) return
      const p = mapPt(e.clientX, e.clientY)
      emit({ k: 'move', x: p.x, y: p.y })
      buttons.add(b)
      emit({ k: 'down', b })
    })
    canvas.addEventListener('pointermove', (e) => {
      if (!canInput()) return
      if (e.pointerType === 'touch') return touch.move(e.pointerId, e.clientX, e.clientY)
      const p = mapPt(e.clientX, e.clientY)
      emit({ k: 'move', x: p.x, y: p.y })
    })
    const pointerEnd = (e) => {
      if (e.pointerType === 'touch') return touch.up(e.pointerId)
      if (e.type === 'pointerup') {
        const b = BTN[e.button]
        if (b && buttons.delete(b)) {
          const p = mapPt(e.clientX, e.clientY)
          emit({ k: 'move', x: p.x, y: p.y })
          emit({ k: 'up', b })
        }
      }
    }
    canvas.addEventListener('pointerup', pointerEnd)
    canvas.addEventListener('pointercancel', (e) => {
      if (e.pointerType === 'touch') touch.cancel()
      else releaseAll()
    })
    canvas.addEventListener('wheel', (e) => {
      if (!canInput()) return
      e.preventDefault()
      const p = mapPt(e.clientX, e.clientY)
      emit({ k: 'move', x: p.x, y: p.y })
      emit({ k: 'wheel', dy: wheelDy(e) })
    }, { passive: false })
    canvas.addEventListener('contextmenu', (e) => e.preventDefault())

    function onKey(e, down) {
      if (!canInput()) return
      const evs = keyToEvents(e, down)
      if (!evs.length) return
      e.preventDefault()
      evs.forEach((x) => {
        if (x.k === 'key') {
          if (down) held.add(x.code)
          else held.delete(x.code)
        }
        emit(x)
      })
    }
    ;[canvas, el.kbd].forEach((t) => {
      t.addEventListener('keydown', (e) => onKey(e, true))
      t.addEventListener('keyup', (e) => onKey(e, false))
    })

    // virtual keyboards: text arrives through input events on the hidden field
    el.kbd.addEventListener('input', (e) => {
      if (e.isComposing) return
      if (e.inputType === 'deleteContentBackward') {
        emit({ k: 'key', code: 'Backspace', down: true })
        emit({ k: 'key', code: 'Backspace', down: false })
      } else if (e.inputType === 'insertLineBreak' || e.inputType === 'insertParagraph') {
        emit({ k: 'key', code: 'Enter', down: true })
        emit({ k: 'key', code: 'Enter', down: false })
      } else if (e.data) {
        emit({ k: 'text', s: e.data })
      }
      el.kbd.value = ''
    })
    el.kbd.addEventListener('compositionend', (e) => {
      if (e.data) emit({ k: 'text', s: e.data })
      el.kbd.value = ''
    })
    el.kbdBtn.addEventListener('click', () => el.kbd.focus())
    el.sasBtn.addEventListener('click', () => emit({ k: 'sas' }))

    function releaseAll() {
      held.forEach((code) => batcher.push({ k: 'key', code, down: false }))
      held.clear()
      buttons.forEach((b) => batcher.push({ k: 'up', b }))
      buttons.clear()
      touch.cancel()
      batcher.flush()
    }
    win.addEventListener('blur', releaseAll)
    canvas.addEventListener('blur', () => {
      releaseAll()
      if (canInput()) el.focusHint.classList.remove('hidden')
    })
    canvas.addEventListener('focus', () => el.focusHint.classList.add('hidden'))

    // -------- toolbar
    function sendScreenConfig() {
      // the shown monitor: the list may lack it, when the PC sent no list
      monitor = expectedMonitor !== null ? expectedMonitor : Number(el.monitor.value) || 0
      fullWanted = false // every screen_config brings a full picture
      fullAt = now()
      send({ t: 'screen_config', monitor, quality: Number(el.quality.value) || 60 })
    }
    el.monitor.addEventListener('change', () => {
      showMonitor(Number(el.monitor.value) || 0)
      sendScreenConfig()
    })
    el.quality.addEventListener('change', sendScreenConfig)

    const togglePanel = (panel, others) => () => {
      others.forEach((o) => o.classList.add('hidden'))
      panel.classList.toggle('hidden')
    }
    el.clipToggle.addEventListener('click', togglePanel(el.clipPanel, [el.uploadPanel, el.downloadPanel]))
    el.downloadToggle.addEventListener('click', togglePanel(el.downloadPanel, [el.clipPanel, el.uploadPanel]))

    el.clipSend.addEventListener('click', async () => {
      let text = el.clipText.value
      if (!text && win.navigator.clipboard && win.navigator.clipboard.readText) {
        try {
          text = await win.navigator.clipboard.readText()
          el.clipText.value = text
        } catch (_) {}
      }
      if (!text) return addTransfer(T.clipEmpty, 'error')
      if (text.length > 1048576) return addTransfer(T.clipTooBig, 'error')
      send({ t: 'clip_send', text })
      addTransfer(T.clipSent(text.length), 'ok')
    })
    el.clipFetch.addEventListener('click', () => send({ t: 'clip_fetch' }))
    async function onClip(text) {
      el.clipText.value = text
      try {
        await win.navigator.clipboard.writeText(text)
        addTransfer(T.clipCopied(text.length), 'ok')
      } catch (_) {
        addTransfer(T.clipReceived, 'ok')
      }
    }

    // two-step end: no confirm() (the embed sandbox has no allow-modals)
    let armTimer = null
    el.endBtn.addEventListener('click', () => {
      if (el.endBtn.getAttribute('data-armed') === '1') {
        win.clearTimeout(armTimer)
        el.endBtn.removeAttribute('data-armed')
        refreshEndLabel()
        setMenu(false)
        send({ t: 'end' }) // leave: the relay ends the session only when this was the last operator
        return
      }
      el.endBtn.setAttribute('data-armed', '1')
      armedKey = participants.length > 1 ? 'leaveArm' : 'endArm'
      refreshEndLabel()
      armTimer = win.setTimeout(() => {
        el.endBtn.removeAttribute('data-armed')
        refreshEndLabel()
      }, 4000)
    })

    // -------- files
    function addTransfer(text, level) {
      const li = doc.createElement('li')
      li.textContent = text
      if (level) li.setAttribute('data-level', level)
      el.transfers.appendChild(li)
      while (el.transfers.children.length > 30) el.transfers.removeChild(el.transfers.firstChild)
      return li
    }
    const pending = new Map() // transfer_id -> {li, name}

    function onFileDone(m) {
      const p = pending.get(m.transfer_id)
      if (!p) return
      pending.delete(m.transfer_id)
      p.li.textContent = m.ok === false ? p.name + ': ' + T.fileError + (m.error ? ' (' + m.error + ')' : '') : p.name + ': ' + T.delivered + (m.path ? ' → ' + m.path : '')
      p.li.setAttribute('data-level', m.ok === false ? 'error' : 'ok')
    }

    let uploadQ = Promise.resolve()
    function queueUploads(files) {
      Array.prototype.forEach.call(files, (f) => {
        uploadQ = uploadQ.then(() => upload(f)).catch(() => {})
      })
    }

    async function upload(file) {
      const li = addTransfer(file.name + ': ' + T.preparing)
      try {
        if (!canInput()) throw new Error(T.notActive)
        if (file.size > FILE_MAX) throw new Error(T.tooBig)
        const data = new Uint8Array(await file.arrayBuffer())
        const sha = await sha256Hex(data)
        const tid = newTransferId()
        const msg = { t: 'file_put', transfer_id: tid, name: safeName(file.name), size: data.length, sha256: sha }
        const dest = el.destDir.value.trim()
        if (dest) msg.dest_dir = dest
        const sock = ws // the chunks of this upload never go to a later connection
        if (!send(msg)) throw new Error(T.connectionLost)
        pending.set(tid, { li, name: file.name })
        let off = 0
        do {
          while (ws && ws.readyState === 1 && ws.bufferedAmount > CHUNK_MAX * 8) await new Promise((r) => win.setTimeout(r, 25))
          const end = Math.min(off + CHUNK_MAX, data.length)
          const ok = ws === sock && send(buildChunk(tid, off, end >= data.length, data.subarray(off, end)))
          if (!ok) throw new Error(T.connectionLost)
          off = end
          li.textContent = file.name + ': ' + Math.floor((off / Math.max(data.length, 1)) * 100) + '%'
        } while (off < data.length)
        li.textContent = file.name + ': ' + T.sentToServer
        li.setAttribute('data-level', 'ok')
      } catch (err) {
        li.textContent = file.name + ': ' + (err && err.message ? err.message : T.fileError)
        li.setAttribute('data-level', 'error')
      }
    }

    el.uploadBtn.addEventListener('click', () => {
      el.clipPanel.classList.add('hidden')
      el.downloadPanel.classList.add('hidden')
      el.uploadPanel.classList.remove('hidden')
      el.fileInput.click()
    })
    el.fileInput.addEventListener('change', () => {
      queueUploads(el.fileInput.files)
      el.fileInput.value = ''
    })
    const hasFiles = (e) => e.dataTransfer && Array.prototype.indexOf.call(e.dataTransfer.types || [], 'Files') >= 0
    ;['dragenter', 'dragover'].forEach((n) =>
      el.wrap.addEventListener(n, (e) => {
        if (!hasFiles(e)) return
        e.preventDefault()
        if (canInput()) el.dropHint.classList.remove('hidden')
      }),
    )
    el.wrap.addEventListener('dragleave', () => el.dropHint.classList.add('hidden'))
    el.wrap.addEventListener('drop', (e) => {
      if (!hasFiles(e)) return
      e.preventDefault()
      el.dropHint.classList.add('hidden')
      if (canInput()) queueUploads(e.dataTransfer.files)
    })
    // a file dropped beside the screen must not navigate the frame away
    ;['dragover', 'drop'].forEach((n) => win.addEventListener(n, (e) => hasFiles(e) && e.preventDefault()))

    el.downloadGo.addEventListener('click', () => {
      const path = el.downloadPath.value.trim()
      if (!path) return
      if (!send({ t: 'file_get', path })) addTransfer(T.noServer, 'error')
      else addTransfer(T.fileRequest(path))
    })
    el.downloadPath.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') el.downloadGo.click()
    })

    async function startDownload(m) {
      const name = safeName(m.name)
      const li = addTransfer(name + ': ' + T.downloading)
      try {
        const r = await win.fetch(base + '/viewer/download/' + encodeURIComponent(m.transfer_id), {
          headers: { 'X-Support-Resume': resumeToken },
          credentials: 'omit',
          cache: 'no-store',
        })
        if (!r.ok) throw new Error('HTTP ' + r.status)
        const blob = await r.blob()
        const url = win.URL.createObjectURL(blob)
        const a = doc.createElement('a')
        a.href = url
        a.download = name
        doc.body.appendChild(a)
        a.click()
        a.remove()
        win.setTimeout(() => win.URL.revokeObjectURL(url), 30000)
        li.textContent = name + ': ' + T.downloaded(blob.size)
        li.setAttribute('data-level', 'ok')
      } catch (err) {
        li.textContent = name + ': ' + (err && err.message ? err.message : T.downloadError)
        li.setAttribute('data-level', 'error')
      }
    }

    if (el.reopenBtn) el.reopenBtn.addEventListener('click', requestReopen)
    setEnabled(false)
    banner(() => T.connecting)
    render()
    connect()

    return {
      stats: () => ({ tilesDrawn, attached, state, monitor }),
      settled: () => new Promise((res) => (decoding.length || waiting.length ? idle.push(res) : res())), // nothing left to draw
    }
  }

  core.start = start
  if (typeof module !== 'undefined' && module.exports) module.exports = core
  if (typeof document !== 'undefined' && document.getElementById('screen')) root.supportViewer = start(root)
})(typeof window !== 'undefined' ? window : globalThis)
