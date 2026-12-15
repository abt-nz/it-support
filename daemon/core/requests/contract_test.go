// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package requests_test

// Independent tests of the service-side request router, written from PROTOCOL.md "Support requests
// (PC user <-> support)" only. They use the exported API and own fakes.

import (
	"crypto/sha1"
	"encoding/json"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/requests"
)

const (
	ctSIDa = "S-1-5-21-111-222-333-1001"
	ctSIDb = "S-1-5-21-111-222-333-1002"
)

type ctRec struct {
	mu   sync.Mutex
	msgs []map[string]any
}

func (r *ctRec) Send(v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	var m map[string]any
	if err := json.Unmarshal(b, &m); err != nil {
		return err
	}
	r.mu.Lock()
	r.msgs = append(r.msgs, m)
	r.mu.Unlock()
	return nil
}

func (r *ctRec) all(t string) []map[string]any {
	r.mu.Lock()
	defer r.mu.Unlock()
	var out []map[string]any
	for _, m := range r.msgs {
		if m["t"] == t {
			out = append(out, m)
		}
	}
	return out
}

func (r *ctRec) last(t string) map[string]any {
	a := r.all(t)
	if len(a) == 0 {
		return nil
	}
	return a[len(a)-1]
}

type ctUplink struct {
	ctRec
	rmu     sync.Mutex
	replies []map[string]any
}

func (u *ctUplink) Reply(id string, f map[string]any) error {
	m := map[string]any{"id": id, "ok": true}
	for k, v := range f {
		m[k] = v
	}
	u.rmu.Lock()
	u.replies = append(u.replies, m)
	u.rmu.Unlock()
	return nil
}

func (u *ctUplink) ReplyError(id, code string) error {
	u.rmu.Lock()
	u.replies = append(u.replies, map[string]any{"id": id, "ok": false, "error": code})
	u.rmu.Unlock()
	return nil
}

func (u *ctUplink) reply(i int) map[string]any {
	u.rmu.Lock()
	defer u.rmu.Unlock()
	if i >= len(u.replies) {
		return nil
	}
	return u.replies[i]
}

type ctWorld struct {
	t     *testing.T
	up    *ctUplink
	names map[string]string // the tray hosts' stored names, reported in tray_hello
	rt    *requests.Router
	pcs   string
}

func ctNew(t *testing.T, ackTimeout time.Duration) *ctWorld {
	up := &ctUplink{}
	rt := requests.New(requests.Config{Up: up, PCName: "DESK-7", AckTimeout: ackTimeout, SyncEvery: -1})
	return &ctWorld{t: t, up: up, names: map[string]string{}, rt: rt}
}

// testCompany: a tray host that has a stored name has a stored company too.
func testCompany(name string) string {
	if name == "" {
		return ""
	}
	return "ACME"
}

func (w *ctWorld) host(sid, login string, wts uint32) (*requests.HostRef, *ctRec) {
	h := &ctRec{}
	return w.rt.Attach(requests.Identity{SID: sid, Login: login, WTS: wts}, h, w.names[sid], testCompany(w.names[sid])), h
}

func (w *ctWorld) online(features ...string) { w.rt.OnConnected(link.Welcome{Features: features}) }

func (w *ctWorld) fromTray(ref *requests.HostRef, v any) {
	b, _ := json.Marshal(v)
	w.rt.FromTray(ref, b)
}

// cm turns a test label into a uuid (the tray host's cmid form); cmids() maps it back to the label.
var (
	cmMu  sync.Mutex
	cmRev = map[string]string{}
)

func cm(label string) string {
	if requests.ValidCMID(label) {
		return label
	}
	h := fmt.Sprintf("%032x", sha1.Sum([]byte(label)))[:32]
	id := h[:8] + "-" + h[8:12] + "-4" + h[13:16] + "-8" + h[17:20] + "-" + h[20:32]
	cmMu.Lock()
	cmRev[id] = label
	cmMu.Unlock()
	return id
}

func lbl(v any) string {
	id := fmt.Sprint(v)
	cmMu.Lock()
	defer cmMu.Unlock()
	if l, ok := cmRev[id]; ok {
		return l
	}
	return id
}

func (w *ctWorld) send(ref *requests.HostRef, cmid, text string) {
	w.fromTray(ref, map[string]any{"t": "chat_send", "cmid": cm(cmid), "text": text})
}

