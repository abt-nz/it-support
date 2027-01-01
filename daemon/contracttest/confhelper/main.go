// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Command confhelper is a minimal, contract-conforming support helper for the end-to-end tests: it speaks
// §E to the service over the unix socket the headless launcher dials (README: IT_SUPPORT_HELPER_CMD), and
// confirms the indicator with `indicator_state` exactly as the service's README says a helper must.
//
// Behaviour switches, all by environment:
//
//	CONFHELPER_CONSENT     granted (default) | denied | timeout | silent
//	CONFHELPER_INDICATOR   shown (default) | hidden | silent
//	CONFHELPER_ABORT_FILE  when this file appears the helper sends `abort` (the PC user pressed Abort)
//	CONFHELPER_LOG         file that receives one line per message the service sent
//	CONFHELPER_STREAM      tiles (default) | fail: answer stream_start with screen_error and send no tile
//	CONFHELPER_PLACE       moved (default) | silent | a reason: indicator_place is refused with it. A request
//	                       with wait_s is refused as too_soon where it would be moved
//	CONFHELPER_PASTE       answers of paste, comma separated, one per paste, the last one repeats: restored (default) |
//	                       changed_by_other | not_restored = entered; unverified = entered, clipboard restored,
//	                       reader unverified; <code> or <code>:<clipboard> = not entered; silent = no paste_result;
//	                       pending = entered, <code>:pending = not entered, both with clipboard not_restored and
//	                       clipboard_retry pending (pending alone with text_left). The next clip_set then sends
//	                       paste_restore {result: replaced} for that paste, once
//	CONFHELPER_CLIP        answers of clip_set and clip_get, comma separated, one per request in the order of arrival,
//	                       the last one repeats: ok (default) | an error word | silent = no answer. Only ok replaces
//	                       the text and ends a waiting restore; its paste_restore goes before clip_set_result
//	CONFHELPER_REFUSE      prompt | indicator: answer `input` with `input_refused` for that window, by the viewer when
//	                       the message says `viewer`, else by the agent; a batch of moves and releases gets no report
package main

import (
	"bytes"
	"encoding/json"
	"flag"
	"fmt"
	"image"
	"image/color"
	"image/jpeg"
	"net"
	"os"
	"path"
	"slices"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/link"

	"github.com/abt-nz/it-support/daemon/brand"
)

func main() {
	var helperMode bool
	var pipe string
	flag.BoolVar(&helperMode, "helper", false, "")
	flag.StringVar(&pipe, "pipe", "", "")
	flag.Parse()
	if !helperMode || pipe == "" {
		fmt.Fprintln(os.Stderr, "confhelper: --helper --pipe <path> required")
		os.Exit(2)
	}
	c, err := net.Dial("unix", pipe)
	if err != nil {
		fmt.Fprintln(os.Stderr, "confhelper: dial:", err)
		os.Exit(1)
	}
	conn := &wconn{c: c, rd: ipc.NewConn(c, os.Getpid())}
	sessionID := sessionFromPipe(pipe)
	env := func(k, def string) string {
		if v := os.Getenv(k); v != "" {
			return v
		}
		return def
	}
	logf := func(m map[string]any) {
		p := os.Getenv("CONFHELPER_LOG")
		if p == "" {
			return
		}
		f, err := os.OpenFile(p, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600)
		if err != nil {
			return
		}
		defer f.Close()
		b, _ := json.Marshal(m)
		f.Write(append(b, '\n'))
	}
	_ = conn.Send(map[string]any{"t": "hello", "pid": os.Getpid(), "session_id": sessionID, "desktop": "default",
		"monitors": []map[string]any{{"i": 0, "x": 0, "y": 0, "w": 1280, "h": 720, "primary": true}}})

	if af := os.Getenv("CONFHELPER_ABORT_FILE"); af != "" {
		go func() {
			for {
				if _, err := os.Stat(af); err == nil {
					_ = conn.Send(map[string]any{"t": "abort"})
					return
				}
				time.Sleep(50 * time.Millisecond)
			}
		}()
	}

	var mu sync.Mutex
	clip := ""
	var stop chan struct{}
	var waiting any // the req of the paste whose restore waits, nil = none
	pastes := strings.Split(env("CONFHELPER_PASTE", "restored"), ",")
	clips := strings.Split(env("CONFHELPER_CLIP", "ok"), ",")
	nextClip := func() string {
		answer := clips[0]
		if len(clips) > 1 {
			clips = clips[1:]
		}
		return answer
	}
	for {
		fr, err := conn.rd.Recv()
		if err != nil {
			return
		}
		if fr.Kind != ipc.KindJSON {
			continue
		}
		var m map[string]any
		if json.Unmarshal(fr.Payload, &m) != nil {
			continue
		}
		logf(m)
		switch m["t"] {
		case "consent_request":
			switch r := env("CONFHELPER_CONSENT", "granted"); r {
			case "silent":
			default:
				_ = conn.Send(map[string]any{"t": "consent_result", "result": r})
			}
		case "indicator_show":
			switch env("CONFHELPER_INDICATOR", "shown") {
			case "shown":
				_ = conn.Send(map[string]any{"t": "indicator_state", "shown": true})
			case "hidden":
				_ = conn.Send(map[string]any{"t": "indicator_state", "shown": false, "error": "cannot create the window"})
			}
		case "indicator_place":
			res := map[string]any{"t": "indicator_place_result", "req": m["req"], "result": "moved"}
			waitS, _ := m["wait_s"].(float64)
			switch r := env("CONFHELPER_PLACE", "moved"); {
			case r == "silent":
				continue
			case r != "moved":
				res["result"], res["reason"] = "refused", r
			case waitS > 0:
				res["result"], res["reason"] = "refused", "too_soon"
			}
			_ = conn.Send(res)
		case "input":
			if w, n := os.Getenv("CONFHELPER_REFUSE"), presses(m["ev"]); w != "" && n > 0 {
				by := "agent"
				if m["viewer"] == true {
					by = "viewer"
				}
				_ = conn.Send(map[string]any{"t": "input_refused", "window": w, "by": by, "count": n})
			}
		case "paste":
			answer := pastes[0]
			if len(pastes) > 1 {
				pastes = pastes[1:]
			}
			if answer == "silent" {
				continue
			}
			res := map[string]any{"t": "paste_result", "req": m["req"]}
			if code, clipboard, _ := strings.Cut(answer, ":"); code == link.PasteRetryPending || clipboard == link.PasteRetryPending {
				res["clipboard"], res["clipboard_retry"] = link.PasteNotRestored, link.PasteRetryPending
				if code == link.PasteRetryPending {
					res["text_left"] = true
				} else {
					res["error"] = code
				}
				waiting = m["req"]
			} else if slices.Contains(link.PasteReaders, code) {
				res["clipboard"], res["reader"] = link.PasteRestored, code
			} else if slices.Contains(link.PasteClipboard, code) {
				res["clipboard"] = code
			} else {
				res["error"] = code
				if clipboard != "" {
					res["clipboard"] = clipboard
				}
			}
			_ = conn.Send(res)
		case "stream_start":
			if stop != nil {
				close(stop)
				stop = nil
			}
			if env("CONFHELPER_STREAM", "tiles") == "fail" {
				_ = conn.Send(map[string]any{"t": "screen_error", "code": "capture", "step": "bitblt", "errno": 5})
				continue
			}
			stop = make(chan struct{})
			fps, _ := m["fps_max"].(float64)
			if fps < 1 {
				fps = 2
			}
			go stream(conn, time.Duration(float64(time.Second)/fps), stop)
		case "stream_stop", "indicator_hide":
			if stop != nil {
				close(stop)
				stop = nil
			}
		case "clip_set":
			res := map[string]any{"t": "clip_set_result", "req": m["req"]}
			switch answer := nextClip(); answer {
			case "silent":
				continue
			case "ok":
				mu.Lock()
				clip, _ = m["text"].(string)
				mu.Unlock()
				if waiting != nil {
					_ = conn.Send(map[string]any{"t": "paste_restore", "req": waiting, "result": link.PasteRestoreReplaced})
					waiting = nil
				}
			default:
				res["error"] = answer
			}
			_ = conn.Send(res)
		case "clip_get":
			res := map[string]any{"t": "clip", "req": m["req"], "text": ""}
			switch answer := nextClip(); answer {
			case "silent":
				continue
			case "ok":
				mu.Lock()
				res["text"] = clip
				mu.Unlock()
			default:
				res["error"] = answer
			}
			_ = conn.Send(res)
		}
	}
}

