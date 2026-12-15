// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package requests

import (
	"encoding/json"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// Round 2: the name lives in memory per SID (the tray host keeps it in its HKCU), is validated every time,
// the stalled head is resent on the same tunnel, and everything from the tray host is untrusted.

func r2env(cfg Config) (*Router, *up) {
	u := &up{}
	cfg.Up = u
	if cfg.PCName == "" {
		cfg.PCName = "PC1"
	}
	return New(cfg), u
}

func r2host(r *Router, sid, stored string) (*HostRef, *sink) {
	s := &sink{}
	return r.Attach(Identity{SID: sid, Login: `PC\u`, WTS: 1}, s, stored, testCompany(stored)), s
}

func r2send(r *Router, h *HostRef, label, text string) {
	r.FromTray(h, chatSendJSON(cmu(label), text))
}

func chatSendJSON(cmid, text string) []byte {
	b, _ := json.Marshal(map[string]any{"t": "chat_send", "cmid": cmid, "text": text})
	return b
}

func r2wait(t *testing.T, what string, cond func() bool) {
	t.Helper()
	end := time.Now().Add(3 * time.Second)
	for time.Now().Before(end) {
		if cond() {
			return
		}
		time.Sleep(3 * time.Millisecond)
	}
	t.Fatalf("timed out: %s", what)
}

func TestConfigNameIsAlwaysValidated(t *testing.T) {
	r, _ := r2env(Config{SyncEvery: -1})
	for _, bad := range []string{"", "   ", "A\x00B", "a\nb", strings.Repeat("x", 101)} {
		_, s := r2host(r, sidB, bad)
		c := s.take("tray_config")
		if len(c) != 1 || c[0]["full_name"] != nil {
			t.Fatalf("stored %q must be no name: %v", bad, c)
		}
	}
	_, s := r2host(r, sidA, "  Ann Lee ")
	if c := s.take("tray_config"); c[0]["full_name"] != "Ann Lee" {
		t.Fatalf("%v", c)
	}
	// the latest valid one wins, and the other host of the SID is told
	_, s2 := r2host(r, sidA, "Ann Q")
	if c := s2.take("tray_config"); c[0]["full_name"] != "Ann Q" {
		t.Fatalf("%v", c)
	}
	if c := s.take("tray_config"); len(c) != 1 || c[0]["full_name"] != "Ann Q" {
		t.Fatalf("first host not told: %v", c)
	}
	// an invalid report never replaces a valid one
	_, s3 := r2host(r, sidA, "\x01")
	if c := s3.take("tray_config"); c[0]["full_name"] != "Ann Q" {
		t.Fatalf("%v", c)
	}
	// and a message with no valid name is refused locally
	h, hs := r2host(r, sidB, "")
	hs.take("tray_config")
	r.OnConnected(welcome(link.FeatureSupportRequests))
	r2send(r, h, "n1", "hi")
	if a := hs.take("chat_ack"); len(a) != 1 || a[0]["error"] != "name_required" {
		t.Fatalf("%v", a)
	}
}

func TestOutboxEntryKeepsTheNameItWasQueuedWith(t *testing.T) {
	r, u := r2env(Config{SyncEvery: -1})
	h, s := r2host(r, sidA, "Ann")
	s.take("tray_config")
	r2send(r, h, "k1", "one") // offline: queued with "Ann"
	r.FromTray(h, []byte(`{"t":"profile_set","full_name":"Anna","company":"ACME"}`))
	r.OnConnected(welcome(link.FeatureSupportRequests))
	m := u.take("request_msg")
	if len(m) != 1 || m[0]["full_name"] != "Ann" {
		t.Fatalf("%v", m)
	}
}

func TestProfileSetRateAndAnswer(t *testing.T) {
	r, _ := r2env(Config{SyncEvery: -1})
	h, s := r2host(r, sidA, "")
	s.take("tray_config")
	for i := 0; i < ProfileRate; i++ {
		r.FromTray(h, []byte(fmt.Sprintf(`{"t":"profile_set","full_name":"N%d","company":"ACME"}`, i)))
	}
	if res := s.take("profile_result"); len(res) != ProfileRate || res[0]["ok"] != true {
		t.Fatalf("%d %v", len(res), res)
	}
	s.take("tray_config")
	r.FromTray(h, []byte(`{"t":"profile_set","full_name":"Over","company":"ACME"}`))
	res := s.take("profile_result")
	if len(res) != 1 || res[0]["ok"] != false || res[0]["error"] != "rate_limited" {
		t.Fatalf("%v", res)
	}
	if s.count("tray_config") != 0 {
		t.Fatal("a refused name changed the config")
	}
	// the refused name was not kept
	_, s2 := r2host(r, sidA, "")
	if c := s2.take("tray_config"); c[0]["full_name"] != "N9" {
		t.Fatalf("%v", c)
	}
}

func TestChatOpenSyncIsCoalesced(t *testing.T) {
	r, u := r2env(Config{SyncEvery: 120 * time.Millisecond})
	r.OnConnected(welcome(link.FeatureSupportRequests))
	h, _ := r2host(r, sidA, "Ann") // sync #1 now
	for i := 0; i < 5; i++ {
		r.FromTray(h, []byte(`{"t":"chat_open"}`))
	}
	if n := u.count("request_sync"); n != 1 {
		t.Fatalf("%d syncs inside the window", n)
	}
	r2wait(t, "the coalesced sync", func() bool { return u.count("request_sync") == 2 })
	time.Sleep(250 * time.Millisecond)
	if n := u.count("request_sync"); n != 2 {
		t.Fatalf("%d syncs: extra ones must collapse into one", n)
	}
	r.FromTray(h, []byte(`{"t":"chat_open"}`)) // window over: immediate
	if n := u.count("request_sync"); n != 3 {
		t.Fatalf("%d", n)
	}
}

func TestStalledHeadIsResentOnTheSameTunnelWithTheSameCMID(t *testing.T) {
	r, u := r2env(Config{SyncEvery: -1, AckTimeout: 40 * time.Millisecond, ResendFirst: 80 * time.Millisecond, ResendEvery: 80 * time.Millisecond})
	r.OnConnected(welcome(link.FeatureSupportRequests))
	h, s := r2host(r, sidA, "Ann")
	s.take("tray_config")
	r2send(r, h, "s1", "one")
	r2send(r, h, "s2", "two")
	if m := u.take("request_msg"); len(m) != 1 {
		t.Fatalf("%v", m)
	}
	// no ack, no welcome: the same frame again, twice, on the same tunnel
	r2wait(t, "first resend", func() bool { return u.count("request_msg") == 1 })
	r2wait(t, "second resend", func() bool { return u.count("request_msg") == 2 })
	for _, m := range u.take("request_msg") {
		if m["cmid"] != cmu("s1") || m["text"] != "one" {
			t.Fatalf("resend must be the same message: %v", m)
		}
	}
	if a := s.take("chat_ack"); len(a) == 0 || a[len(a)-1]["pending"] != true {
		t.Fatalf("a stalled head reports pending: %v", a)
	}
	// the ack arrives late: the next message goes, no more resends of the first
	r.HandleRelay(relayMsg(t, map[string]any{"t": "request_ack", "cmid": cmu("s1"), "ok": true, "request_id": "rq_1", "msg_id": 1}))
	m := u.take("request_msg")
	if len(m) != 1 || m[0]["cmid"] != cmu("s2") {
		t.Fatalf("%v", m)
	}
	r.HandleRelay(relayMsg(t, map[string]any{"t": "request_ack", "cmid": cmu("s2"), "ok": true, "request_id": "rq_1", "msg_id": 2}))
	time.Sleep(300 * time.Millisecond)
	if n := u.count("request_msg"); n != 0 {
		t.Fatalf("%d frames after both acks", n)
	}
}

func TestNoTimerFiresAfterDisconnectDetachOrRemoval(t *testing.T) {
	r, u := r2env(Config{SyncEvery: -1, AckTimeout: 30 * time.Millisecond, ResendFirst: 50 * time.Millisecond, ResendEvery: 50 * time.Millisecond})
	r.OnConnected(welcome(link.FeatureSupportRequests))
	h, s := r2host(r, sidA, "Ann")
	s.take("tray_config")
	r2send(r, h, "d1", "one")
	u.take("request_msg")
	r.OnDisconnected()
	s.take("chat_ack")
	time.Sleep(250 * time.Millisecond)
	if u.count("request_msg") != 0 || s.count("chat_ack") != 0 {
		t.Fatal("a timer fired after the tunnel dropped")
	}
	// back online: resent at once
	r.OnConnected(welcome(link.FeatureSupportRequests))
	if m := u.take("request_msg"); len(m) != 1 || m[0]["cmid"] != cmu("d1") {
		t.Fatalf("%v", m)
	}
	// final error ack: the head is gone, no timer acts on it
	r.HandleRelay(relayMsg(t, map[string]any{"t": "request_ack", "cmid": cmu("d1"), "ok": false, "error": "rate_limited", "retry_after_s": 5}))
	time.Sleep(250 * time.Millisecond)
	if u.count("request_msg") != 0 {
		t.Fatal("a removed head was resent")
	}
	if r.Queued(sidA) != 0 {
		t.Fatal("queue not empty")
	}
}

func TestErrorAckIsFinalAndTheNextMessageGoes(t *testing.T) {
	r, u := r2env(Config{SyncEvery: -1})
	r.OnConnected(welcome(link.FeatureSupportRequests))
	h, s := r2host(r, sidA, "Ann")
	s.take("tray_config")
	r2send(r, h, "e1", "one")
	r2send(r, h, "e2", "two")
	u.take("request_msg")
	s.take("chat_ack")
	r.HandleRelay(relayMsg(t, map[string]any{"t": "request_ack", "cmid": cmu("e1"), "ok": false, "error": "rate_limited", "retry_after_s": 30}))
	a := s.take("chat_ack")
	if len(a) != 1 || a[0]["ok"] != false || a[0]["error"] != "rate_limited" || a[0]["cmid"] != cmu("e1") {
		t.Fatalf("%v", a)
	}
	if m := u.take("request_msg"); len(m) != 1 || m[0]["cmid"] != cmu("e2") {
		t.Fatalf("%v", m)
	}
}

func TestUntrustedTrayInput(t *testing.T) {
	var mu sync.Mutex
	var logs []string
	r, u := r2env(Config{SyncEvery: -1, Logf: func(f string, a ...any) {
		mu.Lock()
		logs = append(logs, fmt.Sprintf(f, a...))
		mu.Unlock()
	}})
	r.OnConnected(welcome(link.FeatureSupportRequests))
	h, s := r2host(r, sidA, "Ann Secret")
	s.take("tray_config")
	// oversized frame, malformed JSON, unknown t: ignored, nothing sent
	big := []byte(`{"t":"chat_send","cmid":"` + cmu("b1") + `","text":"` + strings.Repeat("x", MaxFrame) + `"}`)
	r.FromTray(h, big)
	r.FromTray(h, []byte(`{not json`))
	r.FromTray(h, []byte(`{"t":"launch_missiles"}`))
	r.FromTray(h, []byte(`{"t":"session_attach","pipe":"x","session_id":"y"}`))
	if s.count("chat_ack") != 0 || u.count("request_msg") != 0 {
		t.Fatal("untrusted frame was acted on")
	}
	// cmid must be a uuid
	for _, bad := range []string{"", "c1", "not-a-uuid-at-all-not-a-uuid-at-all!", strings.Repeat("a", 200)} {
		r.FromTray(h, chatSendJSON(bad, "hi"))
		a := s.take("chat_ack")
		if len(a) != 1 || a[0]["error"] != "bad_request" {
			t.Fatalf("cmid %q: %v", bad, a)
		}
	}
	// a cmid already in the outbox
	r2send(r, h, "u1", "one")
	s.take("chat_ack")
	r2send(r, h, "u1", "again")
	if a := s.take("chat_ack"); len(a) != 1 || a[0]["error"] != "bad_request" {
		t.Fatalf("%v", a)
	}
	if r.Queued(sidA) != 1 {
		t.Fatal("duplicate queued")
	}
	// local text rules
	for text, want := range map[string]string{"": "text_invalid", "a\x00b": "text_invalid", "a\x1bb": "text_invalid", strings.Repeat("я", 4001): "text_too_long"} {
		r.FromTray(h, chatSendJSON(cmu("t"+fmt.Sprint(len(text))), text))
		if a := s.take("chat_ack"); len(a) != 1 || a[0]["error"] != want {
			t.Fatalf("%q: %v", text, a)
		}
	}
	// tray_state error is capped, and the log never holds the text or the name
	r.FromTray(h, []byte(`{"t":"tray_state","icon":false,"error":"`+strings.Repeat("e", 5000)+`"}`))
	mu.Lock()
	defer mu.Unlock()
	for _, l := range logs {
		if strings.Contains(l, "Secret") || strings.Contains(l, "hi") && strings.Contains(l, "text") {
			t.Fatalf("log leaks: %q", l)
		}
		if len([]rune(l)) > 400 {
			t.Fatalf("log line not capped: %d", len([]rune(l)))
		}
	}
}

func TestWelcomeResetsBackoffAttempts(t *testing.T) {
	r, _ := r2env(Config{SyncEvery: -1, AckTimeout: 10 * time.Millisecond, ResendFirst: time.Hour, ResendEvery: time.Hour})
	r.OnConnected(welcome(link.FeatureSupportRequests))
	h, _ := r2host(r, sidB, "Ann")
	r2send(r, h, "m1", "hello")
	attempts := func() int {
		r.mu.Lock()
		defer r.mu.Unlock()
		return r.users[sidB].out.q[0].attempts
	}
	r2wait(t, "first ack timeout", func() bool { return attempts() == 1 })
	r.OnConnected(welcome(link.FeatureSupportRequests))
	if n := attempts(); n > 1 {
		t.Fatalf("attempts %d after a new welcome", n)
	}
	// the head was sent again at the welcome; its next stall counts as the first one (ResendFirst), not the second
	r2wait(t, "ack timeout after welcome", func() bool { return attempts() == 1 })
}

func TestTrayStateLogIsLimited(t *testing.T) {
	var mu sync.Mutex
	n := 0
	now := time.Unix(1000, 0)
	r, _ := r2env(Config{SyncEvery: -1, Now: func() time.Time { mu.Lock(); defer mu.Unlock(); return now },
		Logf: func(f string, a ...any) { mu.Lock(); n++; mu.Unlock() }})
	h, _ := r2host(r, sidB, "")
	lines := func() int { mu.Lock(); defer mu.Unlock(); return n }
	base := lines()
	same := []byte(`{"t":"tray_state","icon":true}`)
	for i := 0; i < 100; i++ {
		r.FromTray(h, same)
	}
	if got := lines() - base; got != 1 {
		t.Fatalf("unchanged state logged %d lines", got)
	}
	for i := 0; i < 100; i++ {
		r.FromTray(h, []byte(fmt.Sprintf(`{"t":"tray_state","icon":false,"error":"e%d"}`, i)))
	}
	if got := lines() - base; got > 1+trayStateBurst+1 {
		t.Fatalf("flood logged %d lines", got)
	}
}
