// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package requests

import (
	"crypto/sha1"
	"encoding/json"
	"errors"
	"fmt"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

type sink struct {
	mu   sync.Mutex
	msgs []map[string]any
	fail bool
}

func (s *sink) Send(v any) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.fail {
		return errors.New("down")
	}
	b, _ := json.Marshal(v)
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	s.msgs = append(s.msgs, m)
	return nil
}

func (s *sink) take(t string) []map[string]any {
	s.mu.Lock()
	defer s.mu.Unlock()
	var out, rest []map[string]any
	for _, m := range s.msgs {
		if m["t"] == t {
			out = append(out, m)
		} else {
			rest = append(rest, m)
		}
	}
	s.msgs = rest
	return out
}

func (s *sink) count(t string) int {
	s.mu.Lock()
	defer s.mu.Unlock()
	n := 0
	for _, m := range s.msgs {
		if m["t"] == t {
			n++
		}
	}
	return n
}

type up struct {
	sink
	replies []map[string]any
}

func (u *up) Reply(id string, f map[string]any) error {
	m := map[string]any{"t": "res", "id": id, "ok": true}
	for k, v := range f {
		m[k] = v
	}
	u.mu.Lock()
	u.replies = append(u.replies, m)
	u.mu.Unlock()
	return nil
}
func (u *up) ReplyError(id, code string) error {
	u.mu.Lock()
	u.replies = append(u.replies, map[string]any{"t": "res", "id": id, "ok": false, "error": code})
	u.mu.Unlock()
	return nil
}

// cmu turns a test label into a uuid (the form the tray host gives each message).
func cmu(label string) string {
	h := fmt.Sprintf("%032x", sha1.Sum([]byte(label)))[:32]
	return h[:8] + "-" + h[8:12] + "-4" + h[13:16] + "-8" + h[17:20] + "-" + h[20:32]
}

const sidA = "S-1-5-21-1-2-3-1001"
const sidB = "S-1-5-21-1-2-3-1002"

type env struct {
	r     *Router
	up    *up
	names map[string]string // what each tray host reports in tray_hello
}

func newEnv(t *testing.T) *env {
	u := &up{}
	return &env{r: New(Config{Up: u, PCName: "PC1", SyncEvery: -1, AckTimeout: 80 * time.Millisecond, ResendFirst: 150 * time.Millisecond, ResendEvery: 150 * time.Millisecond}), up: u, names: map[string]string{}}
}

// testCompany is the company the tests give a tray host that has a stored name (a stored name without a
// company cannot send), "" for none.
func testCompany(name string) string {
	if name == "" {
		return ""
	}
	return "ACME"
}

func welcome(features ...string) link.Welcome { return link.Welcome{Features: features} }

func relayMsg(t *testing.T, v map[string]any) link.Message {
	b, _ := json.Marshal(v)
	id, _ := v["id"].(string)
	return link.Message{T: v["t"].(string), ID: id, Raw: b}
}

func (e *env) host(sid string, wts uint32) (*HostRef, *sink) {
	s := &sink{}
	return e.r.Attach(Identity{SID: sid, Login: `PC\u` + sid[len(sid)-4:], WTS: wts}, s, e.names[sid], testCompany(e.names[sid])), s
}

func tray(t *testing.T, e *env, h *HostRef, v any) {
	b, _ := json.Marshal(v)
	e.r.FromTray(h, b)
}

func TestTrayConfigOfflineThenAvailableThenUnsupported(t *testing.T) {
	e := newEnv(t)
	_, s := e.host(sidA, 1)
	c := s.take("tray_config")
	if len(c) != 1 || c[0]["chat"] != "offline" || c[0]["pc_name"] != "PC1" || c[0]["full_name"] != nil {
		t.Fatalf("config %v", c)
	}
	if e.up.count("request_sync") != 0 {
		t.Fatal("sync while offline")
	}
	e.r.OnConnected(welcome(link.FeatureSupportRequests))
	if c := s.take("tray_config"); len(c) != 1 || c[0]["chat"] != "available" {
		t.Fatalf("config %v", c)
	}
	if got := e.up.take("request_sync"); len(got) != 1 || got[0]["user"].(map[string]any)["sid"] != sidA {
		t.Fatalf("sync %v", got)
	}
	e.r.OnDisconnected()
	e.r.OnConnected(welcome())
	cs := s.take("tray_config")
	if cs[len(cs)-1]["chat"] != "unsupported" {
		t.Fatalf("config %v", cs)
	}
	if e.up.count("request_sync") != 0 {
		t.Fatal("sync without feature")
	}
}

