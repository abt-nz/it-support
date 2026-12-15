// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package contracttest

// The request_* frame shapes and the service <-> tray pipe messages of PROTOCOL.md "Support requests
// (PC user <-> support)", checked key by key against the contract's tables. Written from the contract only.

import (
	"encoding/json"
	"fmt"
	"regexp"
	"sort"
	"strings"
	"sync"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/requests"
)

const ctSID = "S-1-5-21-1000-2000-3000-1001"

type ctUplink struct {
	mu      sync.Mutex
	sent    []map[string]any
	replies []map[string]any
}

func (u *ctUplink) Send(v any) error {
	b, _ := json.Marshal(v)
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	u.mu.Lock()
	u.sent = append(u.sent, m)
	u.mu.Unlock()
	return nil
}
func (u *ctUplink) Reply(id string, f map[string]any) error {
	m := map[string]any{"id": id}
	for k, v := range f {
		m[k] = v
	}
	u.mu.Lock()
	u.replies = append(u.replies, m)
	u.mu.Unlock()
	return nil
}
func (u *ctUplink) ReplyError(id, code string) error {
	u.mu.Lock()
	u.replies = append(u.replies, map[string]any{"id": id, "error": code})
	u.mu.Unlock()
	return nil
}
func (u *ctUplink) first(t string) map[string]any {
	u.mu.Lock()
	defer u.mu.Unlock()
	for _, m := range u.sent {
		if m["t"] == t {
			return m
		}
	}
	return nil
}

type ctHost struct {
	mu   sync.Mutex
	msgs []map[string]any
}

func (h *ctHost) Send(v any) error {
	b, _ := json.Marshal(v)
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	h.mu.Lock()
	h.msgs = append(h.msgs, m)
	h.mu.Unlock()
	return nil
}
func (h *ctHost) last(t string) map[string]any {
	h.mu.Lock()
	defer h.mu.Unlock()
	for i := len(h.msgs) - 1; i >= 0; i-- {
		if h.msgs[i]["t"] == t {
			return h.msgs[i]
		}
	}
	return nil
}

const ctOK = "11111111-2222-4333-8444-555555555555"

func ctKeys(m map[string]any) string {
	var k []string
	for key := range m {
		k = append(k, key)
	}
	sort.Strings(k)
	return strings.Join(k, ",")
}

func ctRelay(raw string) link.Message {
	var h struct {
		T  string `json:"t"`
		ID string `json:"id"`
	}
	_ = json.Unmarshal([]byte(raw), &h)
	return link.Message{T: h.T, ID: h.ID, Raw: json.RawMessage(raw)}
}

type ctRig struct {
	up   *ctUplink
	rt   *requests.Router
	host *ctHost
	ref  *requests.HostRef
}

func ctNewRig(t *testing.T, withName bool) *ctRig {
	r := &ctRig{up: &ctUplink{}, host: &ctHost{}}
	stored, storedCompany := "", ""
	if withName {
		stored, storedCompany = "Ann Lee", "ACME" // what the tray host reports in tray_hello
	}
	r.rt = requests.New(requests.Config{Up: r.up, PCName: "DESK-7"})
	r.ref = r.rt.Attach(requests.Identity{SID: ctSID, Login: `DESK-7\ann`, WTS: 2}, r.host, stored, storedCompany)
	r.rt.OnConnected(link.Welcome{Features: []string{"support_requests"}})
	return r
}

func (r *ctRig) fromTray(s string) { r.rt.FromTray(r.ref, []byte(s)) }

func TestCT_DaemonToRelayFrameKeys(t *testing.T) {
	r := ctNewRig(t, true)
	// request_sync {user:{sid, login}}
	s := r.up.first("request_sync")
	if s == nil || ctKeys(s) != "t,user" || ctKeys(s["user"].(map[string]any)) != "login,sid" {
		t.Fatalf("request_sync %v", s)
	}
	if u := s["user"].(map[string]any); u["sid"] != ctSID || u["login"] != `DESK-7\ann` {
		t.Fatalf("request_sync user %v", u)
	}
	// request_msg {cmid, user:{sid, login}, full_name, company, text, at}
	r.fromTray(`{"t":"chat_send","cmid":"7d1f4c1e-2b0a-4c53-9a53-0f1d2b3c4d5e","text":"hello support"}`)
	m := r.up.first("request_msg")
	if m == nil {
		t.Fatal("no request_msg")
	}
	if got := ctKeys(m); got != "at,cmid,company,full_name,t,text,user" {
		t.Fatalf("request_msg keys %s", got)
	}
	if ctKeys(m["user"].(map[string]any)) != "login,sid" {
		t.Fatalf("request_msg user %v", m["user"])
	}
	if m["cmid"] != "7d1f4c1e-2b0a-4c53-9a53-0f1d2b3c4d5e" || m["text"] != "hello support" || m["full_name"] != "Ann Lee" {
		t.Fatalf("request_msg %v", m)
	}
	if at, _ := m["at"].(string); at == "" {
		t.Fatal("request_msg.at missing")
	}
	// no session_id anywhere: these frames work with no support session
	for _, f := range r.up.sent {
		if _, ok := f["session_id"]; ok {
			t.Fatalf("session_id in %v", f)
		}
	}
	// request_shown {user:{sid}, request_id, upto_msg_id}
	r.rt.HandleRelay(ctRelay(`{"t":"request_thread","user":{"sid":"` + ctSID + `"},"request_id":"rq_00112233445566778899","state":"open",` +
		`"messages":[{"id":1,"from":"user","text":"hello support","at":"a","full_name":"Ann Lee","status":"stored"},` +
		`{"id":2,"from":"support","text":"hi","at":"b","operator":"Eve","kind":"manual","shown":false}],"last_id":2,"seen_upto":0}`))
	sh := r.up.first("request_shown")
	if sh == nil || ctKeys(sh) != "request_id,t,upto_msg_id,user" || ctKeys(sh["user"].(map[string]any)) != "sid" ||
		sh["request_id"] != "rq_00112233445566778899" || sh["upto_msg_id"] != float64(2) {
		t.Fatalf("request_shown %v", sh)
	}
}

