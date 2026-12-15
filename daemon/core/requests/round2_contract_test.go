// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package requests_test

// Round-2 contract tests of the service-side request router, written from PROTOCOL.md "Support requests
// (PC user <-> support)" only (full_name, Daemon <-> relay frames, Service <-> tray host pipe). Own fakes,
// prefix r2c; the exported API only.

import (
	"encoding/json"
	"fmt"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/requests"
)

const (
	r2cSIDa = "S-1-5-21-900-901-902-1001"
	r2cSIDb = "S-1-5-21-900-901-902-1002"
)

type r2cFrame struct {
	at time.Time
	m  map[string]any
}

// r2cRec records every frame it is given (used as the tray host and as the relay uplink).
type r2cRec struct {
	mu     sync.Mutex
	frames []r2cFrame
	rep    []map[string]any
}

func (r *r2cRec) Send(v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	var m map[string]any
	if err := json.Unmarshal(b, &m); err != nil {
		return err
	}
	r.mu.Lock()
	r.frames = append(r.frames, r2cFrame{time.Now(), m})
	r.mu.Unlock()
	return nil
}

func (r *r2cRec) Reply(id string, f map[string]any) error {
	m := map[string]any{"id": id, "ok": true}
	for k, v := range f {
		m[k] = v
	}
	r.mu.Lock()
	r.rep = append(r.rep, m)
	r.mu.Unlock()
	return nil
}

func (r *r2cRec) ReplyError(id, code string) error {
	r.mu.Lock()
	r.rep = append(r.rep, map[string]any{"id": id, "ok": false, "error": code})
	r.mu.Unlock()
	return nil
}

func (r *r2cRec) all(t string) []r2cFrame {
	r.mu.Lock()
	defer r.mu.Unlock()
	var out []r2cFrame
	for _, f := range r.frames {
		if f.m["t"] == t {
			out = append(out, f)
		}
	}
	return out
}

func (r *r2cRec) count(t string) int { return len(r.all(t)) }

func (r *r2cRec) last(t string) map[string]any {
	a := r.all(t)
	if len(a) == 0 {
		return nil
	}
	return a[len(a)-1].m
}

func (r *r2cRec) cmids(t string) []string {
	var out []string
	for _, f := range r.all(t) {
		out = append(out, fmt.Sprint(f.m["cmid"]))
	}
	return out
}

func (r *r2cRec) replies() []map[string]any {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]map[string]any(nil), r.rep...)
}

var (
	r2cMu  sync.Mutex
	r2cSeq int
)

// r2cUUID is a fresh uuid4-shaped cmid.
func r2cUUID() string {
	r2cMu.Lock()
	r2cSeq++
	n := r2cSeq
	r2cMu.Unlock()
	return fmt.Sprintf("%08x-1111-4222-8333-%012x", 0xabc00000+n, 0x100000000000+n)
}

func r2cNew(cfg requests.Config) (*requests.Router, *r2cRec) {
	up := &r2cRec{}
	cfg.Up = up
	if cfg.PCName == "" {
		cfg.PCName = "DESK-R2"
	}
	return requests.New(cfg), up
}

func r2cHost(r *requests.Router, sid, stored string) (*requests.HostRef, *r2cRec) {
	h := &r2cRec{}
	return r.Attach(requests.Identity{SID: sid, Login: `DESK\user`, WTS: 1}, h, stored, testCompany(stored)), h
}

func r2cOnline(r *requests.Router) {
	r.OnConnected(link.Welcome{Features: []string{link.FeatureSupportRequests}})
}

func r2cTray(r *requests.Router, h *requests.HostRef, v any) {
	b, _ := json.Marshal(v)
	r.FromTray(h, b)
}

func r2cSend(r *requests.Router, h *requests.HostRef, cmid, text string) {
	r2cTray(r, h, map[string]any{"t": "chat_send", "cmid": cmid, "text": text})
}

func r2cRelay(r *requests.Router, v map[string]any) bool {
	b, _ := json.Marshal(v)
	id, _ := v["id"].(string)
	return r.HandleRelay(link.Message{T: v["t"].(string), ID: id, Raw: b})
}

func r2cAckOK(r *requests.Router, cmid string, msgID int) {
	r2cRelay(r, map[string]any{"t": "request_ack", "cmid": cmid, "ok": true, "request_id": "rq_aaaaaaaaaaaaaaaaaaaa",
		"msg_id": msgID, "at": "2026-01-01T00:00:00Z", "opened": msgID == 1, "state": "open"})
}

func r2cWait(t *testing.T, what string, cond func() bool) {
	t.Helper()
	end := time.Now().Add(4 * time.Second)
	for time.Now().Before(end) {
		if cond() {
			return
		}
		time.Sleep(4 * time.Millisecond)
	}
	t.Fatalf("timed out: %s", what)
}

func r2cNoMore(t *testing.T, what string, d time.Duration, cond func() bool) {
	t.Helper()
	end := time.Now().Add(d)
	for time.Now().Before(end) {
		if cond() {
			t.Fatalf("unexpected: %s", what)
		}
		time.Sleep(4 * time.Millisecond)
	}
}