func TestChatSendNameRequiredAndProfile(t *testing.T) {
	e := newEnv(t)
	e.r.OnConnected(welcome(link.FeatureSupportRequests))
	h, s := e.host(sidA, 1)
	s.take("tray_config")
	tray(t, e, h, ChatSend{T: "chat_send", CMID: cmu("c1"), Text: "hi"})
	a := s.take("chat_ack")
	if len(a) != 1 || a[0]["ok"] != false || a[0]["error"] != "name_required" {
		t.Fatalf("%v", a)
	}
	tray(t, e, h, ProfileSet{T: "profile_set", FullName: "  \x07 ", Company: "ACME"})
	if r := s.take("profile_result"); r[0]["ok"] != false || r[0]["error"] != "invalid" {
		t.Fatalf("%v", r)
	}
	tray(t, e, h, ProfileSet{T: "profile_set", FullName: "  Ann Lee ", Company: "ACME"})
	r := s.take("profile_result")
	if r[0]["ok"] != true || r[0]["full_name"] != "Ann Lee" {
		t.Fatalf("%v", r)
	}
	if c := s.take("tray_config"); len(c) != 1 || c[0]["full_name"] != "Ann Lee" {
		t.Fatalf("%v", c)
	}
}

func TestSendAckFlow(t *testing.T) {
	e := newEnv(t)
	e.names[sidA] = "Ann"
	e.r.OnConnected(welcome(link.FeatureSupportRequests))
	h, s := e.host(sidA, 1)
	e.up.take("request_sync")
	tray(t, e, h, ChatSend{T: "chat_send", CMID: cmu("c1"), Text: "one"})
	tray(t, e, h, ChatSend{T: "chat_send", CMID: cmu("c2"), Text: "two"})
	m := e.up.take("request_msg")
	if len(m) != 1 || m[0]["cmid"] != cmu("c1") || m[0]["full_name"] != "Ann" || m[0]["user"].(map[string]any)["login"] == "" {
		t.Fatalf("one in flight: %v", m)
	}
	if a := s.take("chat_ack"); len(a) != 1 || a[0]["cmid"] != cmu("c2") || a[0]["pending"] != true {
		t.Fatalf("c2 should be pending: %v", a)
	}
	e.r.HandleRelay(relayMsg(t, map[string]any{"t": "request_ack", "cmid": cmu("c1"), "ok": true, "request_id": "rq_1", "msg_id": 1, "at": "x", "opened": true, "state": "open"}))
	a := s.take("chat_ack")
	if len(a) != 1 || a[0]["ok"] != true || a[0]["msg_id"] != float64(1) || a[0]["request_id"] != "rq_1" {
		t.Fatalf("%v", a)
	}
	if m := e.up.take("request_msg"); len(m) != 1 || m[0]["cmid"] != cmu("c2") {
		t.Fatalf("next after ack: %v", m)
	}
	e.r.HandleRelay(relayMsg(t, map[string]any{"t": "request_ack", "cmid": cmu("c2"), "ok": false, "error": "rate_limited", "retry_after_s": 5}))
	if a := s.take("chat_ack"); a[0]["ok"] != false || a[0]["error"] != "rate_limited" {
		t.Fatalf("%v", a)
	}
	if e.r.Queued(sidA) != 0 {
		t.Fatal("outbox not empty")
	}
}

