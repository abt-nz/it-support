// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package requests_test

// The tray "Компания" field (design: support requests as bot topics, section 12 / PROTOCOL.md request_msg.company):
// ValidCompany, the company in tray_hello / tray_config / profile_set / profile_result, the local company_required
// refusal and the company captured at chat_send time. Written from the design only, with their own fakes.

import (
	"encoding/json"
	"strings"
	"sync"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/requests"
)

const (
	ccSIDa = "S-1-5-21-111-222-333-2001"
	ccSIDb = "S-1-5-21-111-222-333-2002"
)

type ccHost struct {
	mu   sync.Mutex
	msgs []map[string]any
}

func (h *ccHost) Send(v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	var m map[string]any
	if err := json.Unmarshal(b, &m); err != nil {
		return err
	}
	h.mu.Lock()
	h.msgs = append(h.msgs, m)
	h.mu.Unlock()
	return nil
}

// take removes and returns the frames of type t.
func (h *ccHost) take(t string) []map[string]any {
	h.mu.Lock()
	defer h.mu.Unlock()
	var out, rest []map[string]any
	for _, m := range h.msgs {
		if m["t"] == t {
			out = append(out, m)
		} else {
			rest = append(rest, m)
		}
	}
	h.msgs = rest
	return out
}

type ccUp struct {
	ccHost
}

func (u *ccUp) Reply(id string, f map[string]any) error { return nil }
func (u *ccUp) ReplyError(id, code string) error        { return nil }

type ccEnv struct {
	r  *requests.Router
	up *ccUp
}

func ccNew() *ccEnv {
	u := &ccUp{}
	return &ccEnv{r: requests.New(requests.Config{Up: u, PCName: "PC1", SyncEvery: -1}), up: u}
}

func (e *ccEnv) online() {
	e.r.OnConnected(link.Welcome{Features: []string{link.FeatureSupportRequests}})
}

func (e *ccEnv) attach(sid string, wts uint32, name, company string) (*requests.HostRef, *ccHost) {
	h := &ccHost{}
	ref := e.r.Attach(requests.Identity{SID: sid, Login: `PC\u` + sid[len(sid)-4:], WTS: wts}, h, name, company)
	return ref, h
}

func (e *ccEnv) fromTray(ref *requests.HostRef, v any) {
	b, _ := json.Marshal(v)
	e.r.FromTray(ref, b)
}

func ccUUID(n string) string {
	// a valid cmid: 36-char uuid form
	pad := strings.Repeat("0", 12-len(n)) + n
	return "11111111-2222-4333-8444-" + pad
}

func ccAck(e *ccEnv, cmid, rid string, msgID int) {
	b, _ := json.Marshal(map[string]any{"t": "request_ack", "cmid": cmid, "ok": true, "request_id": rid, "msg_id": msgID,
		"at": "2026-01-01T00:00:00Z", "opened": msgID == 1, "state": "open"})
	e.r.HandleRelay(link.Message{T: "request_ack", Raw: b})
}

func TestCompany_ValidCompanyTable(t *testing.T) {
	type tc struct {
		in   string
		want string
		ok   bool
	}
	cases := []tc{
		{"ООО Ромашка", "ООО Ромашка", true},
		{"  ООО Ромашка \t", "ООО Ромашка", true},
		{"A", "A", true},
		{"", "", false},
		{"    ", "", false},
		{"\n\t", "", false},
		{strings.Repeat("я", 100), strings.Repeat("я", 100), true},
		{strings.Repeat("я", 101), "", false},
		{"  " + strings.Repeat("a", 100) + "  ", strings.Repeat("a", 100), true},
		{"a\tb", "", false},
		{"a\nb", "", false},
		{"a\x00b", "", false},
		{"a\x07b", "", false},
		{"a\x7fb", "", false},
		{"bad\xffutf8", "", false},
		{"Acme, Inc. (\"Тест\")", "Acme, Inc. (\"Тест\")", true},
	}
	for _, c := range cases {
		got, ok := requests.ValidCompany(c.in)
		if ok != c.ok || got != c.want {
			t.Errorf("ValidCompany(%q) = %q, %v; want %q, %v", c.in, got, ok, c.want, c.ok)
		}
	}
	if requests.MaxCompanyRunes != 100 {
		t.Errorf("MaxCompanyRunes = %d", requests.MaxCompanyRunes)
	}
	if requests.ErrCompanyRequired != "company_required" {
		t.Errorf("ErrCompanyRequired = %q", requests.ErrCompanyRequired)
	}
}