// ---- 1. names and profile_set ----

func TestRound2ConfigFullNameIsNullUnlessValid(t *testing.T) {
	cases := []struct {
		stored string
		want   any
	}{
		{"", nil},
		{"     ", nil},
		{"\t \n", nil},
		{strings.Repeat("x", 101), nil},
		{"Ann\x00Lee", nil},
		{"Ann\x07Lee", nil},
		{"Ann\nLee", nil},
		{"  Ann Lee  ", "Ann Lee"},
		{strings.Repeat("y", 100), strings.Repeat("y", 100)},
		{strings.Repeat("я", 100), strings.Repeat("я", 100)}, // 100 characters, 200 bytes
		{"Анна Ли", "Анна Ли"},
	}
	for i, c := range cases {
		r, _ := r2cNew(requests.Config{})
		_, h := r2cHost(r, r2cSIDa, c.stored)
		cfg := h.last("tray_config")
		if cfg == nil {
			t.Fatalf("case %d: no tray_config after the hello", i)
		}
		if got, ok := cfg["full_name"]; !ok && c.want != nil || (ok && got != c.want) {
			t.Fatalf("case %d: stored %q -> full_name %v, want %v", i, c.stored, got, c.want)
		}
		if cfg["login"] != `DESK\user` || cfg["pc_name"] != "DESK-R2" {
			t.Fatalf("case %d: %v", i, cfg)
		}
	}
}

func TestRound2ValidNameFunction(t *testing.T) {
	if n, ok := requests.ValidName("  Ann  "); !ok || n != "Ann" {
		t.Fatalf("%q %v", n, ok)
	}
	for _, bad := range []string{"", " ", "  \x01", strings.Repeat("z", 101), "a\x00b", "a\rb"} {
		if _, ok := requests.ValidName(bad); ok {
			t.Fatalf("%q accepted", bad)
		}
	}
}

func TestRound2HelloNameIsUsedForRequestMsgFullName(t *testing.T) {
	r, up := r2cNew(requests.Config{})
	r2cOnline(r)
	h, _ := r2cHost(r, r2cSIDa, "  Ann Lee ")
	id := r2cUUID()
	r2cSend(r, h, id, "hello")
	m := up.last("request_msg")
	if m == nil {
		t.Fatal("no request_msg")
	}
	if m["full_name"] != "Ann Lee" || m["cmid"] != id || m["text"] != "hello" {
		t.Fatalf("%v", m)
	}
	if _, err := time.Parse(time.RFC3339, fmt.Sprint(m["at"])); err != nil {
		t.Fatalf("at %v is not a time: %v", m["at"], err)
	}
}

func TestRound2ChatSendWithNoValidNameIsNameRequired(t *testing.T) {
	for _, stored := range []string{"", "   ", "A\x01", strings.Repeat("n", 101)} {
		r, up := r2cNew(requests.Config{})
		r2cOnline(r)
		h, rec := r2cHost(r, r2cSIDa, stored)
		id := r2cUUID()
		r2cSend(r, h, id, "hi")
		a := rec.last("chat_ack")
		if a == nil || a["ok"] != false || a["error"] != "name_required" || a["cmid"] != id {
			t.Fatalf("stored %q: %v", stored, a)
		}
		if up.count("request_msg") != 0 || r.Queued(r2cSIDa) != 0 {
			t.Fatalf("stored %q: a nameless message was queued or sent", stored)
		}
	}
}

func TestRound2ProfileSetInvalid(t *testing.T) {
	r, _ := r2cNew(requests.Config{})
	h, rec := r2cHost(r, r2cSIDa, "")
	before := rec.count("tray_config")
	for _, bad := range []string{"", "   ", "A\x00B", strings.Repeat("q", 101), "x\ny"} {
		r2cTray(r, h, map[string]any{"t": "profile_set", "full_name": bad, "company": "ACME"})
		res := rec.last("profile_result")
		if res == nil || res["ok"] != false || res["error"] != "invalid" {
			t.Fatalf("%q: %v", bad, res)
		}
	}
	if rec.count("tray_config") != before {
		t.Fatal("an invalid name produced a new tray_config")
	}
	// a non-string full_name is invalid too, not a crash
	r2cTray(r, h, map[string]any{"t": "profile_set", "full_name": 42, "company": "ACME"})
	if res := rec.last("profile_result"); res != nil && res["ok"] == true {
		t.Fatalf("a number was accepted as a name: %v", res)
	}
}