func TestOfflineQueueAndResendSameCMIDInOrder(t *testing.T) {
	e := newEnv(t)
	e.names[sidA] = "Ann"
	h, s := e.host(sidA, 1)
	s.take("tray_config")
	tray(t, e, h, ChatSend{T: "chat_send", CMID: cmu("c1"), Text: "one"})
	tray(t, e, h, ChatSend{T: "chat_send", CMID: cmu("c2"), Text: "two"})
	if a := s.take("chat_ack"); len(a) != 2 || a[0]["pending"] != true {
		t.Fatalf("%v", a)
	}
	if e.up.count("request_msg") != 0 {
		t.Fatal("sent offline")
	}
	e.r.OnConnected(welcome(link.FeatureSupportRequests))
	if m := e.up.take("request_msg"); len(m) != 1 || m[0]["cmid"] != cmu("c1") {
		t.Fatalf("%v", m)
	}
	// tunnel drops with c1 in flight, comes back: the SAME cmid again, before c2
	e.r.OnDisconnected()
	e.r.OnConnected(welcome(link.FeatureSupportRequests))
	if m := e.up.take("request_msg"); len(m) != 1 || m[0]["cmid"] != cmu("c1") {
		t.Fatalf("resend: %v", m)
	}
	// no ack in time: the head stays queued (pending ack), then is resent with the SAME cmid on the SAME tunnel
	time.Sleep(80*time.Millisecond + 40*time.Millisecond)
	if a := s.take("chat_ack"); len(a) == 0 || a[len(a)-1]["pending"] != true {
		t.Fatalf("timeout should report pending: %v", a)
	}
	if e.up.count("request_msg") != 0 {
		t.Fatal("resent before the backoff")
	}
	ctWaitInternal(t, func() bool { return e.up.count("request_msg") == 1 })
	if m := e.up.take("request_msg"); m[0]["cmid"] != cmu("c1") {
		t.Fatalf("resend on the same tunnel: %v", m)
	}
	// a welcome on a replaced tunnel resends at once
	e.r.OnDisconnected()
	e.r.OnConnected(welcome(link.FeatureSupportRequests))
	if m := e.up.take("request_msg"); len(m) != 1 || m[0]["cmid"] != cmu("c1") {
		t.Fatalf("resend after the welcome: %v", m)
	}
}