func TestCompany_AttachStoredCompanyGoesIntoTrayConfig(t *testing.T) {
	e := ccNew()
	_, h := e.attach(ccSIDa, 1, "Ann Lee", "  ООО Ромашка ")
	c := h.take("tray_config")
	if len(c) != 1 || c[0]["full_name"] != "Ann Lee" || c[0]["company"] != "ООО Ромашка" {
		t.Fatalf("tray_config %v", c)
	}
	// an upgraded user: a name and no company -> company null
	_, h2 := e.attach(ccSIDb, 2, "Bob", "")
	c = h2.take("tray_config")
	if len(c) != 1 || c[0]["full_name"] != "Bob" || c[0]["company"] != nil {
		t.Fatalf("name without company: %v", c)
	}
	if _, ok := c[0]["company"]; !ok {
		t.Fatalf("company key must be present (null): %v", c[0])
	}
	// an invalid stored company is reported as null, never passed on
	for _, bad := range []string{"   ", "a\x07b", strings.Repeat("x", 101), "bad\xff"} {
		e2 := ccNew()
		_, h3 := e2.attach(ccSIDa, 1, "Ann", bad)
		c = h3.take("tray_config")
		if len(c) != 1 || c[0]["company"] != nil || c[0]["full_name"] != "Ann" {
			t.Errorf("stored company %q: %v", bad, c)
		}
	}
	// nothing stored at all
	_, h4 := ccNew().attach(ccSIDa, 1, "", "")
	if c := h4.take("tray_config"); len(c) != 1 || c[0]["full_name"] != nil || c[0]["company"] != nil {
		t.Fatalf("empty profile: %v", c)
	}
}

func TestCompany_ProfileSetBothValidStoresAndFansOut(t *testing.T) {
	e := ccNew()
	e.online()
	ref1, h1 := e.attach(ccSIDa, 1, "", "")
	_, h2 := e.attach(ccSIDa, 2, "", "") // the same SID in another Windows session
	_, h3 := e.attach(ccSIDb, 3, "", "") // another user: must hear nothing
	h1.take("tray_config")
	h2.take("tray_config")
	h3.take("tray_config")
	e.fromTray(ref1, requests.ProfileSet{T: "profile_set", FullName: "  Ann Lee ", Company: " ООО Ромашка  "})
	r := h1.take("profile_result")
	if len(r) != 1 || r[0]["ok"] != true || r[0]["full_name"] != "Ann Lee" || r[0]["company"] != "ООО Ромашка" {
		t.Fatalf("profile_result %v", r)
	}
	for i, h := range []*ccHost{h1, h2} {
		c := h.take("tray_config")
		if len(c) != 1 || c[0]["full_name"] != "Ann Lee" || c[0]["company"] != "ООО Ромашка" {
			t.Fatalf("host %d tray_config %v", i+1, c)
		}
	}
	if c := h3.take("tray_config"); len(c) != 0 {
		t.Fatalf("another SID got a config: %v", c)
	}
}

func TestCompany_ProfileSetNeedsBothFields(t *testing.T) {
	bad := []requests.ProfileSet{
		{T: "profile_set", FullName: "Ann"}, // company missing (an older tray host)
		{T: "profile_set", FullName: "Ann", Company: ""},
		{T: "profile_set", FullName: "Ann", Company: "   "},
		{T: "profile_set", FullName: "Ann", Company: "a\x07b"},
		{T: "profile_set", FullName: "Ann", Company: strings.Repeat("я", 101)},
		{T: "profile_set", FullName: "", Company: "Acme"},
		{T: "profile_set", FullName: " \x07 ", Company: "Acme"},
		{T: "profile_set", FullName: strings.Repeat("я", 101), Company: "Acme"},
	}
	for i, ps := range bad {
		e := ccNew()
		e.online()
		ref, h := e.attach(ccSIDa, 1, "", "")
		h.take("tray_config")
		e.fromTray(ref, ps)
		r := h.take("profile_result")
		if len(r) != 1 || r[0]["ok"] != false || r[0]["error"] != "invalid" {
			t.Errorf("case %d %+v: %v", i, ps, r)
		}
		if c := h.take("tray_config"); len(c) != 0 {
			t.Errorf("case %d: an invalid profile changed the config: %v", i, c)
		}
		// nothing was stored: a send still reports the missing name
		e.fromTray(ref, requests.ChatSend{T: "chat_send", CMID: ccUUID("1"), Text: "hi"})
		if a := h.take("chat_ack"); len(a) != 1 || a[0]["error"] != "name_required" {
			t.Errorf("case %d: after an invalid profile %v", i, a)
		}
	}
	// an older tray host's raw JSON (no company key at all)
	e := ccNew()
	e.online()
	ref, h := e.attach(ccSIDa, 1, "", "")
	h.take("tray_config")
	e.r.FromTray(ref, []byte(`{"t":"profile_set","full_name":"Ann"}`))
	if r := h.take("profile_result"); len(r) != 1 || r[0]["ok"] != false || r[0]["error"] != "invalid" {
		t.Fatalf("old profile_set: %v", r)
	}
}