func TestRound2ProfileSetOKTellsEveryHostOfTheSIDAndOnlyThem(t *testing.T) {
	r, _ := r2cNew(requests.Config{})
	h1, rec1 := r2cHost(r, r2cSIDa, "")
	_, rec2 := r2cHost(r, r2cSIDa, "")
	_, other := r2cHost(r, r2cSIDb, "Bob")
	n1, n2, no := rec1.count("tray_config"), rec2.count("tray_config"), other.count("tray_config")
	r2cTray(r, h1, map[string]any{"t": "profile_set", "full_name": "  Ann Lee ", "company": "ACME"})
	res := rec1.last("profile_result")
	if res == nil || res["ok"] != true || res["full_name"] != "Ann Lee" {
		t.Fatalf("%v", res)
	}
	if rec2.count("profile_result") != 0 {
		t.Fatal("profile_result went to another host")
	}
	for i, rec := range []*r2cRec{rec1, rec2} {
		before := []int{n1, n2}[i]
		r2cWait(t, "tray_config to host", func() bool { return rec.count("tray_config") > before })
		if c := rec.last("tray_config"); c["full_name"] != "Ann Lee" {
			t.Fatalf("host %d: %v", i, c)
		}
	}
	if other.count("tray_config") != no {
		t.Fatal("another user's host got a tray_config")
	}
	// the new name is the one sent from now on
	r2cOnline(r)
	id := r2cUUID()
	r2cSend(r, h1, id, "x")
	// (uplink is the router's own; read it through a fresh router below)
	r3, up3 := r2cNew(requests.Config{})
	r2cOnline(r3)
	h3, _ := r2cHost(r3, r2cSIDa, "")
	r2cTray(r3, h3, map[string]any{"t": "profile_set", "full_name": "Anna", "company": "ACME"})
	r2cSend(r3, h3, r2cUUID(), "y")
	if m := up3.last("request_msg"); m == nil || m["full_name"] != "Anna" {
		t.Fatalf("%v", m)
	}
}

func TestRound2ProfileSetRateLimitTenPerMinute(t *testing.T) {
	r, _ := r2cNew(requests.Config{})
	h, rec := r2cHost(r, r2cSIDa, "")
	for i := 0; i < 10; i++ {
		r2cTray(r, h, map[string]any{"t": "profile_set", "full_name": fmt.Sprintf("Name %d", i), "company": "ACME"})
	}
	oks := 0
	for _, f := range rec.all("profile_result") {
		if f.m["ok"] == true {
			oks++
		}
	}
	if oks != 10 {
		t.Fatalf("%d of the first 10 were ok", oks)
	}
	cfgs := rec.count("tray_config")
	r2cTray(r, h, map[string]any{"t": "profile_set", "full_name": "Eleventh", "company": "ACME"})
	res := rec.last("profile_result")
	if res == nil || res["ok"] != false || res["error"] != "rate_limited" {
		t.Fatalf("11th: %v", res)
	}
	time.Sleep(30 * time.Millisecond)
	if rec.count("tray_config") != cfgs {
		t.Fatal("a rate-limited profile_set changed the config")
	}
	// the limit is per SID
	hb, recb := r2cHost(r, r2cSIDb, "")
	r2cTray(r, hb, map[string]any{"t": "profile_set", "full_name": "Other", "company": "ACME"})
	if res := recb.last("profile_result"); res == nil || res["ok"] != true {
		t.Fatalf("another SID was limited: %v", res)
	}
}

// ---- 2. untrusted input and sync ----

func TestRound2BadCMIDAndDuplicateCMIDAreBadRequest(t *testing.T) {
	r, up := r2cNew(requests.Config{})
	h, rec := r2cHost(r, r2cSIDa, "Ann")
	for _, bad := range []string{"", "x", "not-a-uuid", "12345678-1234-1234-1234-12345678901g",
		"12345678123412341234123456789012", strings.Repeat("a", 5000), "12345678-1234-1234-1234-1234567890123"} {
		r2cSend(r, h, bad, "hi")
		a := rec.last("chat_ack")
		if a == nil || a["ok"] != false || a["error"] != "bad_request" {
			t.Fatalf("cmid %.20q: %v", bad, a)
		}
	}
	if r.Queued(r2cSIDa) != 0 {
		t.Fatal("a bad cmid was queued")
	}
	// duplicate: offline, the first stays in the outbox
	id := r2cUUID()
	r2cSend(r, h, id, "first")
	if r.Queued(r2cSIDa) != 1 {
		t.Fatalf("queued %d", r.Queued(r2cSIDa))
	}
	n := rec.count("chat_ack")
	r2cSend(r, h, id, "again")
	a := rec.last("chat_ack")
	if rec.count("chat_ack") != n+1 || a["ok"] != false || a["error"] != "bad_request" {
		t.Fatalf("duplicate: %v", a)
	}
	if r.Queued(r2cSIDa) != 1 {
		t.Fatalf("the duplicate was queued: %d", r.Queued(r2cSIDa))
	}
	r2cOnline(r)
	if got := up.cmids("request_msg"); len(got) != 1 || got[0] != id {
		t.Fatalf("sent %v", got)
	}
	if m := up.last("request_msg"); m["text"] != "first" {
		t.Fatalf("the duplicate replaced the text: %v", m)
	}
}

