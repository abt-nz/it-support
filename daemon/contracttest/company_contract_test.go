// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package contracttest

// The "company" field added to the tray <-> service <-> relay frames (PROTOCOL.md: request_msg.company, tray_hello /
// tray_config / profile_set / profile_result). Key sets are checked exactly, and backward compatibility with an
// older tray host that knows no company. Written from the design only.

import (
	"encoding/json"
	"strings"
	"sync"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/requests"
)

const cpySID = "S-1-5-21-1000-2000-3000-3001"

type cpyRec struct {
	mu   sync.Mutex
	msgs []map[string]any
}

func (r *cpyRec) Send(v any) error {
	b, _ := json.Marshal(v)
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	r.mu.Lock()
	r.msgs = append(r.msgs, m)
	r.mu.Unlock()
	return nil
}

func (r *cpyRec) last(t string) map[string]any {
	r.mu.Lock()
	defer r.mu.Unlock()
	for i := len(r.msgs) - 1; i >= 0; i-- {
		if r.msgs[i]["t"] == t {
			return r.msgs[i]
		}
	}
	return nil
}

type cpyUp struct{ cpyRec }

func (u *cpyUp) Reply(id string, f map[string]any) error { return nil }
func (u *cpyUp) ReplyError(id, code string) error        { return nil }

func cpyRig(name, company string) (*requests.Router, *requests.HostRef, *cpyRec, *cpyUp) {
	up, host := &cpyUp{}, &cpyRec{}
	rt := requests.New(requests.Config{Up: up, PCName: "DESK-9", SyncEvery: -1})
	ref := rt.Attach(requests.Identity{SID: cpySID, Login: `DESK-9\ann`, WTS: 2}, host, name, company)
	rt.OnConnected(link.Welcome{Features: []string{"support_requests"}})
	return rt, ref, host, up
}

func TestCompanyCT_RequestMsgFrameHasCompany(t *testing.T) {
	rt, ref, _, up := cpyRig("Ann Lee", "ООО Ромашка")
	rt.FromTray(ref, []byte(`{"t":"chat_send","cmid":"11111111-2222-4333-8444-555555555555","text":"hello"}`))
	m := up.last("request_msg")
	if m == nil {
		t.Fatal("no request_msg")
	}
	if got := ctKeys(m); got != "at,cmid,company,full_name,t,text,user" {
		t.Fatalf("request_msg keys %s", got)
	}
	if m["company"] != "ООО Ромашка" || m["full_name"] != "Ann Lee" || m["text"] != "hello" {
		t.Fatalf("request_msg %v", m)
	}
	raw, _ := json.Marshal(m)
	if !strings.Contains(string(raw), `"company":"ООО Ромашка"`) && !strings.Contains(string(raw), `"company":"О`) {
		t.Fatalf("company not in the JSON: %s", raw)
	}
}

func TestCompanyCT_TrayConfigKeysAndNullCompany(t *testing.T) {
	_, _, host, _ := cpyRig("Ann", "Acme")
	c := host.last("tray_config")
	if c == nil || ctKeys(c) != "chat,company,full_name,login,pc_name,t" {
		t.Fatalf("tray_config %v", c)
	}
	if c["company"] != "Acme" {
		t.Fatalf("company %v", c["company"])
	}
	_, _, host2, _ := cpyRig("Ann", "")
	c = host2.last("tray_config")
	if v, ok := c["company"]; !ok || v != nil {
		t.Fatalf("company must be present and null when none is stored: %v", c)
	}
	if c["full_name"] != "Ann" {
		t.Fatalf("name %v", c["full_name"])
	}
}

func TestCompanyCT_ProfileFramesKeys(t *testing.T) {
	rt, ref, host, _ := cpyRig("", "")
	rt.FromTray(ref, []byte(`{"t":"profile_set","full_name":" Ann ","company":" Acme "}`))
	r := host.last("profile_result")
	if r == nil || ctKeys(r) != "company,full_name,ok,t" || r["ok"] != true || r["full_name"] != "Ann" || r["company"] != "Acme" {
		t.Fatalf("profile_result ok %v", r)
	}
	rt2, ref2, host2, _ := cpyRig("", "")
	rt2.FromTray(ref2, []byte(`{"t":"profile_set","full_name":"Ann","company":""}`))
	r = host2.last("profile_result")
	if r == nil || ctKeys(r) != "error,ok,t" || r["ok"] != false || r["error"] != "invalid" {
		t.Fatalf("profile_result invalid %v", r)
	}
	// the frame the tray host sends has exactly these keys
	b, _ := json.Marshal(requests.ProfileSet{T: "profile_set", FullName: "A", Company: "B"})
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	if ctKeys(m) != "company,full_name,t" {
		t.Fatalf("profile_set keys %s", ctKeys(m))
	}
}

func TestCompanyCT_TrayHelloCompanyAndOlderHostCompat(t *testing.T) {
	var h requests.TrayHello
	if err := json.Unmarshal([]byte(`{"t":"tray_hello","pid":4,"wts_session":2,"full_name":"Ann","company":"Acme"}`), &h); err != nil {
		t.Fatal(err)
	}
	if h.Company == nil || *h.Company != "Acme" || h.FullName == nil || *h.FullName != "Ann" {
		t.Fatalf("hello %+v", h)
	}
	// an older tray host: no company key -> null (the form shows, the name stays)
	var old requests.TrayHello
	if err := json.Unmarshal([]byte(`{"t":"tray_hello","pid":4,"wts_session":2,"full_name":"Ann"}`), &old); err != nil {
		t.Fatal(err)
	}
	if old.Company != nil || old.FullName == nil {
		t.Fatalf("older hello %+v", old)
	}
	if err := json.Unmarshal([]byte(`{"t":"tray_hello","pid":4,"wts_session":2,"full_name":null,"company":null}`), &old); err != nil || old.Company != nil {
		t.Fatalf("null company %+v %v", old, err)
	}
	b, _ := json.Marshal(requests.TrayHello{T: "tray_hello", PID: 4, WTSSession: 2})
	var m map[string]any
	_ = json.Unmarshal(b, &m)
	if ctKeys(m) != "company,full_name,pid,t,wts_session" || m["company"] != nil {
		t.Fatalf("tray_hello keys %s %v", ctKeys(m), m)
	}
	// the service handed the older host's (empty) company to Attach: the user has to fill it before sending
	rt, ref, host, up := cpyRig("Ann", "")
	rt.FromTray(ref, []byte(`{"t":"chat_send","cmid":"11111111-2222-4333-8444-555555555556","text":"hello"}`))
	a := host.last("chat_ack")
	if a == nil || a["ok"] != false || a["error"] != "company_required" {
		t.Fatalf("chat_ack %v", a)
	}
	if up.last("request_msg") != nil {
		t.Fatal("request_msg sent without a company")
	}
}