func TestCompany_ChatSendRefusedWithoutCompanyNameCheckedFirst(t *testing.T) {
	e := ccNew()
	e.online()
	ref, h := e.attach(ccSIDa, 1, "", "")
	h.take("tray_config")
	e.up.take("request_sync")
	e.fromTray(ref, requests.ChatSend{T: "chat_send", CMID: ccUUID("1"), Text: "hi"})
	if a := h.take("chat_ack"); len(a) != 1 || a[0]["ok"] != false || a[0]["error"] != "name_required" {
		t.Fatalf("neither name nor company: %v", a)
	}
	// a name and no company (an upgraded user)
	ref2, h2 := e.attach(ccSIDb, 2, "Ann", "")
	h2.take("tray_config")
	e.up.take("request_sync")
	e.fromTray(ref2, requests.ChatSend{T: "chat_send", CMID: ccUUID("2"), Text: "hi"})
	a := h2.take("chat_ack")
	if len(a) != 1 || a[0]["ok"] != false || a[0]["error"] != "company_required" || a[0]["cmid"] != ccUUID("2") {
		t.Fatalf("name without company: %v", a)
	}
	if m := e.up.take("request_msg"); len(m) != 0 {
		t.Fatalf("a message without a company reached the relay: %v", m)
	}
	// nothing was queued: after the company is saved the same send goes out at once
	e.fromTray(ref2, requests.ProfileSet{T: "profile_set", FullName: "Ann", Company: "Acme"})
	h2.take("profile_result")
	h2.take("tray_config")
	e.fromTray(ref2, requests.ChatSend{T: "chat_send", CMID: ccUUID("3"), Text: "hi"})
	if m := e.up.take("request_msg"); len(m) != 1 || m[0]["company"] != "Acme" || m[0]["full_name"] != "Ann" {
		t.Fatalf("request_msg %v", m)
	}
	if e.r.Queued(ccSIDb) != 1 {
		t.Fatalf("queued %d", e.r.Queued(ccSIDb))
	}
}

func TestCompany_RequestMsgCarriesTheCompanyCapturedAtSendTime(t *testing.T) {
	e := ccNew()
	e.online()
	ref, h := e.attach(ccSIDa, 1, "Ann", "Alpha")
	h.take("tray_config")
	e.up.take("request_sync")
	e.fromTray(ref, requests.ChatSend{T: "chat_send", CMID: ccUUID("1"), Text: "one"})
	e.fromTray(ref, requests.ChatSend{T: "chat_send", CMID: ccUUID("2"), Text: "two"}) // queued behind the first
	m := e.up.take("request_msg")
	if len(m) != 1 || m[0]["cmid"] != ccUUID("1") || m[0]["company"] != "Alpha" || m[0]["full_name"] != "Ann" {
		t.Fatalf("first request_msg %v", m)
	}
	// the user changes the profile while message 2 waits: message 2 keeps the values of its send time
	e.fromTray(ref, requests.ProfileSet{T: "profile_set", FullName: "Ann Lee", Company: "Beta"})
	h.take("profile_result")
	e.fromTray(ref, requests.ChatSend{T: "chat_send", CMID: ccUUID("3"), Text: "three"})
	ccAck(e, ccUUID("1"), "rq_1", 1)
	m = e.up.take("request_msg")
	if len(m) != 1 || m[0]["cmid"] != ccUUID("2") || m[0]["company"] != "Alpha" || m[0]["full_name"] != "Ann" {
		t.Fatalf("queued message must keep its company: %v", m)
	}
	ccAck(e, ccUUID("2"), "rq_1", 2)
	m = e.up.take("request_msg")
	if len(m) != 1 || m[0]["cmid"] != ccUUID("3") || m[0]["company"] != "Beta" || m[0]["full_name"] != "Ann Lee" {
		t.Fatalf("message sent after the change: %v", m)
	}
}

func TestCompany_OfflineQueuedMessageStillCarriesCompanyWhenResent(t *testing.T) {
	e := ccNew()
	ref, h := e.attach(ccSIDa, 1, "Ann", "Acme")
	h.take("tray_config")
	e.fromTray(ref, requests.ChatSend{T: "chat_send", CMID: ccUUID("1"), Text: "one"})
	if a := h.take("chat_ack"); len(a) != 1 || a[0]["pending"] != true {
		t.Fatalf("offline: %v", a)
	}
	e.online()
	m := e.up.take("request_msg")
	if len(m) != 1 || m[0]["company"] != "Acme" {
		t.Fatalf("%v", m)
	}
	// the tunnel drops and returns: the SAME cmid is resent with the same company
	e.r.OnDisconnected()
	e.r.OnConnected(link.Welcome{Features: []string{link.FeatureSupportRequests}})
	m = e.up.take("request_msg")
	if len(m) != 1 || m[0]["cmid"] != ccUUID("1") || m[0]["company"] != "Acme" {
		t.Fatalf("resend %v", m)
	}
}