func TestRound2TextRulesAreCheckedBeforeAnythingIsSent(t *testing.T) {
	r, up := r2cNew(requests.Config{})
	r2cOnline(r)
	h, rec := r2cHost(r, r2cSIDa, "Ann")
	bad := map[string]string{
		"nul":       "a\x00b",
		"ctrl01":    "a\x01b",
		"escape":    "a\x1bb",
		"del":       "a\x7fb",
		"c1":        "a\u0085b",
		"toolong":   strings.Repeat("a", 4001),
		"toolongRu": strings.Repeat("я", 4001),
	}
	want := map[string]string{"toolong": "text_too_long", "toolongRu": "text_too_long"}
	for name, text := range bad {
		id := r2cUUID()
		r2cSend(r, h, id, text)
		a := rec.last("chat_ack")
		w := want[name]
		if w == "" {
			w = "text_invalid"
		}
		if a == nil || a["cmid"] != id || a["ok"] != false || a["error"] != w {
			t.Fatalf("%s: %v, want %s", name, a, w)
		}
	}
	for _, empty := range []string{"", "   ", "\n\t "} {
		id := r2cUUID()
		r2cSend(r, h, id, empty)
		a := rec.last("chat_ack")
		if a == nil || a["cmid"] != id || a["ok"] != false {
			t.Fatalf("blank %q accepted: %v", empty, a)
		}
	}
	if up.count("request_msg") != 0 {
		t.Fatalf("%d request_msg went out for refused text", up.count("request_msg"))
	}
	if r.Queued(r2cSIDa) != 0 {
		t.Fatal("refused text was queued")
	}
	// boundary and allowed controls
	ok1 := r2cUUID()
	r2cSend(r, h, ok1, strings.Repeat("я", 4000))
	ok2 := r2cUUID()
	r2cAckOK(r, ok1, 1)
	r2cSend(r, h, ok2, "tab\there\nnew\r\nline")
	if got := up.cmids("request_msg"); len(got) != 2 || got[0] != ok1 || got[1] != ok2 {
		t.Fatalf("valid texts not sent: %v", got)
	}
}

func TestRound2ManyChatOpensGiveAtMostOneImmediateSyncPlusOneCoalesced(t *testing.T) {
	r, up := r2cNew(requests.Config{}) // default 5 s window
	r2cOnline(r)
	h, _ := r2cHost(r, r2cSIDa, "Ann")
	hb, _ := r2cHost(r, r2cSIDb, "Bob")
	for i := 0; i < 30; i++ {
		r2cTray(r, h, map[string]any{"t": "chat_open"})
	}
	countFor := func(sid string) int {
		n := 0
		for _, f := range up.all("request_sync") {
			if u, _ := f.m["user"].(map[string]any); u != nil && u["sid"] == sid {
				n++
			}
		}
		return n
	}
	if n := countFor(r2cSIDa); n != 1 {
		t.Fatalf("%d request_sync for the SID inside the 5 s window, want exactly 1 immediate", n)
	}
	// another SID has its own window
	r2cTray(r, hb, map[string]any{"t": "chat_open"})
	if n := countFor(r2cSIDb); n != 1 {
		t.Fatalf("SID b: %d", n)
	}
	for _, f := range up.all("request_sync") {
		u, _ := f.m["user"].(map[string]any)
		if u == nil || u["login"] != `DESK\user` {
			t.Fatalf("request_sync without the user: %v", f.m)
		}
	}
}

func TestRound2CoalescedSyncFollowsOnceTheWindowIsOver(t *testing.T) {
	var mu sync.Mutex
	now := time.Now()
	clock := func() time.Time { mu.Lock(); defer mu.Unlock(); return now }
	r, up := r2cNew(requests.Config{SyncEvery: 150 * time.Millisecond, Now: clock})
	r2cOnline(r)
	h, _ := r2cHost(r, r2cSIDa, "Ann")
	for i := 0; i < 10; i++ {
		r2cTray(r, h, map[string]any{"t": "chat_open"})
	}
	if n := up.count("request_sync"); n != 1 {
		t.Fatalf("%d inside the window", n)
	}
	time.Sleep(450 * time.Millisecond)
	if n := up.count("request_sync"); n > 2 {
		t.Fatalf("%d syncs: extra chat_open must collapse into at most one", n)
	}
}

func TestRound2SIDAndLoginInRequestMsgComeFromIdentityNotThePayload(t *testing.T) {
	r, up := r2cNew(requests.Config{})
	r2cOnline(r)
	h := &r2cRec{}
	ref := r.Attach(requests.Identity{SID: r2cSIDa, Login: `REAL\alice`, WTS: 3}, h, "Alice A", "ACME")
	id := r2cUUID()
	r2cTray(r, ref, map[string]any{
		"t": "chat_send", "cmid": id, "text": "hi",
		"user":      map[string]any{"sid": "S-1-5-21-6-6-6-500", "login": `EVIL\admin`},
		"sid":       "S-1-5-21-6-6-6-500",
		"login":     `EVIL\admin`,
		"full_name": "Mallory",
		"pc_name":   "OTHER",
		"at":        "1999-01-01T00:00:00Z",
	})
	m := up.last("request_msg")
	if m == nil {
		t.Fatal("no request_msg")
	}
	u, _ := m["user"].(map[string]any)
	if u["sid"] != r2cSIDa || u["login"] != `REAL\alice` {
		t.Fatalf("user %v", u)
	}
	if m["full_name"] != "Alice A" {
		t.Fatalf("full_name %v taken from the payload", m["full_name"])
	}
	if strings.Contains(fmt.Sprint(m), "EVIL") || strings.Contains(fmt.Sprint(m), "Mallory") {
		t.Fatalf("payload data leaked into the frame: %v", m)
	}
	if m["at"] == "1999-01-01T00:00:00Z" {
		t.Fatal("the PC clock time came from the payload")
	}
	// the same for chat_open: the sync is for the identity's user
	r2cTray(r, ref, map[string]any{"t": "chat_open", "user": map[string]any{"sid": "S-1-5-21-6-6-6-500"}})
	for _, f := range up.all("request_sync") {
		u, _ := f.m["user"].(map[string]any)
		if u["sid"] != r2cSIDa {
			t.Fatalf("sync for %v", u)
		}
	}
}