func ctWaitInternal(t *testing.T, cond func() bool) {
	t.Helper()
	end := time.Now().Add(3 * time.Second)
	for time.Now().Before(end) {
		if cond() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatal("timed out")
}

func TestOutboxFullAndUnsupported(t *testing.T) {
	e := newEnv(t)
	e.names[sidA] = "Ann"
	h, s := e.host(sidA, 1)
	s.take("tray_config")
	for i := 0; i < MaxOutbox; i++ {
		tray(t, e, h, ChatSend{T: "chat_send", CMID: cmu(string(rune('a'+i)) + "id"), Text: "x"})
	}
	s.take("chat_ack")
	tray(t, e, h, ChatSend{T: "chat_send", CMID: cmu("over"), Text: "x"})
	if a := s.take("chat_ack"); len(a) != 1 || a[0]["error"] != "outbox_full" {
		t.Fatalf("%v", a)
	}
	// the relay turns out not to offer the feature: the queue fails as unsupported, nothing is sent
	e.r.OnConnected(welcome())
	a := s.take("chat_ack")
	if len(a) != MaxOutbox || a[0]["error"] != "unsupported" {
		t.Fatalf("%d %v", len(a), a[0])
	}
	if e.up.count("request_msg") != 0 {
		t.Fatal("sent without the feature")
	}
	tray(t, e, h, ChatSend{T: "chat_send", CMID: cmu("later"), Text: "x"})
	if a := s.take("chat_ack"); a[0]["error"] != "unsupported" {
		t.Fatalf("%v", a)
	}
}

func TestTextValidation(t *testing.T) {
	e := newEnv(t)
	e.names[sidA] = "Ann"
	e.r.OnConnected(welcome(link.FeatureSupportRequests))
	h, s := e.host(sidA, 1)
	s.take("tray_config")
	for text, want := range map[string]string{"": "text_invalid", "   ": "text_invalid", "a\x00b": "text_invalid", "a\x07": "text_invalid"} {
		tray(t, e, h, ChatSend{T: "chat_send", CMID: cmu("c"), Text: text})
		if a := s.take("chat_ack"); a[0]["error"] != want {
			t.Fatalf("%q: %v", text, a)
		}
	}
	tray(t, e, h, ChatSend{T: "chat_send", CMID: cmu("c"), Text: string(make([]rune, 0)) + repeat("я", 4001)})
	if a := s.take("chat_ack"); a[0]["error"] != "text_too_long" {
		t.Fatalf("%v", a)
	}
	tray(t, e, h, ChatSend{T: "chat_send", CMID: "bad id", Text: "x"})
	if a := s.take("chat_ack"); a[0]["error"] != "bad_request" {
		t.Fatalf("%v", a)
	}
	tray(t, e, h, ChatSend{T: "chat_send", CMID: cmu("ok"), Text: "a\tb\nc"})
	if e.up.count("request_msg") != 1 {
		t.Fatal("tab/newline refused")
	}
}

func repeat(s string, n int) string {
	out := ""
	for i := 0; i < n; i++ {
		out += s
	}
	return out
}

func TestThreadFanOutAndShown(t *testing.T) {
	e := newEnv(t)
	e.r.OnConnected(welcome(link.FeatureSupportRequests))
	_, s1 := e.host(sidA, 1)
	_, s2 := e.host(sidA, 2) // same SID in two sessions
	_, s3 := e.host(sidB, 3)
	e.up.take("request_sync")
	e.r.HandleRelay(relayMsg(t, map[string]any{"t": "request_thread", "user": map[string]any{"sid": sidA}, "request_id": "rq_1", "state": "open",
		"messages": []any{map[string]any{"id": 1, "from": "user"}, map[string]any{"id": 2, "from": "support", "shown": false}, map[string]any{"id": 3, "from": "support"}},
		"last_id":  3, "seen_upto": 1}))
	for _, s := range []*sink{s1, s2} {
		th := s.take("chat_thread")
		if len(th) != 1 || th[0]["request_id"] != "rq_1" || len(th[0]["messages"].([]any)) != 3 {
			t.Fatalf("%v", th)
		}
	}
	if s3.count("chat_thread") != 0 {
		t.Fatal("other user got the thread")
	}
	sh := e.up.take("request_shown")
	if len(sh) != 1 || sh[0]["upto_msg_id"] != float64(3) || sh[0]["request_id"] != "rq_1" {
		t.Fatalf("%v", sh)
	}
	// an empty thread: delivered, but no request_shown
	e.r.HandleRelay(relayMsg(t, map[string]any{"t": "request_thread", "user": map[string]any{"sid": sidA}, "request_id": nil, "state": nil, "messages": []any{}, "last_id": 0, "seen_upto": 0}))
	if e.up.count("request_shown") != 0 || s1.count("chat_thread") != 1 {
		t.Fatal("empty thread")
	}
}

func TestReplyFanOutAndShownCount(t *testing.T) {
	e := newEnv(t)
	e.r.OnConnected(welcome(link.FeatureSupportRequests))
	_, s1 := e.host(sidA, 1)
	_, s2 := e.host(sidA, 2)
	reply := map[string]any{"t": "request_reply", "id": "r1", "user": map[string]any{"sid": sidA, "login": "x"}, "request_id": "rq_1",
		"msg": map[string]any{"id": 5, "from": "support", "text": "hello", "at": "t", "operator": "Bob", "kind": "ai"}}
	e.r.HandleRelay(relayMsg(t, reply))
	if len(e.up.replies) != 1 || e.up.replies[0]["ok"] != true || e.up.replies[0]["shown"] != 2 {
		t.Fatalf("%v", e.up.replies)
	}
	for _, s := range []*sink{s1, s2} {
		m := s.take("chat_msg")
		if len(m) != 1 || m[0]["msg"].(map[string]any)["operator"] != "Bob" {
			t.Fatalf("%v", m)
		}
	}
	// nobody of that SID: shown 0
	reply["id"], reply["user"] = "r2", map[string]any{"sid": sidB, "login": "y"}
	e.r.HandleRelay(relayMsg(t, reply))
	if e.up.replies[1]["shown"] != 0 {
		t.Fatalf("%v", e.up.replies[1])
	}
	// malformed
	reply["id"], reply["user"] = "r3", map[string]any{"sid": "bogus"}
	e.r.HandleRelay(relayMsg(t, reply))
	if e.up.replies[2]["ok"] != false || e.up.replies[2]["error"] != "bad_request" {
		t.Fatalf("%v", e.up.replies[2])
	}
}

func TestReplyWithoutFeatureIsUnsupported(t *testing.T) {
	e := newEnv(t)
	e.r.OnConnected(welcome())
	e.host(sidA, 1)
	e.r.HandleRelay(relayMsg(t, map[string]any{"t": "request_reply", "id": "r1", "user": map[string]any{"sid": sidA}, "request_id": "rq", "msg": map[string]any{"id": 1, "from": "support"}}))
	if e.up.replies[0]["error"] != "unsupported" {
		t.Fatalf("%v", e.up.replies)
	}
}

func TestStateAndSyncOnChatOpenAndRedial(t *testing.T) {
	e := newEnv(t)
	e.r.OnConnected(welcome(link.FeatureSupportRequests))
	h, s := e.host(sidA, 1)
	e.up.take("request_sync")
	e.r.HandleRelay(relayMsg(t, map[string]any{"t": "request_state", "user": map[string]any{"sid": sidA}, "request_id": "rq_1", "state": "open", "seen_upto": 4}))
	if m := s.take("chat_state"); len(m) != 1 || m[0]["seen_upto"] != float64(4) {
		t.Fatalf("%v", m)
	}
	tray(t, e, h, ChatOpen{T: "chat_open"})
	if e.up.count("request_sync") != 1 {
		t.Fatal("chat_open sync")
	}
	e.r.OnDisconnected()
	tray(t, e, h, ChatOpen{T: "chat_open"})
	e.r.OnConnected(welcome(link.FeatureSupportRequests))
	if e.up.count("request_sync") != 2 {
		t.Fatal("welcome sync")
	}
	if !e.r.HandleRelay(relayMsg(t, map[string]any{"t": "request_state", "user": map[string]any{"sid": sidA}, "request_id": "rq_1", "state": "bogus"})) {
		t.Fatal("must be consumed")
	}
	if s.count("chat_state") != 0 {
		t.Fatal("bad state forwarded")
	}
	if e.r.HandleRelay(relayMsg(t, map[string]any{"t": "session_start"})) {
		t.Fatal("foreign frame consumed")
	}
}

func TestDetachKeepsOutbox(t *testing.T) {
	e := newEnv(t)
	e.names[sidA] = "Ann"
	h, s := e.host(sidA, 1)
	s.take("tray_config")
	tray(t, e, h, ChatSend{T: "chat_send", CMID: cmu("c1"), Text: "x"})
	e.r.Detach(h)
	if e.r.Hosts(sidA) != 0 || e.r.Queued(sidA) != 1 {
		t.Fatal("outbox lost on detach")
	}
	e.r.OnConnected(welcome(link.FeatureSupportRequests))
	if e.up.count("request_msg") != 1 {
		t.Fatal("not sent after the host went away")
	}
	e.r.HandleRelay(relayMsg(t, map[string]any{"t": "request_ack", "cmid": cmu("c1"), "ok": true}))
	if e.r.Queued(sidA) != 0 {
		t.Fatal("not acked")
	}
}

func TestValidName(t *testing.T) {
	long := repeat("я", 101)
	for in, ok := range map[string]bool{"Ann": true, " Ann ": true, "": false, "   ": false, "A\nB": false, long: false, repeat("я", 100): true} {
		if _, got := ValidName(in); got != ok {
			t.Errorf("%q: %v", in, got)
		}
	}
}