// presses is what `input_refused` counts in the events of one `input`: button presses, wheel messages, key presses and
// typed characters.
func presses(events any) int {
	list, _ := events.([]any)
	n := 0
	for _, x := range list {
		e, _ := x.(map[string]any)
		switch e["k"] {
		case "down", "wheel":
			n++
		case "key":
			if e["down"] == true {
				n++
			}
		case "text":
			text, _ := e["s"].(string)
			n += utf8.RuneCountInString(text)
		}
	}
	return n
}

// sessionFromPipe: the pipe is <dir>/<product>-<session_id>[.sock] (§E: \\.\pipe\<product>-<session_id>).
func sessionFromPipe(p string) string {
	base := path.Base(strings.ReplaceAll(p, `\`, "/"))
	base = strings.TrimSuffix(base, ".sock")
	return strings.TrimPrefix(base, brand.PipePrefix())
}

func stream(conn *wconn, every time.Duration, stop chan struct{}) {
	img := image.NewRGBA(image.Rect(0, 0, 64, 64))
	t := time.NewTicker(every)
	defer t.Stop()
	n := 0
	for {
		select {
		case <-stop:
			return
		case <-t.C:
		}
		n++
		for y := 0; y < 64; y++ {
			for x := 0; x < 64; x++ {
				img.Set(x, y, color.RGBA{uint8(n * 20), uint8(x * 4), uint8(y * 4), 255})
			}
		}
		var buf bytes.Buffer
		_ = jpeg.Encode(&buf, img, nil)
		fl := link.TileFlagKeyframe | link.TileFlagEndOfFrame
		fr := link.EncodeTile(link.Tile{Flags: fl, Seq: uint32(n), W: 64, H: 64, ScreenW: 1280, ScreenH: 720, JPEG: buf.Bytes()})
		if err := conn.SendBinary(fr); err != nil {
			return
		}
	}
}

// wconn serialises JSON and binary writes on one socket (ipc.Conn only serialises its own JSON writes).
type wconn struct {
	mu sync.Mutex
	c  net.Conn
	rd *ipc.Conn
}

func (w *wconn) Send(v any) error {
	w.mu.Lock()
	defer w.mu.Unlock()
	return ipc.WriteJSON(w.c, v)
}

func (w *wconn) SendBinary(f []byte) error {
	w.mu.Lock()
	defer w.mu.Unlock()
	return ipc.WriteBinary(w.c, f)
}