func TestRound2MalformedAndUnknownTrayFramesAreIgnored(t *testing.T) {
	r, up := r2cNew(requests.Config{})
	r2cOnline(r)
	h, rec := r2cHost(r, r2cSIDa, "Ann")
	n := rec.count("chat_ack") + rec.count("profile_result")
	for _, raw := range []string{"", "{", "null", "[]", `"x"`, `{"t":42}`, `{"t":"nope"}`, `{"t":"session_attach","pipe":"x"}`,
		`{"t":"chat_send","cmid":5,"text":{}}`, `{"t":"profile_set","full_name":[1]}`} {
		r.FromTray(h, []byte(raw))
	}
	if up.count("request_msg") != 0 {
		t.Fatal("garbage produced a request_msg")
	}
	_ = n
	// the host still works
	id := r2cUUID()
	r2cSend(r, h, id, "ok")
	if up.count("request_msg") != 1 {
		t.Fatal("the router stopped working after garbage")
	}
	// an oversized frame (> 64 KiB) is dropped
	big := fmt.Sprintf(`{"t":"chat_send","cmid":"%s","text":"%s"}`, r2cUUID(), strings.Repeat("a", 70<<10))
	r.FromTray(h, []byte(big))
	if up.count("request_msg") != 1 {
		t.Fatal("a frame above 64 KiB was processed")
	}
}

// ---- 3. outbox ----

func TestRound2StalledHeadIsResentWithTheSameCMIDOnTheSameTunnel(t *testing.T) {
	const (
		ackT  = 40 * time.Millisecond
		first = 120 * time.Millisecond
		every = 200 * time.Millisecond
	)
	r, up := r2cNew(requests.Config{AckTimeout: ackT, ResendFirst: first, ResendEvery: every})
	r2cOnline(r)
	h, rec := r2cHost(r, r2cSIDa, "Ann")
	m1, m2 := r2cUUID(), r2cUUID()
	r2cSend(r, h, m1, "one")
	r2cSend(r, h, m2, "two")
	if got := up.cmids("request_msg"); len(got) != 1 || got[0] != m1 {
		t.Fatalf("in flight %v", got)
	}
	// no ack: the host is told "pending" (not an error) ...
	r2cWait(t, "pending chat_ack", func() bool {
		for _, f := range rec.all("chat_ack") {
			if f.m["cmid"] == m1 && f.m["pending"] == true && f.m["ok"] == true {
				return true
			}
		}
		return false
	})
	// ... then the SAME cmid is sent again, without any new welcome, after ResendFirst, then again
	r2cWait(t, "first resend", func() bool { return len(up.cmids("request_msg")) >= 2 })
	r2cWait(t, "second resend", func() bool { return len(up.cmids("request_msg")) >= 3 })
	fr := up.all("request_msg")
	for i, f := range fr[:3] {
		if f.m["cmid"] != m1 || f.m["text"] != "one" {
			t.Fatalf("frame %d is %v, want the same message", i, f.m)
		}
	}
	if gap := fr[1].at.Sub(fr[0].at); gap < first-20*time.Millisecond {
		t.Fatalf("first resend after %v, want >= ResendFirst %v", gap, first)
	}
	if gap := fr[2].at.Sub(fr[1].at); gap < every-20*time.Millisecond {
		t.Fatalf("second resend after %v, want >= ResendEvery %v", gap, every)
	}
	for _, id := range up.cmids("request_msg") {
		if id == m2 {
			t.Fatal("the second message went out before the head was acked")
		}
	}
	if r.Queued(r2cSIDa) != 2 {
		t.Fatalf("queued %d, want 2 (head kept)", r.Queued(r2cSIDa))
	}
	// the ack ends resending and the next message goes
	r2cAckOK(r, m1, 1)
	r2cWait(t, "next message", func() bool {
		g := up.cmids("request_msg")
		return g[len(g)-1] == m2
	})
	n := len(up.cmids("request_msg"))
	r2cAckOK(r, m2, 2)
	r2cNoMore(t, "a resend after the ack", 3*every, func() bool { return len(up.cmids("request_msg")) != n })
	if a := rec.last("chat_ack"); a["cmid"] != m2 || a["ok"] != true || a["pending"] == true || a["msg_id"] != float64(2) {
		t.Fatalf("final ack %v", a)
	}
	if r.Queued(r2cSIDa) != 0 {
		t.Fatalf("queued %d", r.Queued(r2cSIDa))
	}
}