func (w *ctWorld) relay(v map[string]any) bool {
	b, _ := json.Marshal(v)
	id, _ := v["id"].(string)
	return w.rt.HandleRelay(link.Message{T: v["t"].(string), ID: id, Raw: b})
}

func (w *ctWorld) ack(cmid string, msgID int) {
	w.relay(map[string]any{"t": "request_ack", "cmid": cm(cmid), "ok": true, "request_id": "rq_0123456789abcdef0123",
		"msg_id": msgID, "at": "2026-01-01T00:00:00Z", "opened": msgID == 1, "state": "open"})
}

func ctWait(t *testing.T, what string, cond func() bool) {
	t.Helper()
	end := time.Now().Add(3 * time.Second)
	for time.Now().Before(end) {
		if cond() {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("timed out: %s", what)
}

func cmids(ms []map[string]any) []string {
	var out []string
	for _, m := range ms {
		out = append(out, lbl(m["cmid"]))
	}
	return out
}

func (w *ctWorld) withName(sid, name string) {
	w.names[sid] = name
}

// ---- in flight / order ----

func TestCT_OneMessageInFlightPerSIDInOrder(t *testing.T) {
	w := ctNew(t, time.Minute)
	w.withName(ctSIDa, "Ann Lee")
	w.withName(ctSIDb, "Bob Roy")
	ha, _ := w.host(ctSIDa, `DESK\ann`, 1)
	hb, _ := w.host(ctSIDb, `DESK\bob`, 2)
	w.online(link.FeatureSupportRequests)
	w.send(ha, "a1", "one")
	w.send(ha, "a2", "two")
	w.send(ha, "a3", "three")
	w.send(hb, "b1", "other user")
	got := cmids(w.up.all("request_msg"))
	// one in flight for A and one for B; A's later messages wait for the ack
	if strings.Join(got, ",") != "a1,b1" {
		t.Fatalf("in flight %v, want a1 and b1 only", got)
	}
	w.ack("a1", 1)
	got = cmids(w.up.all("request_msg"))
	if strings.Join(got, ",") != "a1,b1,a2" {
		t.Fatalf("after ack a1: %v", got)
	}
	if got = cmids(w.up.all("request_msg")); strings.Join(got, ",") != "a1,b1,a2" {
		t.Fatalf("a3 went out before a2 was acked: %v", got)
	}
	w.ack("a2", 2)
	w.ack("a3", 3)
	w.ack("b1", 1)
	got = cmids(w.up.all("request_msg"))
	if strings.Join(got, ",") != "a1,b1,a2,a3" {
		t.Fatalf("order %v", got)
	}
	if w.rt.Queued(ctSIDa) != 0 {
		t.Fatalf("queued %d", w.rt.Queued(ctSIDa))
	}
}

func TestCT_AckGoesToTheHostAndCarriesTheRelaysFields(t *testing.T) {
	w := ctNew(t, time.Minute)
	w.withName(ctSIDa, "Ann Lee")
	h, rec := w.host(ctSIDa, `DESK\ann`, 1)
	w.online(link.FeatureSupportRequests)
	w.send(h, "c1", "hello")
	w.ack("c1", 1)
	a := rec.last("chat_ack")
	if a == nil || a["cmid"] != cm("c1") || a["ok"] != true || a["request_id"] != "rq_0123456789abcdef0123" || a["msg_id"] != float64(1) {
		t.Fatalf("chat_ack %v", a)
	}
	// an error ack passes the relay's code through and the user may resend
	w.send(h, "c2", "again")
	w.relay(map[string]any{"t": "request_ack", "cmid": cm("c2"), "ok": false, "error": "rate_limited", "retry_after_s": 30})
	a = rec.last("chat_ack")
	if a["cmid"] != cm("c2") || a["ok"] != false || a["error"] != "rate_limited" {
		t.Fatalf("error ack %v", a)
	}
	if w.rt.Queued(ctSIDa) != 0 {
		t.Fatal("a refused message must leave the outbox")
	}
}

// ---- timeout / tunnel loss ----

func TestCT_AckTimeoutKeepsMessageAndResendsWithSameCMIDAfterWelcome(t *testing.T) {
	w := ctNew(t, 60*time.Millisecond)
	w.withName(ctSIDa, "Ann Lee")
	h, _ := w.host(ctSIDa, `DESK\ann`, 1)
	w.online(link.FeatureSupportRequests)
	w.send(h, "cm-1", "needs ack")
	if n := len(w.up.all("request_msg")); n != 1 {
		t.Fatalf("sent %d", n)
	}
	time.Sleep(250 * time.Millisecond) // well past the ack timeout
	if w.rt.Queued(ctSIDa) != 1 {
		t.Fatalf("message dropped on timeout: queued %d", w.rt.Queued(ctSIDa))
	}
	if n := len(w.up.all("request_msg")); n != 1 {
		t.Fatalf("resent before the next welcome (%d request_msg)", n)
	}
	w.rt.OnDisconnected()
	w.online(link.FeatureSupportRequests)
	got := w.up.all("request_msg")
	if len(got) != 2 || got[1]["cmid"] != cm("cm-1") || got[1]["text"] != "needs ack" {
		t.Fatalf("after welcome: %v", got)
	}
	w.ack("cm-1", 1)
	if w.rt.Queued(ctSIDa) != 0 {
		t.Fatal("outbox not empty after ack")
	}
}

func TestCT_TunnelLossKeepsInFlightMessageAndOrder(t *testing.T) {
	w := ctNew(t, time.Minute)
	w.withName(ctSIDa, "Ann Lee")
	h, rec := w.host(ctSIDa, `DESK\ann`, 1)
	w.online(link.FeatureSupportRequests)
	w.send(h, "m1", "first")
	w.send(h, "m2", "second")
	w.rt.OnDisconnected()
	if w.rt.Queued(ctSIDa) != 2 {
		t.Fatalf("queued %d, want 2", w.rt.Queued(ctSIDa))
	}
	if c := rec.last("tray_config"); c["chat"] != "offline" {
		t.Fatalf("tray_config after loss: %v", c)
	}
	// a message written while offline is queued as well, with a pending ack
	w.send(h, "m3", "third")
	if a := rec.last("chat_ack"); a["cmid"] != cm("m3") || a["ok"] != true || a["pending"] != true {
		t.Fatalf("offline ack %v", a)
	}
	before := len(w.up.all("request_msg"))
	w.online(link.FeatureSupportRequests)
	got := cmids(w.up.all("request_msg")[before:])
	if strings.Join(got, ",") != "m1" {
		t.Fatalf("after welcome only the head goes out first, got %v", got)
	}
	w.ack("m1", 1)
	w.ack("m2", 2)
	w.ack("m3", 3)
	all := cmids(w.up.all("request_msg"))
	if strings.Join(all[before:], ",") != "m1,m2,m3" {
		t.Fatalf("order after reconnect %v", all)
	}
}

func TestCT_FinalAckFollowsAPendingOne(t *testing.T) {
	w := ctNew(t, time.Minute)
	w.withName(ctSIDa, "Ann Lee")
	h, rec := w.host(ctSIDa, `DESK\ann`, 1)
	w.send(h, "p1", "queued while offline") // never online yet
	if a := rec.last("chat_ack"); a == nil || a["pending"] != true || a["ok"] != true {
		t.Fatalf("pending ack %v", a)
	}
	w.online(link.FeatureSupportRequests)
	w.ack("p1", 1)
	acks := rec.all("chat_ack")
	if f := acks[len(acks)-1]; f["pending"] == true || f["ok"] != true || f["msg_id"] != float64(1) {
		t.Fatalf("final ack %v", f)
	}
}

// ---- limits ----

func TestCT_OutboxFullPastTwenty(t *testing.T) {
	for _, mode := range []string{"offline", "online"} {
		t.Run(mode, func(t *testing.T) {
			w := ctNew(t, time.Minute)
			w.withName(ctSIDa, "Ann Lee")
			h, rec := w.host(ctSIDa, `DESK\ann`, 1)
			if mode == "online" {
				w.online(link.FeatureSupportRequests)
			}
			for i := 0; i < 20; i++ {
				w.send(h, fmt.Sprintf("c%02d", i), "msg")
			}
			if w.rt.Queued(ctSIDa) != 20 {
				t.Fatalf("queued %d", w.rt.Queued(ctSIDa))
			}
			for _, a := range rec.all("chat_ack") {
				if a["ok"] == false {
					t.Fatalf("a message within the limit was refused: %v", a)
				}
			}
			w.send(h, "c20", "one too many")
			a := rec.last("chat_ack")
			if a["cmid"] != cm("c20") || a["ok"] != false || a["error"] != "outbox_full" {
				t.Fatalf("21st: %v", a)
			}
			if w.rt.Queued(ctSIDa) != 20 {
				t.Fatalf("queued after refusal %d", w.rt.Queued(ctSIDa))
			}
			// another user has an outbox of its own
			w.withName(ctSIDb, "Bob Roy")
			hb, recb := w.host(ctSIDb, `DESK\bob`, 2)
			w.send(hb, "b0", "fine")
			if a := recb.last("chat_ack"); a != nil && a["ok"] == false {
				t.Fatalf("outbox limit leaked across users: %v", a)
			}
		})
	}
}

func TestCT_NameRequiredWithoutStoredName(t *testing.T) {
	w := ctNew(t, time.Minute)
	h, rec := w.host(ctSIDa, `DESK\ann`, 1)
	w.online(link.FeatureSupportRequests)
	w.send(h, "n1", "no name yet")
	a := rec.last("chat_ack")
	if a == nil || a["ok"] != false || a["error"] != "name_required" || a["cmid"] != cm("n1") {
		t.Fatalf("ack %v", a)
	}
	if len(w.up.all("request_msg")) != 0 || w.rt.Queued(ctSIDa) != 0 {
		t.Fatal("a message without a name reached the outbox or the relay")
	}
	// the same after saving a name through the form
	w.fromTray(h, map[string]any{"t": "profile_set", "full_name": "Ann Lee", "company": "ACME"})
	w.send(h, "n2", "now with name")
	m := w.up.last("request_msg")
	if m == nil || m["full_name"] != "Ann Lee" || m["cmid"] != cm("n2") {
		t.Fatalf("request_msg %v", m)
	}
}

func TestCT_MessageCarriesTheNameItWasSentWith(t *testing.T) {
	w := ctNew(t, time.Minute)
	w.withName(ctSIDa, "Ann Lee")
	h, _ := w.host(ctSIDa, `DESK\ann`, 1)
	w.send(h, "k1", "written offline under the old name")
	w.fromTray(h, map[string]any{"t": "profile_set", "full_name": "Ann Marie Lee", "company": "ACME"})
	w.online(link.FeatureSupportRequests)
	m := w.up.last("request_msg")
	if m == nil || m["cmid"] != cm("k1") || m["full_name"] != "Ann Lee" {
		t.Fatalf("each user message keeps the name it was sent with: %v", m)
	}
}

// ---- tray_config ----

func TestCT_TrayConfigAvailableOfflineUnsupported(t *testing.T) {
	w := ctNew(t, time.Minute)
	w.withName(ctSIDa, "Ann Lee")
	_, rec := w.host(ctSIDa, `DESK\ann`, 1)
	c := rec.last("tray_config")
	if c == nil || c["chat"] != "offline" || c["login"] != `DESK\ann` || c["pc_name"] != "DESK-7" || c["full_name"] != "Ann Lee" {
		t.Fatalf("first tray_config %v", c)
	}
	if len(w.up.all("request_sync")) != 0 {
		t.Fatal("request_sync while the tunnel is down")
	}
	w.online(link.FeatureSupportRequests)
	if c := rec.last("tray_config"); c["chat"] != "available" {
		t.Fatalf("%v", c)
	}
	if s := w.up.all("request_sync"); len(s) != 1 {
		t.Fatalf("request_sync after welcome: %v", s)
	} else if u := s[0]["user"].(map[string]any); u["sid"] != ctSIDa || u["login"] != `DESK\ann` {
		t.Fatalf("sync user %v", u)
	}
	w.rt.OnDisconnected()
	if c := rec.last("tray_config"); c["chat"] != "offline" {
		t.Fatalf("%v", c)
	}
	w.online() // a relay without the feature
	if c := rec.last("tray_config"); c["chat"] != "unsupported" {
		t.Fatalf("%v", c)
	}
}

func TestCT_TrayConfigFullNameNullWithoutName(t *testing.T) {
	w := ctNew(t, time.Minute)
	_, rec := w.host(ctSIDa, `DESK\ann`, 1)
	c := rec.last("tray_config")
	v, present := c["full_name"]
	if !present || v != nil {
		t.Fatalf("full_name must be present and null: %v", c)
	}
}

func TestCT_UnsupportedWelcomeSendsNothing(t *testing.T) {
	w := ctNew(t, time.Minute)
	w.withName(ctSIDa, "Ann Lee")
	h, _ := w.host(ctSIDa, `DESK\ann`, 1)
	w.online() // no welcome.features
	w.send(h, "u1", "anybody there")
	w.fromTray(h, map[string]any{"t": "chat_open"})
	h2, _ := w.host(ctSIDa, `DESK\ann`, 3) // a second tray host appears
	_ = h2
	for _, typ := range []string{"request_msg", "request_sync", "request_shown"} {
		if n := len(w.up.all(typ)); n != 0 {
			t.Fatalf("%d %s frames sent although the relay did not offer the feature", n, typ)
		}
	}
	if w.rt.Agreed() {
		t.Fatal("Agreed without the feature")
	}
	// other features alone do not enable it
	w.rt.OnDisconnected()
	w.online("multi_operator")
	if len(w.up.all("request_sync")) != 0 {
		t.Fatal("request_sync with unrelated welcome features")
	}
}

func TestCT_ChatOpenSendsSyncWhenOnline(t *testing.T) {
	w := ctNew(t, time.Minute)
	h, _ := w.host(ctSIDa, `DESK\ann`, 1)
	w.online(link.FeatureSupportRequests)
	n := len(w.up.all("request_sync"))
	w.fromTray(h, map[string]any{"t": "chat_open"})
	if len(w.up.all("request_sync")) != n+1 {
		t.Fatal("chat_open did not trigger request_sync")
	}
}

// ---- relay -> tray ----

func TestCT_RequestReplyFansOutToEveryTrayOfTheSID(t *testing.T) {
	w := ctNew(t, time.Minute)
	_, r1 := w.host(ctSIDa, `DESK\ann`, 1)
	_, r2 := w.host(ctSIDa, `DESK\ann`, 5) // the same user on a second Windows session
	_, rb := w.host(ctSIDb, `DESK\bob`, 2)
	w.online(link.FeatureSupportRequests)
	w.relay(map[string]any{"t": "request_reply", "id": "q1", "user": map[string]any{"sid": ctSIDa, "login": `DESK\ann`},
		"request_id": "rq_0123456789abcdef0123",
		"msg":        map[string]any{"id": 4, "from": "support", "text": "try again", "at": "t", "operator": "Eve", "kind": "ai"}})
	for _, r := range []*ctRec{r1, r2} {
		m := r.last("chat_msg")
		if m == nil || m["request_id"] != "rq_0123456789abcdef0123" {
			t.Fatalf("chat_msg %v", m)
		}
		msg := m["msg"].(map[string]any)
		if msg["text"] != "try again" || msg["operator"] != "Eve" || msg["kind"] != "ai" || msg["id"] != float64(4) {
			t.Fatalf("msg %v", msg)
		}
	}
	if len(rb.all("chat_msg")) != 0 {
		t.Fatal("a reply for SID A reached the tray of SID B")
	}
	res := w.up.reply(0)
	if res == nil || res["id"] != "q1" || res["ok"] != true || fmt.Sprint(res["shown"]) != "2" {
		t.Fatalf("res %v, want ok shown=2", res)
	}
}

func TestCT_RequestReplyWithNoTrayShowsZero(t *testing.T) {
	w := ctNew(t, time.Minute)
	w.online(link.FeatureSupportRequests)
	w.relay(map[string]any{"t": "request_reply", "id": "q9", "user": map[string]any{"sid": ctSIDa, "login": "x"},
		"request_id": "rq_0123456789abcdef0123",
		"msg":        map[string]any{"id": 1, "from": "support", "text": "hi", "at": "t", "operator": "Eve", "kind": "manual"}})
	res := w.up.reply(0)
	if res == nil || res["ok"] != true || fmt.Sprint(res["shown"]) != "0" {
		t.Fatalf("res %v, want ok shown=0", res)
	}
	// after the only tray detached it is zero again
	h, _ := w.host(ctSIDa, `DESK\ann`, 1)
	w.rt.Detach(h)
	w.relay(map[string]any{"t": "request_reply", "id": "q10", "user": map[string]any{"sid": ctSIDa, "login": "x"},
		"request_id": "rq_0123456789abcdef0123",
		"msg":        map[string]any{"id": 2, "from": "support", "text": "hi", "at": "t", "operator": "Eve", "kind": "manual"}})
	if res := w.up.reply(1); res == nil || fmt.Sprint(res["shown"]) != "0" {
		t.Fatalf("after detach %v", res)
	}
}

func TestCT_RequestReplyMalformedIsBadRequest(t *testing.T) {
	w := ctNew(t, time.Minute)
	w.host(ctSIDa, `DESK\ann`, 1)
	w.online(link.FeatureSupportRequests)
	w.relay(map[string]any{"t": "request_reply", "id": "bad1", "user": map[string]any{"sid": "not-a-sid"},
		"request_id": "rq_0123456789abcdef0123", "msg": map[string]any{"id": 1, "from": "support", "text": "x"}})
	res := w.up.reply(0)
	if res == nil || res["ok"] != false || res["error"] != "bad_request" || res["id"] != "bad1" {
		t.Fatalf("res %v", res)
	}
}

func TestCT_RequestThreadBecomesChatThreadThenRequestShown(t *testing.T) {
	w := ctNew(t, time.Minute)
	_, r1 := w.host(ctSIDa, `DESK\ann`, 1)
	_, r2 := w.host(ctSIDa, `DESK\ann`, 4)
	w.online(link.FeatureSupportRequests)
	w.relay(map[string]any{"t": "request_thread", "user": map[string]any{"sid": ctSIDa}, "request_id": "rq_0123456789abcdef0123",
		"state": "open", "last_id": 3, "seen_upto": 1,
		"messages": []map[string]any{
			{"id": 1, "from": "user", "text": "help", "at": "t", "full_name": "Ann Lee", "status": "seen"},
			{"id": 2, "from": "support", "text": "which printer", "at": "t", "operator": "Eve", "kind": "manual", "shown": false},
			{"id": 3, "from": "support", "text": "?", "at": "t", "operator": "Eve", "kind": "manual", "shown": false},
		}})
	for _, r := range []*ctRec{r1, r2} {
		m := r.last("chat_thread")
		if m == nil || m["request_id"] != "rq_0123456789abcdef0123" || m["state"] != "open" ||
			m["last_id"] != float64(3) || m["seen_upto"] != float64(1) || len(m["messages"].([]any)) != 3 {
			t.Fatalf("chat_thread %v", m)
		}
	}
	sh := w.up.all("request_shown")
	if len(sh) != 1 {
		t.Fatalf("request_shown frames: %v", sh)
	}
	s := sh[0]
	if s["request_id"] != "rq_0123456789abcdef0123" || s["upto_msg_id"] != float64(3) || s["user"].(map[string]any)["sid"] != ctSIDa {
		t.Fatalf("request_shown %v", s)
	}
}

func TestCT_EmptyThreadAndNoTrayNoShown(t *testing.T) {
	w := ctNew(t, time.Minute)
	_, rec := w.host(ctSIDa, `DESK\ann`, 1)
	w.online(link.FeatureSupportRequests)
	w.relay(map[string]any{"t": "request_thread", "user": map[string]any{"sid": ctSIDa}, "request_id": nil, "state": nil,
		"messages": []any{}, "last_id": 0, "seen_upto": 0})
	m := rec.last("chat_thread")
	if m == nil {
		t.Fatal("no chat_thread for an empty thread")
	}
	if v, ok := m["request_id"]; !ok || v != nil {
		t.Fatalf("request_id must be null: %v", m)
	}
	if msgs, _ := m["messages"].([]any); len(msgs) != 0 {
		t.Fatalf("messages %v", m["messages"])
	}
	// nothing was handed to a tray host: nothing shown
	w.relay(map[string]any{"t": "request_thread", "user": map[string]any{"sid": ctSIDb}, "request_id": "rq_0123456789abcdef0123",
		"state": "open", "messages": []map[string]any{{"id": 1, "from": "support", "text": "x", "operator": "E", "kind": "manual", "shown": false}},
		"last_id": 1, "seen_upto": 0})
	if n := len(w.up.all("request_shown")); n != 0 {
		t.Fatalf("request_shown without any tray host: %d", n)
	}
}

func TestCT_RequestStateBecomesChatState(t *testing.T) {
	w := ctNew(t, time.Minute)
	_, ra := w.host(ctSIDa, `DESK\ann`, 1)
	_, rb := w.host(ctSIDb, `DESK\bob`, 2)
	w.online(link.FeatureSupportRequests)
	w.relay(map[string]any{"t": "request_state", "user": map[string]any{"sid": ctSIDa}, "request_id": "rq_0123456789abcdef0123",
		"state": "open", "seen_upto": 5})
	w.relay(map[string]any{"t": "request_state", "user": map[string]any{"sid": ctSIDa}, "request_id": "rq_0123456789abcdef0123",
		"state": "closed", "reason": "support"})
	st := ra.all("chat_state")
	if len(st) != 2 {
		t.Fatalf("chat_state frames %v", st)
	}
	if st[0]["state"] != "open" || st[0]["seen_upto"] != float64(5) || st[0]["request_id"] != "rq_0123456789abcdef0123" {
		t.Fatalf("%v", st[0])
	}
	if st[1]["state"] != "closed" || st[1]["reason"] != "support" {
		t.Fatalf("%v", st[1])
	}
	if len(rb.all("chat_state")) != 0 {
		t.Fatal("chat_state reached another user's tray")
	}
	// request_state has no answer
	if w.up.reply(0) != nil {
		t.Fatalf("request_state was answered: %v", w.up.reply(0))
	}
}

func TestCT_HandleRelayConsumesOnlyRequestFrames(t *testing.T) {
	w := ctNew(t, time.Minute)
	for _, typ := range []string{"request_ack", "request_thread", "request_reply", "request_state"} {
		if !w.relay(map[string]any{"t": typ, "id": "x"}) {
			t.Errorf("%s not consumed", typ)
		}
	}
	for _, typ := range []string{"session_start", "exec", "ping", "res", "request_unknown"} {
		if w.relay(map[string]any{"t": typ, "id": "x"}) {
			t.Errorf("%s consumed by the request router", typ)
		}
	}
}

// ---- identity ----

func TestCT_IdentityComesFromTheResolverNotFromTrayMessages(t *testing.T) {
	w := ctNew(t, time.Minute)
	w.withName(ctSIDa, "Ann Lee")
	h, _ := w.host(ctSIDa, `DESK\ann`, 1)
	w.online(link.FeatureSupportRequests)
	w.fromTray(h, map[string]any{"t": "chat_send", "cmid": cm("i1"), "text": "spoof",
		"user": map[string]any{"sid": "S-1-5-18", "login": `NT AUTHORITY\SYSTEM`}, "sid": "S-1-5-18", "login": "root",
		"full_name": "Administrator"})
	m := w.up.last("request_msg")
	if m == nil {
		t.Fatal("no request_msg")
	}
	u := m["user"].(map[string]any)
	if u["sid"] != ctSIDa || u["login"] != `DESK\ann` {
		t.Fatalf("user taken from the tray message: %v", u)
	}
	if m["full_name"] != "Ann Lee" {
		t.Fatalf("full_name taken from the tray message: %v", m["full_name"])
	}
	// profile_set with a foreign sid writes the name of the host's own user only
	w.fromTray(h, map[string]any{"t": "profile_set", "full_name": "Ann Lee", "company": "ACME", "sid": ctSIDb, "user": map[string]any{"sid": ctSIDb}})
	// and a sync from chat_open names the resolved user
	w.fromTray(h, map[string]any{"t": "chat_open", "user": map[string]any{"sid": ctSIDb}})
	s := w.up.last("request_sync")
	if s["user"].(map[string]any)["sid"] != ctSIDa {
		t.Fatalf("sync %v", s)
	}
	if hb, recb := w.host(ctSIDb, `DESK\bob`, 2); hb != nil && recb.last("tray_config")["full_name"] != nil {
		t.Fatalf("a tray set the name of another SID: %v", recb.last("tray_config"))
	}
}

func TestCT_LoginFollowsTheLatestResolverResult(t *testing.T) {
	w := ctNew(t, time.Minute)
	w.withName(ctSIDa, "Ann Lee")
	h1, _ := w.host(ctSIDa, `OLDDOM\ann`, 1)
	w.rt.Detach(h1)
	h2, _ := w.host(ctSIDa, `NEWDOM\ann`, 1)
	w.online(link.FeatureSupportRequests)
	w.send(h2, "l1", "hi")
	if u := w.up.last("request_msg")["user"].(map[string]any); u["login"] != `NEWDOM\ann` {
		t.Fatalf("%v", u)
	}
}

// ---- local validation ----

func TestCT_TextValidation(t *testing.T) {
	w := ctNew(t, time.Minute)
	w.withName(ctSIDa, "Ann Lee")
	h, rec := w.host(ctSIDa, `DESK\ann`, 1)
	w.online(link.FeatureSupportRequests)
	cases := []struct {
		name, text, errcode string
	}{
		{"nul", "a\x00b", "text_invalid"},
		{"bell", "a\x07b", "text_invalid"},
		{"toolong", strings.Repeat("я", 4001), "text_too_long"},
	}
	for i, c := range cases {
		cmid := fmt.Sprintf("v%d", i)
		w.send(h, cmid, c.text)
		a := rec.last("chat_ack")
		if a["cmid"] != cm(cmid) || a["ok"] != false || a["error"] != c.errcode {
			t.Errorf("%s: %v", c.name, a)
		}
	}
	if len(w.up.all("request_msg")) != 0 {
		t.Fatal("an invalid text reached the relay")
	}
	// allowed: tab, newline, CR, exactly 4000 characters
	w.send(h, "ok1", "line1\r\n\tline2")
	w.ack("ok1", 1)
	w.send(h, "ok2", strings.Repeat("я", 4000))
	if got := cmids(w.up.all("request_msg")); strings.Join(got, ",") != "ok1,ok2" {
		t.Fatalf("valid texts were refused: %v", got)
	}
}

// ---- profile ----

func TestCT_ProfileSetValidatesWritesAndSendsConfig(t *testing.T) {
	w := ctNew(t, time.Minute)
	h, rec := w.host(ctSIDa, `DESK\ann`, 1)
	for name, in := range map[string]string{
		"empty": "", "blank": "   \t ", "control": "Ann\x01Lee", "newline": "Ann\nLee", "101": strings.Repeat("x", 101),
	} {
		w.fromTray(h, map[string]any{"t": "profile_set", "full_name": in, "company": "ACME"})
		r := rec.last("profile_result")
		if r == nil || r["ok"] != false || r["error"] != "invalid" {
			t.Errorf("%s: %v", name, r)
		}
		if c := rec.last("tray_config"); c["full_name"] != nil {
			t.Errorf("%s: invalid name kept: %v", name, c["full_name"])
		}
	}
	cfgs := len(rec.all("tray_config"))
	w.fromTray(h, map[string]any{"t": "profile_set", "full_name": "  Анна Иванова  ", "company": "ACME"})
	r := rec.last("profile_result")
	if r["ok"] != true || r["full_name"] != "Анна Иванова" {
		t.Fatalf("%v", r)
	}
	if len(rec.all("tray_config")) != cfgs+1 || rec.last("tray_config")["full_name"] != "Анна Иванова" {
		t.Fatalf("no fresh tray_config: %v", rec.last("tray_config"))
	}
	// exactly 100 characters (multi-byte) is fine
	w.fromTray(h, map[string]any{"t": "profile_set", "full_name": strings.Repeat("ж", 100), "company": "ACME"})
	if r := rec.last("profile_result"); r["ok"] != true {
		t.Fatalf("100 characters refused: %v", r)
	}
}

func TestCT_ValidNameAndSID(t *testing.T) {
	if n, ok := requests.ValidName("  Ann Lee "); !ok || n != "Ann Lee" {
		t.Fatalf("%q %v", n, ok)
	}
	for _, bad := range []string{"", "  ", "a\x00b", "a\u0085b", strings.Repeat("x", 101)} {
		if _, ok := requests.ValidName(bad); ok {
			t.Errorf("%q accepted", bad)
		}
	}
	for _, good := range []string{"S-1-5-21-1-2-3-1001", "S-1-5-18", "S-1-5-32-544"} {
		if !requests.ValidSID(good) {
			t.Errorf("%s refused", good)
		}
	}
	for _, bad := range []string{"", "S-1-", "S-2-5-18", "S-1-5-x", "s-1-5-18", "S-1-5-18 ", "S-1-" + strings.Repeat("1", 181)} {
		if requests.ValidSID(bad) {
			t.Errorf("%q accepted", bad)
		}
	}
}