func TestCT_RequestAckVariantsReachTheTray(t *testing.T) {
	r := ctNewRig(t, true)
	r.fromTray(`{"t":"chat_send","cmid":"` + ctOK + `","text":"one"}`)
	r.rt.HandleRelay(ctRelay(`{"t":"request_ack","cmid":"` + ctOK + `","ok":true,"request_id":"rq_00112233445566778899","msg_id":1,"at":"2026-01-01T00:00:00Z","opened":true,"state":"open"}`))
	a := r.host.last("chat_ack")
	if a == nil || a["cmid"] != ctOK || a["ok"] != true || a["request_id"] != "rq_00112233445566778899" || a["msg_id"] != float64(1) || a["at"] != "2026-01-01T00:00:00Z" {
		t.Fatalf("chat_ack ok: %v", a)
	}
	// every error of the contract's list is passed through to the user
	codes := []string{"bad_request", "name_required", "text_invalid", "text_too_long", "rate_limited", "too_many_requests", "journal_failed", "store_failed", "unavailable"}
	for i, code := range codes {
		cmid := fmt.Sprintf("00000000-0000-4000-8000-%012d", i)
		r.fromTray(`{"t":"chat_send","cmid":"` + cmid + `","text":"x"}`)
		r.rt.HandleRelay(ctRelay(`{"t":"request_ack","cmid":"` + cmid + `","ok":false,"error":"` + code + `","retry_after_s":12}`))
		a := r.host.last("chat_ack")
		if a["cmid"] != cmid || a["ok"] != false || a["error"] != code {
			t.Errorf("%s: %v", code, a)
		}
	}
}

func TestCT_RelayToDaemonFramesBecomeTrayMessages(t *testing.T) {
	r := ctNewRig(t, true)
	r.rt.HandleRelay(ctRelay(`{"t":"request_thread","user":{"sid":"` + ctSID + `"},"request_id":"rq_00112233445566778899","state":"closed","close_reason":"support",` +
		`"messages":[],"last_id":4,"seen_upto":3}`))
	th := r.host.last("chat_thread")
	if th == nil || ctKeys(th) != "close_reason,last_id,messages,request_id,seen_upto,state,t" || th["state"] != "closed" || th["close_reason"] != "support" {
		t.Fatalf("chat_thread %v", th)
	}
	r.rt.HandleRelay(ctRelay(`{"t":"request_reply","id":"rr1","user":{"sid":"` + ctSID + `","login":"DESK-7\\ann"},"request_id":"rq_00112233445566778899",` +
		`"msg":{"id":5,"from":"support","text":"reopen with a new message","at":"z","operator":"Eve","kind":"ai"}}`))
	cm := r.host.last("chat_msg")
	if cm == nil || ctKeys(cm) != "msg,request_id,t" || ctKeys(cm["msg"].(map[string]any)) != "at,from,id,kind,operator,text" {
		t.Fatalf("chat_msg %v", cm)
	}
	// res {ok:true, shown:n}
	if len(r.up.replies) != 1 || ctKeys(r.up.replies[0]) != "id,shown" || r.up.replies[0]["id"] != "rr1" || fmt.Sprint(r.up.replies[0]["shown"]) != "1" {
		t.Fatalf("res %v", r.up.replies)
	}
	r.rt.HandleRelay(ctRelay(`{"t":"request_state","user":{"sid":"` + ctSID + `"},"request_id":"rq_00112233445566778899","state":"open","seen_upto":2}`))
	cs := r.host.last("chat_state")
	if cs == nil || cs["state"] != "open" || cs["seen_upto"] != float64(2) || cs["request_id"] != "rq_00112233445566778899" {
		t.Fatalf("chat_state %v", cs)
	}
}

