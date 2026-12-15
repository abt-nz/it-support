// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package requests

import (
	"encoding/json"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// Host is the service's end of one tray host pipe. Send must not block for long (the tray manager gives
// every host its own writer queue).
type Host interface {
	Send(v any) error
}

// Uplink is the relay link as the router needs it.
type Uplink interface {
	Send(v any) error
	Reply(id string, fields map[string]any) error
	ReplyError(id, code string) error
}

// Config configures a Router.
type Config struct {
	Up     Uplink
	PCName string // shown in the tray window (the relay uses its own name of the PC row)
	Logf   func(string, ...any)
	// AckTimeout is how long a request_msg waits for its ack (15 s by contract).
	AckTimeout time.Duration
	// ResendFirst is the wait before a stalled head is resent on the same tunnel (30 s), ResendEvery the wait
	// before every later resend (60 s).
	ResendFirst time.Duration
	ResendEvery time.Duration
	// SyncEvery is the least gap between two request_sync of one SID (5 s); extra ones are coalesced.
	// Negative: no limit (tests).
	SyncEvery time.Duration
	Now       func() time.Time
}

// Contract defaults.
const (
	AckTimeout  = 15 * time.Second
	ResendFirst = 30 * time.Second
	ResendEvery = 60 * time.Second
	SyncEvery   = 5 * time.Second
)

// HostRef is a registered tray host.
type HostRef struct {
	id   Identity
	h    Host
	seq  int
	gone bool
	tray trayLog // guarded by Router.mu
}

type trayLog struct {
	seen             bool
	icon             bool
	err              string
	winStart, noteAt time.Time
	n, dropped       int
}

// Identity returns who the host belongs to.
func (h *HostRef) Identity() Identity { return h.id }

type user struct {
	sid     string
	login   string
	name    string // the current valid full name ("" = none); memory only, the tray host keeps it in its HKCU
	company string // the current valid company ("" = none); same
	hosts   []*HostRef
	out     outbox

	profileAt []time.Time // profile_set times in the last minute
	lastSync  time.Time
	syncTimer *time.Timer // a coalesced request_sync waiting for the end of the window
}

// Router routes the request channel between the tray hosts and the relay.
type Router struct {
	cfg Config

	mu     sync.Mutex
	users  map[string]*user
	online bool // tunnel up (past welcome)
	agreed bool // the relay listed support_requests in this welcome
	seq    int
}

// New builds a router. Until OnConnected the chat is "offline".
func New(cfg Config) *Router {
	if cfg.Logf == nil {
		cfg.Logf = func(string, ...any) {}
	}
	if cfg.AckTimeout <= 0 {
		cfg.AckTimeout = AckTimeout
	}
	if cfg.Now == nil {
		cfg.Now = time.Now
	}
	if cfg.ResendFirst <= 0 {
		cfg.ResendFirst = ResendFirst
	}
	if cfg.ResendEvery <= 0 {
		cfg.ResendEvery = ResendEvery
	}
	if cfg.SyncEvery == 0 {
		cfg.SyncEvery = SyncEvery
	}
	return &Router{cfg: cfg, users: map[string]*user{}}
}

// action runs after the router lock is released (host and link writes never happen under it).
type action func()

func run(acts []action) {
	for _, a := range acts {
		a()
	}
}

// chatLocked is tray_config.chat. mu held.
func (r *Router) chatLocked() string {
	switch {
	case !r.online:
		return ChatOffline
	case !r.agreed:
		return ChatUnsupported
	}
	return ChatAvailable
}

func (r *Router) configFor(u *user, chat string) TrayConfig {
	cfg := TrayConfig{T: "tray_config", Chat: chat, Login: u.login, PCName: r.cfg.PCName}
	// ALWAYS validated: a stored name that is not valid is "no name".
	if name, ok := ValidName(u.name); ok {
		cfg.FullName = &name
	}
	if company, ok := ValidCompany(u.company); ok {
		cfg.Company = &company
	}
	return cfg
}

func hostsOf(u *user) []*HostRef { return append([]*HostRef(nil), u.hosts...) }

func sendAll(hosts []*HostRef, v any) int {
	n := 0
	for _, h := range hosts {
		if h.h.Send(v) == nil {
			n++
		}
	}
	return n
}

// configActions builds the tray_config send for every host of u. mu held.
func (r *Router) configActions(u *user) []action {
	cfg := r.configFor(u, r.chatLocked())
	hosts := hostsOf(u)
	return []action{func() { sendAll(hosts, cfg) }}
}

func userRef(u *user) map[string]string { return map[string]string{"sid": u.sid, "login": u.login} }

func (r *Router) syncFrame(u *user) action {
	frame := map[string]any{"t": "request_sync", "user": userRef(u)}
	return func() { _ = r.cfg.Up.Send(frame) }
}

// syncAction is a request_sync for u at most once per SyncEvery; a request inside the window is coalesced
// into ONE sync at the end of it. mu held.
func (r *Router) syncAction(u *user) []action {
	if u.syncTimer != nil {
		return nil // one is already waiting
	}
	now := r.cfg.Now()
	var wait time.Duration
	if r.cfg.SyncEvery > 0 && !u.lastSync.IsZero() {
		wait = r.cfg.SyncEvery - now.Sub(u.lastSync)
	}
	if wait <= 0 {
		u.lastSync = now
		return []action{r.syncFrame(u)}
	}
	var t *time.Timer
	t = time.AfterFunc(wait, func() {
		r.mu.Lock()
		if u.syncTimer != t {
			r.mu.Unlock()
			return
		}
		u.syncTimer = nil
		var acts []action
		if r.online && r.agreed && len(u.hosts) > 0 {
			u.lastSync = r.cfg.Now()
			acts = append(acts, r.syncFrame(u))
		}
		r.mu.Unlock()
		run(acts)
	})
	u.syncTimer = t
	return nil
}

// forceSyncAction sends a request_sync now (a fresh tunnel: nothing sent on the old one counts). mu held.
func (r *Router) forceSyncAction(u *user) action {
	if u.syncTimer != nil {
		u.syncTimer.Stop()
		u.syncTimer = nil
	}
	u.lastSync = r.cfg.Now()
	return r.syncFrame(u)
}

// Attach registers a tray host after its tray_hello: it gets tray_config and, when the chat is available,
// a request_sync for its user. storedName is the raw tray_hello.full_name ("" when null): when it passes
// ValidName it becomes the SID's current name (the latest valid one wins); storedCompany ("" when null or
// omitted by an older tray host) works the same way with ValidCompany. The returned ref is what Detach and
// FromTray take.
func (r *Router) Attach(id Identity, h Host, storedName, storedCompany string) *HostRef {
	r.mu.Lock()
	r.seq++
	ref := &HostRef{id: id, h: h, seq: r.seq}
	u := r.users[id.SID]
	if u == nil {
		u = &user{sid: id.SID}
		r.users[id.SID] = u
	}
	u.login = id.Login
	u.hosts = append(u.hosts, ref)
	changed := false
	if name, ok := ValidName(storedName); ok && name != u.name {
		u.name, changed = name, true
	}
	if company, ok := ValidCompany(storedCompany); ok && company != u.company {
		u.company, changed = company, true
	}
	var acts []action
	if changed { // the other hosts of the SID learn the new name too
		acts = append(acts, r.configActions(u)...)
	} else {
		cfg := r.configFor(u, r.chatLocked())
		acts = append(acts, func() { _ = h.Send(cfg) })
	}
	if r.online && r.agreed {
		acts = append(acts, r.syncAction(u)...)
	}
	r.mu.Unlock()
	run(acts)
	return ref
}

// Detach removes a tray host (its pipe closed). The user's outbox stays: its messages still go out.
func (r *Router) Detach(ref *HostRef) {
	r.mu.Lock()
	defer r.mu.Unlock()
	ref.gone = true
	u := r.users[ref.id.SID]
	if u == nil {
		return
	}
	for i, h := range u.hosts {
		if h == ref {
			u.hosts = append(u.hosts[:i], u.hosts[i+1:]...)
			break
		}
	}
	r.dropIfIdleLocked(u)
}

// dropIfIdleLocked forgets a user with no host and nothing queued. mu held.
func (r *Router) dropIfIdleLocked(u *user) {
	if len(u.hosts) == 0 && len(u.out.q) == 0 && r.users[u.sid] == u {
		if u.syncTimer != nil {
			u.syncTimer.Stop()
			u.syncTimer = nil
		}
		delete(r.users, u.sid)
	}
}

// Hosts is the number of tray hosts of sid (tests, logs).
func (r *Router) Hosts(sid string) int {
	r.mu.Lock()
	defer r.mu.Unlock()
	if u := r.users[sid]; u != nil {
		return len(u.hosts)
	}
	return 0
}

// Queued is the number of unsent messages of sid (tests).
func (r *Router) Queued(sid string) int {
	r.mu.Lock()
	defer r.mu.Unlock()
	if u := r.users[sid]; u != nil {
		return len(u.out.q)
	}
	return 0
}

// ---- tunnel state ----

// OnConnected is called after every welcome: the tray hosts learn the chat state, every connected user is
// synced, and a stalled or unsent head is (re)sent at once with its original cmid.
func (r *Router) OnConnected(w link.Welcome) {
	r.mu.Lock()
	r.online = true
	r.agreed = w.Has(link.FeatureSupportRequests)
	var acts []action
	for _, u := range r.users {
		for _, p := range u.out.q {
			p.attempts = 0 // a new welcome starts the backoff over: the first stall waits ResendFirst again
		}
		acts = append(acts, r.configActions(u)...)
		if !r.agreed {
			acts = append(acts, r.failAllLocked(u, ErrUnsupported)...)
			continue
		}
		if len(u.hosts) > 0 {
			acts = append(acts, r.forceSyncAction(u))
		}
		for _, p := range u.out.q {
			p.sent, p.stalled = false, false
			p.stopTimer()
		}
		acts = append(acts, r.pumpLocked(u)...)
	}
	r.mu.Unlock()
	run(acts)
}

// OnDisconnected is called when the tunnel drops: the chat goes "offline" and a message in flight goes back to
// waiting (it is resent with the same cmid after the next welcome). Every outbox timer stops.
func (r *Router) OnDisconnected() {
	r.mu.Lock()
	r.online, r.agreed = false, false
	var acts []action
	for _, u := range r.users {
		for _, p := range u.out.q {
			p.sent, p.stalled = false, false
			p.stopTimer()
		}
		if u.syncTimer != nil {
			u.syncTimer.Stop()
			u.syncTimer = nil
		}
		acts = append(acts, r.configActions(u)...)
		if h := u.out.head(); h != nil {
			acts = append(acts, r.ackAction(u, ChatAck{T: "chat_ack", CMID: h.cmid, OK: true, Pending: true}))
		}
	}
	r.mu.Unlock()
	run(acts)
}

func (r *Router) ackAction(u *user, a ChatAck) action {
	hosts := hostsOf(u)
	return func() { sendAll(hosts, a) }
}

// failAllLocked fails every queued message of u with err. mu held.
func (r *Router) failAllLocked(u *user, code string) []action {
	var acts []action
	for _, p := range u.out.drain() {
		acts = append(acts, r.ackAction(u, ChatAck{T: "chat_ack", CMID: p.cmid, OK: false, Error: code}))
	}
	return acts
}

// pumpLocked sends the head of u's outbox when nothing is in flight. mu held.
func (r *Router) pumpLocked(u *user) []action {
	if !r.online || !r.agreed {
		return nil
	}
	p := u.out.head()
	if p == nil || p.sent || p.stalled {
		return nil
	}
	p.sent = true
	frame := map[string]any{
		"t": "request_msg", "cmid": p.cmid, "user": userRef(u),
		"full_name": p.fullName, "company": p.company, "text": p.text, "at": p.at,
	}
	p.stopTimer()
	p.timer = time.AfterFunc(r.cfg.AckTimeout, func() { r.ackTimeout(u, p) })
	return []action{func() {
		if err := r.cfg.Up.Send(frame); err != nil {
			// Tunnel gone between the check and the write: back to waiting (the next welcome resends it).
			r.mu.Lock()
			if !p.dead && u.out.head() == p {
				p.sent = false
				p.stopTimer()
			}
			r.mu.Unlock()
		}
	}}
}

// ackTimeout: the head got no ack in time. It stays at the head (a final chat_ack follows its real ack) and is
// resent with the SAME cmid on the SAME tunnel after ResendFirst, then every ResendEvery, while online.
func (r *Router) ackTimeout(u *user, p *pending) {
	r.mu.Lock()
	if p.dead || u.out.head() != p || !p.sent {
		r.mu.Unlock()
		return
	}
	p.sent, p.stalled = false, true
	p.timer = nil
	wait := r.cfg.ResendEvery
	if p.attempts == 0 {
		wait = r.cfg.ResendFirst
	}
	p.attempts++
	p.resend = time.AfterFunc(wait, func() { r.resendStalled(u, p) })
	r.cfg.Logf("requests: no ack for %s in %s; resending in %s", p.cmid, r.cfg.AckTimeout, wait)
	act := r.ackAction(u, ChatAck{T: "chat_ack", CMID: p.cmid, OK: true, Pending: true})
	r.mu.Unlock()
	act()
}

func (r *Router) resendStalled(u *user, p *pending) {
	r.mu.Lock()
	if p.dead || u.out.head() != p || !p.stalled || !r.online || !r.agreed {
		r.mu.Unlock()
		return
	}
	p.resend = nil
	p.stalled = false
	acts := r.pumpLocked(u)
	r.mu.Unlock()
	run(acts)
}

// ---- tray host -> service (everything here is untrusted user input) ----

func capRunes(s string, n int) string {
	if r := []rune(s); len(r) > n {
		return string(r[:n])
	}
	return s
}

// tray_state logging limits: a user process must not be able to flood (and rotate away) the service log.
const (
	trayStateBurst    = 3                // lines per window per host, besides the first line
	trayStateWindow   = time.Minute      //
	trayStateDropNote = 10 * time.Minute // how rarely the drop count is logged
)

// logTrayState logs a tray_state frame only when (icon, error) changes, at most trayStateBurst times per
// trayStateWindow per host; the rest are counted and dropped, the count is logged at most every trayStateDropNote.
func (r *Router) logTrayState(ref *HostRef, icon bool, e string) {
	now := r.cfg.Now()
	r.mu.Lock()
	ts := &ref.tray
	if ts.seen && ts.icon == icon && ts.err == e {
		r.mu.Unlock()
		return
	}
	ts.seen, ts.icon, ts.err = true, icon, e
	if now.Sub(ts.winStart) >= trayStateWindow {
		ts.winStart, ts.n = now, 0
	}
	if ts.n >= trayStateBurst {
		ts.dropped++
		note := ts.dropped > 0 && now.Sub(ts.noteAt) >= trayStateDropNote
		d := ts.dropped
		if note {
			ts.noteAt, ts.dropped = now, 0
		}
		r.mu.Unlock()
		if note {
			r.cfg.Logf("requests: tray of session %d: %d tray_state frames dropped (rate limit)", ref.id.WTS, d)
		}
		return
	}
	ts.n++
	r.mu.Unlock()
	r.cfg.Logf("requests: tray of session %d: icon=%v error=%q", ref.id.WTS, icon, e)
}

// FromTray handles one JSON frame from a registered tray host. A frame above MaxFrame, an unknown `t` and
// malformed JSON are ignored.
func (r *Router) FromTray(ref *HostRef, payload []byte) {
	if len(payload) > MaxFrame {
		return
	}
	var env struct {
		T string `json:"t"`
	}
	if json.Unmarshal(payload, &env) != nil {
		return
	}
	switch env.T {
	case "tray_state":
		var m TrayState
		if json.Unmarshal(payload, &m) == nil {
			r.logTrayState(ref, m.Icon, capRunes(m.Error, MaxErrorRunes))
		}
	case "profile_set":
		var m ProfileSet
		if json.Unmarshal(payload, &m) == nil {
			r.profileSet(ref, m)
		}
	case "chat_open":
		r.mu.Lock()
		var acts []action
		if u := r.users[ref.id.SID]; u != nil && r.online && r.agreed {
			acts = append(acts, r.syncAction(u)...)
		}
		r.mu.Unlock()
		run(acts)
	case "chat_send":
		var m ChatSend
		if json.Unmarshal(payload, &m) == nil {
			r.chatSend(ref, m)
		}
	}
}

func (r *Router) profileSet(ref *HostRef, m ProfileSet) {
	res := ProfileResult{T: "profile_result"}
	r.mu.Lock()
	u := r.users[ref.id.SID]
	if u == nil {
		r.mu.Unlock()
		return
	}
	now := r.cfg.Now()
	keep := u.profileAt[:0]
	for _, t := range u.profileAt {
		if now.Sub(t) < time.Minute {
			keep = append(keep, t)
		}
	}
	u.profileAt = keep
	if len(u.profileAt) >= ProfileRate {
		r.mu.Unlock()
		res.Error = ErrRateLimited
		_ = ref.h.Send(res)
		return
	}
	u.profileAt = append(u.profileAt, now)
	name, ok := ValidName(m.FullName)
	company, okc := ValidCompany(m.Company)
	if !ok || !okc {
		r.mu.Unlock()
		res.Error = ErrInvalid
		_ = ref.h.Send(res)
		return
	}
	u.name, u.company = name, company
	acts := r.configActions(u)
	r.mu.Unlock()
	res.OK, res.FullName, res.Company = true, name, company
	_ = ref.h.Send(res)
	run(acts)
}

func (r *Router) chatSend(ref *HostRef, m ChatSend) {
	echo := m.CMID
	if len(echo) > MaxCMIDLen {
		echo = ""
	}
	fail := func(code string) {
		_ = ref.h.Send(ChatAck{T: "chat_ack", CMID: echo, OK: false, Error: code})
	}
	if !ValidCMID(m.CMID) {
		fail(ErrBadRequest)
		return
	}
	if code := CheckText(m.Text); code != "" {
		fail(code)
		return
	}
	r.mu.Lock()
	u := r.users[ref.id.SID]
	if u == nil || r.online && !r.agreed {
		r.mu.Unlock()
		fail(ErrUnsupported)
		return
	}
	if u.out.has(m.CMID) { // never queued twice
		r.mu.Unlock()
		fail(ErrBadRequest)
		return
	}
	name, _ := ValidName(u.name)
	if name == "" {
		r.mu.Unlock()
		fail(ErrNameRequired)
		return
	}
	company, _ := ValidCompany(u.company)
	if company == "" {
		r.mu.Unlock()
		fail(ErrCompanyRequired)
		return
	}
	if u.out.full() {
		r.mu.Unlock()
		fail(ErrOutboxFull)
		return
	}
	u.out.add(&pending{cmid: m.CMID, text: m.Text, fullName: name, company: company, at: r.cfg.Now().UTC().Format(time.RFC3339)})
	acts := r.pumpLocked(u)
	waiting := !r.online || len(u.out.q) > 1
	r.mu.Unlock()
	if waiting {
		_ = ref.h.Send(ChatAck{T: "chat_ack", CMID: m.CMID, OK: true, Pending: true})
	}
	run(acts)
}

// ---- relay -> service ----

// HandleRelay consumes the request_* frames of the relay and reports whether it did.
func (r *Router) HandleRelay(m link.Message) bool {
	switch m.T {
	case "request_ack":
		r.onAck(m)
	case "request_thread":
		r.onThread(m)
	case "request_reply":
		r.onReply(m)
	case "request_state":
		r.onState(m)
	default:
		return false
	}
	return true
}

type userIn struct {
	SID   string `json:"sid"`
	Login string `json:"login"`
}

func (r *Router) onAck(m link.Message) {
	var a struct {
		CMID      string `json:"cmid"`
		OK        bool   `json:"ok"`
		RequestID string `json:"request_id"`
		MsgID     int    `json:"msg_id"`
		At        string `json:"at"`
		Error     string `json:"error"`
	}
	if m.Decode(&a) != nil || a.CMID == "" {
		return
	}
	r.mu.Lock()
	var owner *user
	for _, u := range r.users {
		if u.out.has(a.CMID) {
			owner = u
			break
		}
	}
	if owner == nil { // a duplicate ack of a resend: nothing waits for it
		r.mu.Unlock()
		return
	}
	owner.out.remove(a.CMID)
	ack := ChatAck{T: "chat_ack", CMID: a.CMID, OK: a.OK, RequestID: a.RequestID, MsgID: a.MsgID, At: a.At, Error: a.Error}
	if !a.OK && ack.Error == "" {
		ack.Error = "unavailable"
	}
	acts := []action{r.ackAction(owner, ack)}
	acts = append(acts, r.pumpLocked(owner)...)
	r.dropIfIdleLocked(owner)
	r.mu.Unlock()
	run(acts)
}

func (r *Router) hostsOfSID(sid string) []*HostRef {
	r.mu.Lock()
	defer r.mu.Unlock()
	if u := r.users[sid]; u != nil {
		return hostsOf(u)
	}
	return nil
}

func (r *Router) onThread(m link.Message) {
	var t struct {
		User        userIn          `json:"user"`
		RequestID   *string         `json:"request_id"`
		State       *string         `json:"state"`
		CloseReason string          `json:"close_reason"`
		Messages    json.RawMessage `json:"messages"`
		LastID      int             `json:"last_id"`
		SeenUpto    int             `json:"seen_upto"`
	}
	if m.Decode(&t) != nil || !validSID(t.User.SID) {
		return
	}
	hosts := r.hostsOfSID(t.User.SID)
	if len(hosts) == 0 {
		return
	}
	msgs := t.Messages
	if len(msgs) == 0 || string(msgs) == "null" {
		msgs = json.RawMessage("[]")
	}
	n := sendAll(hosts, ChatThread{T: "chat_thread", RequestID: t.RequestID, State: t.State, CloseReason: t.CloseReason,
		Messages: msgs, LastID: t.LastID, SeenUpto: t.SeenUpto})
	if n == 0 || t.RequestID == nil {
		return
	}
	var list []struct {
		ID   int    `json:"id"`
		From string `json:"from"`
	}
	_ = json.Unmarshal(msgs, &list)
	upto := 0
	for _, x := range list {
		if x.From == "support" && x.ID > upto {
			upto = x.ID
		}
	}
	if upto > 0 {
		_ = r.cfg.Up.Send(map[string]any{"t": "request_shown", "user": map[string]string{"sid": t.User.SID},
			"request_id": *t.RequestID, "upto_msg_id": upto})
	}
}

func (r *Router) onReply(m link.Message) {
	var q struct {
		ID        string          `json:"id"`
		User      userIn          `json:"user"`
		RequestID string          `json:"request_id"`
		Msg       json.RawMessage `json:"msg"`
	}
	if m.Decode(&q) != nil {
		return
	}
	id := q.ID
	if id == "" {
		id = m.ID
	}
	if !r.Agreed() { // the relay gates on the feature; an unexpected one is answered, never shown
		_ = r.cfg.Up.ReplyError(id, ErrUnsupported)
		return
	}
	var msg struct {
		ID   int    `json:"id"`
		From string `json:"from"`
		Text string `json:"text"`
	}
	if !validSID(q.User.SID) || q.RequestID == "" || json.Unmarshal(q.Msg, &msg) != nil || msg.ID <= 0 || msg.From != "support" {
		_ = r.cfg.Up.ReplyError(id, ErrBadRequest)
		return
	}
	n := sendAll(r.hostsOfSID(q.User.SID), ChatMsg{T: "chat_msg", RequestID: q.RequestID, Msg: q.Msg})
	_ = r.cfg.Up.Reply(id, map[string]any{"shown": n})
}

func (r *Router) onState(m link.Message) {
	var s struct {
		User      userIn `json:"user"`
		RequestID string `json:"request_id"`
		State     string `json:"state"`
		SeenUpto  int    `json:"seen_upto"`
		Reason    string `json:"reason"`
	}
	if m.Decode(&s) != nil || !validSID(s.User.SID) || s.RequestID == "" || (s.State != "open" && s.State != "closed") {
		return
	}
	sendAll(r.hostsOfSID(s.User.SID), ChatState{T: "chat_state", RequestID: s.RequestID, State: s.State, SeenUpto: s.SeenUpto, Reason: s.Reason})
}

// Agreed reports a live tunnel whose welcome listed the feature.
func (r *Router) Agreed() bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.online && r.agreed
}