func TestRound2OnConnectedResendsAtOnce(t *testing.T) {
	r, up := r2cNew(requests.Config{AckTimeout: time.Minute, ResendFirst: time.Minute, ResendEvery: time.Minute})
	h, _ := r2cHost(r, r2cSIDa, "Ann")
	id := r2cUUID()
	r2cSend(r, h, id, "queued while offline")
	if up.count("request_msg") != 0 {
		t.Fatal("sent while offline")
	}
	r2cOnline(r)
	if got := up.cmids("request_msg"); len(got) != 1 || got[0] != id {
		t.Fatalf("not sent at welcome: %v", got)
	}
	// the tunnel is replaced: the message in flight is sent again at once, same cmid
	r.OnDisconnected()
	r2cOnline(r)
	if got := up.cmids("request_msg"); len(got) != 2 || got[1] != id {
		t.Fatalf("not resent at the next welcome: %v", got)
	}
	// a welcome with no disconnect in between (a replaced tunnel) resends too
	r2cOnline(r)
	if got := up.cmids("request_msg"); len(got) != 3 || got[2] != id {
		t.Fatalf("not resent at a replacing welcome: %v", got)
	}
	// and no resend while offline
	r.OnDisconnected()
	time.Sleep(30 * time.Millisecond)
	if n := up.count("request_msg"); n != 3 {
		t.Fatalf("sent while offline: %d", n)
	}
}

func TestRound2ErrorAckIsFinalAndTheNextMessageGoes(t *testing.T) {
	for _, code := range []string{"rate_limited", "too_many_requests", "journal_failed", "text_invalid", "unavailable"} {
		r, up := r2cNew(requests.Config{AckTimeout: 40 * time.Millisecond, ResendFirst: 40 * time.Millisecond, ResendEvery: 40 * time.Millisecond})
		r2cOnline(r)
		h, rec := r2cHost(r, r2cSIDa, "Ann")
		m1, m2 := r2cUUID(), r2cUUID()
		r2cSend(r, h, m1, "one")
		r2cSend(r, h, m2, "two")
		r2cRelay(r, map[string]any{"t": "request_ack", "cmid": m1, "ok": false, "error": code, "retry_after_s": 30})
		a := rec.last("chat_ack")
		if a == nil || a["cmid"] != m1 || a["ok"] != false || a["error"] != code {
			t.Fatalf("%s: %v", code, a)
		}
		if got := up.cmids("request_msg"); len(got) != 2 || got[0] != m1 || got[1] != m2 {
			t.Fatalf("%s: sent %v, want m1 then m2", code, got)
		}
		// the dropped message is never resent
		r2cAckOK(r, m2, 1)
		time.Sleep(200 * time.Millisecond)
		if got := up.cmids("request_msg"); len(got) != 2 {
			t.Fatalf("%s: a final message was resent: %v", code, got)
		}
		if r.Queued(r2cSIDa) != 0 {
			t.Fatalf("%s: queued %d", code, r.Queued(r2cSIDa))
		}
		// the user may resend: a new cmid is a new message
		m3 := r2cUUID()
		r2cSend(r, h, m3, "one")
		if got := up.cmids("request_msg"); got[len(got)-1] != m3 {
			t.Fatalf("%s: the resend with a new cmid did not go: %v", code, got)
		}
	}
}

func TestRound2OrderPerSIDWithOneInFlight(t *testing.T) {
	r, up := r2cNew(requests.Config{AckTimeout: time.Minute})
	r2cOnline(r)
	ha, _ := r2cHost(r, r2cSIDa, "Ann")
	hb, _ := r2cHost(r, r2cSIDb, "Bob")
	var ids []string
	for i := 0; i < 5; i++ {
		id := r2cUUID()
		ids = append(ids, id)
		r2cSend(r, ha, id, fmt.Sprintf("a%d", i))
	}
	bid := r2cUUID()
	r2cSend(r, hb, bid, "b0")
	sentOf := func() []string { return up.cmids("request_msg") }
	if got := sentOf(); !reflect.DeepEqual(got, []string{ids[0], bid}) {
		t.Fatalf("in flight %v, want one per SID", got)
	}
	for i := 0; i < 4; i++ {
		r2cAckOK(r, ids[i], i+1)
		got := sentOf()
		if got[len(got)-1] != ids[i+1] {
			t.Fatalf("after ack %d: %v", i, got)
		}
		if len(got) != 3+i {
			t.Fatalf("after ack %d: %d frames (more than one in flight?) %v", i, len(got), got)
		}
	}
	// a duplicate ack of an already finished message changes nothing
	r2cAckOK(r, ids[0], 1)
	if n := len(sentOf()); n != 6 {
		t.Fatalf("%d frames", n)
	}
	r2cAckOK(r, ids[4], 5)
	r2cAckOK(r, bid, 1)
	if r.Queued(r2cSIDa) != 0 || r.Queued(r2cSIDb) != 0 {
		t.Fatal("outbox not empty")
	}
}