func TestCT_TrayPipeMessageShapes(t *testing.T) {
	shape := func(v any) (string, map[string]any) {
		b, err := json.Marshal(v)
		if err != nil {
			t.Fatal(err)
		}
		var m map[string]any
		_ = json.Unmarshal(b, &m)
		return ctKeys(m), m
	}
	nm := "Ann Lee"
	ridv := "rq_00112233445566778899"
	st := "open"
	cases := []struct {
		name string
		v    any
		want string
	}{
		{"tray_hello", requests.TrayHello{T: "tray_hello", PID: 4, WTSSession: 2}, "company,full_name,pid,t,wts_session"},
		{"tray_config", requests.TrayConfig{T: "tray_config", Chat: "available", Login: "l", PCName: "p", FullName: &nm}, "chat,company,full_name,login,pc_name,t"},
		{"tray_config null name", requests.TrayConfig{T: "tray_config", Chat: "offline"}, "chat,company,full_name,login,pc_name,t"},
		{"profile_set", requests.ProfileSet{T: "profile_set", FullName: "x", Company: "y"}, "company,full_name,t"},
		{"profile_result ok", requests.ProfileResult{T: "profile_result", OK: true, FullName: "x", Company: "y"}, "company,full_name,ok,t"},
		{"profile_result error", requests.ProfileResult{T: "profile_result", Error: "invalid"}, "error,ok,t"},
		{"chat_open", requests.ChatOpen{T: "chat_open"}, "t"},
		{"chat_send", requests.ChatSend{T: "chat_send", CMID: "c", Text: "x"}, "cmid,t,text"},
		{"chat_ack pending", requests.ChatAck{T: "chat_ack", CMID: "c", OK: true, Pending: true}, "cmid,ok,pending,t"},
		{"chat_ack final", requests.ChatAck{T: "chat_ack", CMID: "c", OK: true, RequestID: "r", MsgID: 1, At: "a"}, "at,cmid,msg_id,ok,request_id,t"},
		{"chat_ack error", requests.ChatAck{T: "chat_ack", CMID: "c", Error: "outbox_full"}, "cmid,error,ok,t"},
		{"chat_thread", requests.ChatThread{T: "chat_thread", RequestID: &ridv, State: &st, Messages: json.RawMessage(`[]`)}, "last_id,messages,request_id,seen_upto,state,t"},
		{"chat_msg", requests.ChatMsg{T: "chat_msg", RequestID: ridv, Msg: json.RawMessage(`{}`)}, "msg,request_id,t"},
		{"chat_state", requests.ChatState{T: "chat_state", RequestID: ridv, State: "closed", Reason: "idle"}, "reason,request_id,state,t"},
		{"tray_state", requests.TrayState{T: "tray_state", Icon: true}, "icon,t"},
	}
	for _, c := range cases {
		got, m := shape(c.v)
		if got != c.want {
			t.Errorf("%s: keys %s, want %s", c.name, got, c.want)
		}
		if _, hasSession := m["session_id"]; hasSession {
			t.Errorf("%s carries a session_id", c.name)
		}
	}
	// a thread with no request: request_id and state are present and null
	_, m := shape(requests.ChatThread{T: "chat_thread", Messages: json.RawMessage(`[]`)})
	if v, ok := m["request_id"]; !ok || v != nil {
		t.Errorf("request_id %v %v", v, ok)
	}
	if v, ok := m["state"]; !ok || v != nil {
		t.Errorf("state %v %v", v, ok)
	}
	// the tray host pipe frames never need the session id; the SID rule of the relay holds for ours
	sidRe := regexp.MustCompile(`^S-1-[0-9-]{3,180}$`)
	for _, s := range []string{"S-1-5-18", "S-1-5-21-1-2-3-1001", "S-1-12-1-1-2-3-4"} {
		if sidRe.MatchString(s) != requests.ValidSID(s) {
			t.Errorf("ValidSID(%q) disagrees with the relay's pattern", s)
		}
	}
	for _, s := range []string{"S-1-", "S-1-5", "S-1-5-x", "X-1-5-18", "S-1-5-18\n", "", "S-1-" + strings.Repeat("9", 181)} {
		if sidRe.MatchString(s) != requests.ValidSID(s) {
			t.Errorf("ValidSID(%q) disagrees with the relay's pattern", s)
		}
	}
}

func TestCT_FeaturesNegotiationConstants(t *testing.T) {
	if link.FeatureSupportRequests != "support_requests" {
		t.Fatalf("feature name %q", link.FeatureSupportRequests)
	}
	var w link.Welcome
	if err := json.Unmarshal([]byte(`{"features":["support_requests","other"]}`), &w); err != nil {
		t.Fatal(err)
	}
	if !w.Has("support_requests") || !w.Has("other") || w.Has("missing") {
		t.Fatalf("%+v", w)
	}
	if (link.Welcome{}).Has("support_requests") {
		t.Fatal("an empty welcome offers the feature")
	}
	// the router agrees to talk only when BOTH sides listed it (welcome side checked here)
	up, host := &ctUplink{}, &ctHost{}
	rt := requests.New(requests.Config{Up: up})
	rt.Attach(requests.Identity{SID: ctSID, Login: "l", WTS: 1}, host, "", "")
	rt.OnConnected(link.Welcome{})
	if up.first("request_sync") != nil || host.last("tray_config")["chat"] != "unsupported" {
		t.Fatalf("a welcome without the feature must silence the channel: %v", host.last("tray_config"))
	}
}