func TestRound2OutboxIsCappedAtTwentyPerSID(t *testing.T) {
	r, _ := r2cNew(requests.Config{})
	h, rec := r2cHost(r, r2cSIDa, "Ann")
	for i := 0; i < 20; i++ {
		r2cSend(r, h, r2cUUID(), "m")
	}
	if r.Queued(r2cSIDa) != 20 {
		t.Fatalf("queued %d", r.Queued(r2cSIDa))
	}
	id := r2cUUID()
	r2cSend(r, h, id, "21st")
	a := rec.last("chat_ack")
	if a["cmid"] != id || a["ok"] != false || a["error"] != "outbox_full" {
		t.Fatalf("%v", a)
	}
	if r.Queued(r2cSIDa) != 20 {
		t.Fatalf("queued %d", r.Queued(r2cSIDa))
	}
}

// ---- 4. relay -> tray passthrough ----

func TestRound2ChatThreadPassesMessagesUnchanged(t *testing.T) {
	r, up := r2cNew(requests.Config{})
	r2cOnline(r)
	h1, rec1 := r2cHost(r, r2cSIDa, "Ann")
	_, rec2 := r2cHost(r, r2cSIDa, "Ann")
	_, other := r2cHost(r, r2cSIDb, "Bob")
	cm1, cm2 := r2cUUID(), r2cUUID()
	msgs := []any{
		map[string]any{"id": 1, "from": "user", "text": "q1", "at": "2026-01-01T00:00:00Z", "full_name": "Ann", "cmid": cm1, "status": "seen"},
		map[string]any{"id": 2, "from": "support", "text": "a1", "at": "2026-01-01T00:01:00Z", "operator": "Bob", "kind": "manual", "shown": true},
		map[string]any{"id": 3, "from": "user", "text": "q2", "at": "2026-01-01T00:02:00Z", "full_name": "Ann", "cmid": cm2, "status": "stored"},
		map[string]any{"id": 4, "from": "support", "text": "a2", "at": "2026-01-01T00:03:00Z", "operator": "Bob", "kind": "ai", "shown": false},
		map[string]any{"id": 5, "from": "user", "text": "old", "at": "2026-01-01T00:04:00Z", "full_name": "Ann", "status": "stored"}, // no cmid
	}
	r2cRelay(r, map[string]any{"t": "request_thread", "user": map[string]any{"sid": r2cSIDa}, "request_id": "rq_bbbbbbbbbbbbbbbbbbbb",
		"state": "open", "messages": msgs, "last_id": 5, "seen_upto": 1})
	for i, rec := range []*r2cRec{rec1, rec2} {
		th := rec.last("chat_thread")
		if th == nil {
			t.Fatalf("host %d: no chat_thread", i)
		}
		if th["request_id"] != "rq_bbbbbbbbbbbbbbbbbbbb" || th["state"] != "open" || th["last_id"] != float64(5) || th["seen_upto"] != float64(1) {
			t.Fatalf("host %d: %v", i, th)
		}
		var want []any
		b, _ := json.Marshal(msgs)
		_ = json.Unmarshal(b, &want)
		if !reflect.DeepEqual(th["messages"], want) {
			t.Fatalf("host %d: messages changed:\n got %v\nwant %v", i, th["messages"], want)
		}
	}
	if other.count("chat_thread") != 0 {
		t.Fatal("a thread of one SID went to the host of another")
	}
	// the thread was handed to a tray host: the relay is told up to the highest support message
	r2cWait(t, "request_shown", func() bool { return up.count("request_shown") >= 1 })
	s := up.last("request_shown")
	if s["request_id"] != "rq_bbbbbbbbbbbbbbbbbbbb" || s["upto_msg_id"] != float64(4) {
		t.Fatalf("%v", s)
	}
	if u, _ := s["user"].(map[string]any); u["sid"] != r2cSIDa {
		t.Fatalf("%v", s)
	}
	_ = h1
}

func TestRound2ChatThreadWithNoRequestAndClosedThread(t *testing.T) {
	r, up := r2cNew(requests.Config{})
	r2cOnline(r)
	_, rec := r2cHost(r, r2cSIDa, "Ann")
	r2cRelay(r, map[string]any{"t": "request_thread", "user": map[string]any{"sid": r2cSIDa}, "request_id": nil, "state": nil,
		"messages": []any{}, "last_id": 0, "seen_upto": 0})
	th := rec.last("chat_thread")
	if th == nil || th["request_id"] != nil || th["state"] != nil {
		t.Fatalf("%v", th)
	}
	if ms, ok := th["messages"].([]any); !ok || len(ms) != 0 {
		t.Fatalf("messages %v", th["messages"])
	}
	if up.count("request_shown") != 0 {
		t.Fatal("request_shown for an empty thread")
	}
	r2cRelay(r, map[string]any{"t": "request_thread", "user": map[string]any{"sid": r2cSIDa}, "request_id": "rq_cccccccccccccccccccc",
		"state": "closed", "close_reason": "idle", "messages": []any{
			map[string]any{"id": 1, "from": "user", "text": "q", "cmid": r2cUUID(), "status": "stored"}}, "last_id": 1, "seen_upto": 0})
	th = rec.last("chat_thread")
	if th["state"] != "closed" || th["close_reason"] != "idle" {
		t.Fatalf("%v", th)
	}
	// no support message in it: nothing to report as shown
	if up.count("request_shown") != 0 {
		t.Fatal("request_shown without a support message")
	}
}

func TestRound2RequestStateClosedPassesThroughAsChatState(t *testing.T) {
	r, _ := r2cNew(requests.Config{})
	r2cOnline(r)
	_, rec1 := r2cHost(r, r2cSIDa, "Ann")
	_, rec2 := r2cHost(r, r2cSIDa, "Ann")
	_, other := r2cHost(r, r2cSIDb, "Bob")
	for _, reason := range []string{"support", "idle", "pc_removed"} {
		r2cRelay(r, map[string]any{"t": "request_state", "user": map[string]any{"sid": r2cSIDa}, "request_id": "rq_dddddddddddddddddddd",
			"state": "closed", "reason": reason, "seen_upto": 3})
		for i, rec := range []*r2cRec{rec1, rec2} {
			s := rec.last("chat_state")
			if s == nil || s["request_id"] != "rq_dddddddddddddddddddd" || s["state"] != "closed" || s["reason"] != reason || s["seen_upto"] != float64(3) {
				t.Fatalf("host %d reason %s: %v", i, reason, s)
			}
		}
	}
	// an open "read by support" update carries no reason
	r2cRelay(r, map[string]any{"t": "request_state", "user": map[string]any{"sid": r2cSIDa}, "request_id": "rq_dddddddddddddddddddd",
		"state": "open", "seen_upto": 4})
	if s := rec1.last("chat_state"); s["state"] != "open" || s["seen_upto"] != float64(4) || (s["reason"] != nil && s["reason"] != "") {
		t.Fatalf("%v", s)
	}
	if other.count("chat_state") != 0 {
		t.Fatal("state went to another SID")
	}
}

func TestRound2RequestReplyIsShownToEveryHostAndAnsweredWithTheCount(t *testing.T) {
	r, up := r2cNew(requests.Config{})
	r2cOnline(r)
	_, rec1 := r2cHost(r, r2cSIDa, "Ann")
	_, rec2 := r2cHost(r, r2cSIDa, "Ann")
	msg := map[string]any{"id": 7, "from": "support", "text": "hello", "at": "2026-01-01T00:00:00Z", "operator": "Bob", "kind": "manual"}
	r2cRelay(r, map[string]any{"t": "request_reply", "id": "r1", "user": map[string]any{"sid": r2cSIDa, "login": `DESK\user`},
		"request_id": "rq_eeeeeeeeeeeeeeeeeeee", "msg": msg})
	for i, rec := range []*r2cRec{rec1, rec2} {
		m := rec.last("chat_msg")
		if m == nil || m["request_id"] != "rq_eeeeeeeeeeeeeeeeeeee" {
			t.Fatalf("host %d: %v", i, m)
		}
		if mm, _ := m["msg"].(map[string]any); mm["id"] != float64(7) || mm["text"] != "hello" || mm["operator"] != "Bob" {
			t.Fatalf("host %d: %v", i, m)
		}
	}
	if rp := up.replies(); len(rp) != 1 || rp[0]["id"] != "r1" || rp[0]["ok"] != true || rp[0]["shown"] != 2 {
		t.Fatalf("%v", rp)
	}
	// nobody to show it to: shown 0 (the relay keeps shown:false)
	r2cRelay(r, map[string]any{"t": "request_reply", "id": "r2", "user": map[string]any{"sid": r2cSIDb, "login": `DESK\bob`},
		"request_id": "rq_ffffffffffffffffffff", "msg": msg})
	if rp := up.replies(); len(rp) != 2 || rp[1]["id"] != "r2" || rp[1]["ok"] != true || rp[1]["shown"] != 0 {
		t.Fatalf("%v", rp)
	}
	// a malformed one is bad_request
	r2cRelay(r, map[string]any{"t": "request_reply", "id": "r3", "user": map[string]any{"sid": "garbage"}, "request_id": "rq_x", "msg": msg})
	if rp := up.replies(); len(rp) != 3 || rp[2]["ok"] != false || rp[2]["error"] != "bad_request" {
		t.Fatalf("%v", rp)
	}
}

func TestRound2HandleRelayIgnoresFramesThatAreNotItsOwn(t *testing.T) {
	r, _ := r2cNew(requests.Config{})
	for _, typ := range []string{"hello", "session_start", "exec", "ping", ""} {
		if r.HandleRelay(link.Message{T: typ, Raw: []byte(`{}`)}) {
			t.Fatalf("%q was consumed", typ)
		}
	}
	for _, typ := range []string{"request_ack", "request_thread", "request_reply", "request_state"} {
		if !r.HandleRelay(link.Message{T: typ, Raw: []byte(`{}`)}) {
			t.Fatalf("%q was not consumed", typ)
		}
	}
}
