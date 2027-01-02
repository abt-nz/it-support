// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"hash"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/ops"
	"github.com/google/uuid"
)

// request is the union of the §A R→D request bodies the manager serves.
type request struct {
	T          string          `json:"t"`
	ID         string          `json:"id"`
	SessionID  string          `json:"session_id"`
	Reason     string          `json:"reason"`
	Monitor    *int            `json:"monitor"`
	FPSMax     int             `json:"fps_max"`
	Quality    int             `json:"quality"`
	Keyframe   bool            `json:"keyframe"`
	Ev         json.RawMessage `json:"ev"`
	TransferID string          `json:"transfer_id"`
	Shell      string          `json:"shell"`
	Command    string          `json:"command"`
	RunAs      string          `json:"run_as"`
	TimeoutS   int             `json:"timeout_s"`
	MaxOutput  int             `json:"max_output"`
	Path       string          `json:"path"`
	Name       string          `json:"name"` // file_put without path: the file name on the user's Desktop
	Size       int64           `json:"size"`
	SHA256     string          `json:"sha256"`
	Overwrite  bool            `json:"overwrite"`
	MaxBytes   int64           `json:"max_bytes"`
	Text       *string         `json:"text"`
	Corner     string          `json:"corner"` // indicator_place (place.go)
	// background jobs (feature "jobs")
	JobID         string `json:"job_id"`
	ParticipantID string `json:"participant_id"`
	Stream        string `json:"stream"`
	Offset        int64  `json:"offset"`
	// stall report (feature "job_stall")
	StallSeq int `json:"stall_seq"`
	Index    int `json:"index"`
	// AI actions (feature "ai_actions"): raw, so that a malformed one is dropped and the request still served.
	AIAction json.RawMessage `json:"ai_action"`
	// input of the web viewer (feature "input_guard"): raw, so that a malformed one does not drop the input.
	Viewer json.RawMessage `json:"viewer"`
}

// OnConnected implements link.Handler: it notes whether this tunnel's relay serves the AI actions. A session lives
// on one tunnel, so the answer does not change within a session.
func (m *Manager) OnConnected(w link.Welcome) {
	m.mu.Lock()
	m.aiActions = w.Has(link.FeatureAIActions) && !m.quick
	m.mu.Unlock()
}

// OnDisconnected implements link.Handler: without the tunnel the relay
// cannot journal or record, so the session ends here too (the relay ends its
// side as tunnel_lost).
func (m *Manager) OnDisconnected(error) {
	for _, s := range m.liveSnapshot() {
		m.logf("session %s: tunnel lost", s.id)
		m.end(s, "", false)
	}
}

// OnBinary implements link.Handler: R→D CHUNKs of file_put.
func (m *Manager) OnBinary(frame []byte) {
	if len(frame) > 0 && frame[0] == link.FrameChunk {
		m.uploads.Feed(frame)
	}
}

// OnMessage implements link.Handler. It runs on the link's read goroutine:
// anything that waits runs on its own goroutine.
func (m *Manager) OnMessage(msg link.Message) {
	switch msg.T {
	case "session_start":
		var req startReq
		if err := msg.Decode(&req); err != nil {
			m.replyErr(msg.ID, "bad_request")
			return
		}
		go m.start(req)
		return
	case "session_join":
		var req joinReq
		if err := msg.Decode(&req); err != nil {
			m.replyErr(msg.ID, "bad_request")
			return
		}
		go m.join(req)
		return
	case "session_leave":
		var req leaveReq
		if err := msg.Decode(&req); err != nil {
			m.replyErr(msg.ID, "bad_request")
			return
		}
		go m.leave(req)
		return
	}
	var req request
	if err := msg.Decode(&req); err != nil {
		m.replyErr(msg.ID, "bad_request")
		return
	}
	switch req.T {
	case "session_stop":
		m.stop(req)
	case "screen_config":
		m.screenConfig(req)
	case "input":
		m.input(req)
	case "screenshot":
		go m.screenshot(req)
	case "indicator_place":
		go m.indicatorPlace(req)
	case "clip_get":
		go m.clipGet(req)
	case "clip_set":
		go m.clipSet(req)
	case "paste_text":
		go m.pasteText(req) // an input before it is with the helper already: a click stays before the paste
	case "exec":
		go m.exec(req)
	case "job_start":
		go m.jobStart(req)
	case "job_status":
		go m.jobStatus(req)
	case "job_output":
		go m.jobOutput(req)
	case "job_kill":
		go m.jobKill(req)
	case "job_release":
		go m.jobRelease(req)
	case "job_report":
		go m.jobReport(req)
	case "job_shot":
		go m.jobShot(req)
	case "file_list":
		go m.fileList(req)
	case "file_get":
		go m.fileGet(req)
	case "file_put":
		m.filePut(req) // synchronous: its CHUNKs follow on this same read goroutine
	default:
		m.replyErr(req.ID, "unsupported: "+req.T)
	}
}

// gate returns the session and helper for a request, or the error code.
// Nothing is served unless the session is active AND the helper confirmed
// the on-screen indicator AND that helper is still there.
func (m *Manager) gate(sessionID string) (*sess, *helperConn, string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	s := m.lookupLocked(sessionID)
	if s == nil {
		return nil, nil, "no_session: no such session on this PC"
	}
	if !s.servingLocked() {
		return nil, nil, notActive
	}
	return s, s.hc, ""
}

const notActive = "not_active: the session is not active on the PC (indicator not confirmed)"

// gateOwn is gate for what the service does itself, without the helper (commands and files): it also asks whether
// the helper is still there.
func (m *Manager) gateOwn(sessionID string) (*sess, string) {
	s, hc, code := m.gate(sessionID)
	if code == "" && !m.helperThere(hc) {
		return nil, notActive
	}
	return s, code
}

// stillThereWait is how long helperThere waits for its write: a helper that takes nothing counts as not there.
const stillThereWait = 2 * time.Second

// helperThere writes to the helper's pipe. That the helper has closed it may stay unread for as long as readHelper
// waits for the relay, while a write to it fails at once. The helper ignores the message. On a quick PC the pipe is
// inside the process and nothing is written.
func (m *Manager) helperThere(hc *helperConn) bool {
	m.mu.Lock()
	quick := m.quick
	m.mu.Unlock()
	if quick {
		return true
	}
	sent := make(chan error, 1)
	go func() { sent <- hc.send(map[string]any{"t": "still_there"}) }()
	limit := time.NewTimer(stillThereWait)
	defer limit.Stop()
	select {
	case err := <-sent:
		return err == nil
	case <-limit.C:
		return false
	}
}

func (m *Manager) stop(req request) {
	m.mu.Lock()
	s := m.lookupLocked(req.SessionID)
	m.mu.Unlock()
	if s != nil {
		m.logf("session %s: stopped by the relay (%s)", s.id, req.Reason)
		m.end(s, "", false)
	}
}

func clamp(v, lo, hi, def int) int {
	if v == 0 {
		return def
	}
	if v < lo {
		return lo
	}
	if v > hi {
		return hi
	}
	return v
}

func (m *Manager) screenConfig(req request) {
	mon := 0
	if req.Monitor != nil {
		mon = *req.Monitor
	}
	if mon < 0 || mon > 255 {
		return
	}
	cfg := streamCfg{Monitor: mon, FPSMax: clamp(req.FPSMax, 1, 30, 2), Quality: clamp(req.Quality, 1, 100, 60)}
	m.mu.Lock()
	s := m.lookupLocked(req.SessionID)
	m.mu.Unlock()
	if s == nil {
		return
	}
	// Stored and sent under one hold of startMu: no other stream_start comes between the two, so the keyframe and the
	// cause decided here are those of the settings that are sent.
	s.startMu.Lock()
	defer s.startMu.Unlock()
	m.mu.Lock()
	// A keyframe is due when the relay asks for one or the monitor changes; an fps/quality-only change keeps the stream.
	newMonitor := s.cfg == nil || s.cfg.Monitor != cfg.Monitor
	keyframe := req.Keyframe || newMonitor
	changed := s.cfg == nil || *s.cfg != cfg
	cause := restartRelay
	switch {
	case s.cfg == nil:
		cause = restartFirst
	case s.cfg.Monitor != cfg.Monitor:
		cause = restartMonitor
	}
	s.cfg = &cfg
	hc := s.hc
	ready := s.servingLocked()
	m.mu.Unlock()
	if !ready {
		return
	}
	if req.Keyframe && !newMonitor {
		// A full picture of the running stream: the pump asks for it when the path is free, and one does for all who
		// ask meanwhile. New settings go to the helper at once.
		if changed {
			m.startStreamLocked(s, hc, cfg, false, cause, false)
		}
		s.gate.requestKey(cause)
		return
	}
	m.startStreamLocked(s, hc, cfg, keyframe, cause, false)
}

func (m *Manager) input(req request) {
	s, hc, code := m.gate(req.SessionID)
	if code != "" {
		return // input before the indicator is confirmed is dropped, never queued
	}
	if len(req.Ev) == 0 || len(req.Ev) > 1<<20 || req.Ev[0] != '[' {
		return
	}
	m.noteAction(s, req.AIAction)
	viewer := string(req.Viewer) == "true"
	if m.logonOK() && bytes.Contains(req.Ev, []byte(`"sas"`)) {
		m.inputWithSAS(s, hc, req.Ev, viewer)
		return
	}
	_ = hc.send(inputMsg(req.Ev, viewer))
}

// inputMsg is the S→H input message; viewer marks the input of the web viewer and is left out otherwise.
func inputMsg(ev json.RawMessage, viewer bool) map[string]any {
	msg := map[string]any{"t": "input", "ev": ev}
	if viewer {
		msg["viewer"] = true
	}
	return msg
}

// inputWithSAS forwards the events of an input message except {k:"sas"}, which the helper cannot perform (SendInput
// cannot produce the secure attention sequence): the service strips it and calls SendSAS itself. The events before it
// are sent to the helper first, but the helper injects them on its own thread, so the order of the sequence relative
// to the keys sent just before it is best effort (a caller that needs a key to land first sends it in an earlier
// message). An event that does not parse goes on to the helper, which skips what it does not know.
func (m *Manager) inputWithSAS(s *sess, hc *helperConn, ev json.RawMessage, viewer bool) {
	var evs []json.RawMessage
	if json.Unmarshal(ev, &evs) != nil {
		_ = hc.send(inputMsg(ev, viewer))
		return
	}
	var keep []json.RawMessage
	there := true // once false it is not asked again: every question may take stillThereWait, on the link's reader
	flush := func() {
		if len(keep) == 0 {
			return
		}
		if b, err := json.Marshal(keep); err == nil {
			_ = hc.send(inputMsg(b, viewer))
		}
		keep = nil
	}
	for _, e := range evs {
		var k struct {
			K string `json:"k"`
		}
		if json.Unmarshal(e, &k) == nil && k.K == "sas" {
			flush()
			// the service sends it itself: dropped, as input without an indicator is
			if there = there && m.helperThere(hc); there {
				m.sendSAS(s)
			}
			continue
		}
		keep = append(keep, e)
	}
	flush()
}

// sendSAS sends Ctrl+Alt+Del through the service's SendSAS hook (SetSAS). It reaches the console session only: for a
// session pinned anywhere else, or with no hook, the failure is logged and told to the relay (D→R `error`
// sas_failed, which an old relay ignores).
func (m *Manager) sendSAS(s *sess) {
	m.mu.Lock()
	send, win, pinned := m.sas, s.win, s.winSet
	m.mu.Unlock()
	fail := func(detail string) {
		m.logf("session %s: sas_failed: %s", s.id, detail)
		_ = m.up.Send(map[string]any{"t": "error", "session_id": s.id, "error": "sas_failed", "detail": detail})
	}
	cl, _ := m.launcher.(ConsoleLauncher)
	if send == nil || cl == nil {
		fail("unsupported")
		return
	}
	if c, ok := cl.ConsoleSession(); !ok || !pinned || c != win {
		fail("not the console session")
		return
	}
	if err := send(); err != nil {
		fail(err.Error())
	}
}

// SetSAS installs the hook that sends the secure attention sequence (Windows: SendSAS from sas.dll, called by the
// service process). Call it before the link runs; without it {k:"sas"} fails with sas_failed.
func (m *Manager) SetSAS(send func() error) {
	m.mu.Lock()
	m.sas = send
	m.mu.Unlock()
}

// execWinSession is the Windows session whose user run_as=user commands run as: the one the support session is
// pinned to (the target user), 0 when it is not pinned (ops then picks the active session). Caller holds m.mu.
func execWinSession(s *sess) uint32 {
	if s.winSet {
		return s.win
	}
	return 0
}

// execTargetSID is the SID execWinSession's session is pinned to (see ops.ExecRequest.TargetSID). Caller holds m.mu.
func execTargetSID(s *sess) string {
	if s.winSet {
		return s.targetSID
	}
	return ""
}

func (m *Manager) exec(req request) {
	s, code := m.gateOwn(req.SessionID)
	if code != "" {
		m.replyErr(req.ID, code)
		return
	}
	er := ops.ExecRequest{Shell: req.Shell, Command: req.Command, RunAs: req.RunAs,
		TimeoutS: req.TimeoutS, MaxOutput: req.MaxOutput}
	m.mu.Lock()
	quick := m.quick
	er.WinSession, er.TargetSID = execWinSession(s), execTargetSID(s)
	m.mu.Unlock()
	if quick {
		// A quick-support exe has no service: the command runs with the user's own rights. "user" (and the
		// unset default) map to the process itself; "system" is refused rather than silently downgraded.
		if er.RunAs == "system" {
			m.replyErr(req.ID, "bad_request: run_as=system is unavailable on a quick-support PC (no service; the program runs with the user's rights)")
			return
		}
		er.Self = true
	}
	done := func() {}
	if n := er; n.Normalize() == nil { // a request that Exec refuses shows nothing
		m.noteAction(s, req.AIAction)
		done = m.beginCommand(s, req.AIAction, n.Shell, n.RunAs)
	}
	res, err := ops.Exec(s.ctx, er)
	done() // before the reply: the relay's next action must not come first
	if err != nil {
		m.logStartFailure(s, "exec", err)
		m.replyErr(req.ID, err.Error())
		return
	}
	m.reply(req.ID, map[string]any{"exit_code": res.ExitCode, "stdout": res.Stdout, "stderr": res.Stderr,
		"truncated": res.Truncated, "duration_ms": res.DurationMs, "timed_out": res.TimedOut})
}

func (m *Manager) fileList(req request) {
	s, code := m.gateOwn(req.SessionID)
	if code != "" {
		m.replyErr(req.ID, code)
		return
	}
	m.noteAction(s, req.AIAction)
	entries, truncated, err := ops.List(req.Path)
	if err != nil {
		m.replyErr(req.ID, err.Error())
		return
	}
	if entries == nil {
		entries = []ops.Entry{}
	}
	m.reply(req.ID, map[string]any{"entries": entries, "truncated": truncated})
}

func (m *Manager) fileGet(req request) {
	s, code := m.gateOwn(req.SessionID)
	if code != "" {
		m.replyErr(req.ID, code)
		return
	}
	m.noteAction(s, req.AIAction)
	path, size, sum, err := ops.PrepareGet(req.Path, req.MaxBytes)
	if err != nil {
		m.replyErr(req.ID, err.Error())
		return
	}
	m.reply(req.ID, map[string]any{"size": size, "sha256": sum})
	if err := ops.StreamGet(s.ctx, path, size, req.TransferID, m.up.SendBinary); err != nil {
		m.logf("session %s: file_get stream: %s", s.id, logText(err))
	}
}

// logText is err as daemon.log may hold it. The text of an *ops.Error can name a file, so only its code and error
// number are given; any other error here is a failed send, which names no file.
func logText(err error) string {
	var e *ops.Error
	if !errors.As(err, &e) {
		return err.Error()
	}
	if e.Errno == 0 {
		return e.Code
	}
	return fmt.Sprintf("%s errno=%d", e.Code, uintptr(e.Errno))
}

// logStartFailure writes what could not be started, when err is a failed start of a command (kind "exec" or "job").
// The line never holds the command, an account or the error text.
func (m *Manager) logStartFailure(s *sess, kind string, err error) {
	var e *ops.Error
	if !errors.As(err, &e) || e.Start == nil {
		return
	}
	image := ""
	if e.Start.Image != "" {
		image = " image=" + e.Start.Image
	}
	m.logf("session %s: command not started: kind=%s step=%s program=%s run_as=%s win_session=%d errno=%d%s",
		s.id, kind, e.Start.Step, e.Start.Program, e.Start.RunAs, e.Start.WinSession, uintptr(e.Errno), image)
}

func (m *Manager) filePut(req request) {
	s, code := m.gateOwn(req.SessionID)
	if code != "" {
		m.replyErr(req.ID, code)
		return
	}
	id := req.ID
	pr := ops.PutRequest{TransferID: req.TransferID, Path: req.Path, Name: req.Name, Size: req.Size,
		SHA256: req.SHA256, Overwrite: req.Overwrite, Owner: req.SessionID}
	m.mu.Lock()
	pr.WinSession, pr.TargetSID, pr.Self = execWinSession(s), execTargetSID(s), m.quick
	m.mu.Unlock()
	m.noteAction(s, req.AIAction)
	m.beforeUpload()
	err := m.uploads.Begin(s.ctx, pr, func(path string, err error) {
		if err != nil {
			m.replyPutErr(id, err)
			return
		}
		m.reply(id, map[string]any{"path": path})
	})
	if err != nil {
		m.replyPutErr(id, err)
	}
}

// replyPutErr is replyErr with the real place of a redirected folder in a field of its own (it is text from the PC).
func (m *Manager) replyPutErr(id string, err error) {
	var e *ops.Error
	if !errors.As(err, &e) || e.RealPath == "" {
		m.replyErr(id, err.Error())
		return
	}
	m.replyErrFields(id, err.Error(), map[string]any{"real_path": e.RealPath})
}

func (m *Manager) clipGet(req request) {
	s, _, code := m.gate(req.SessionID)
	if code != "" {
		m.replyErr(req.ID, code)
		return
	}
	ans, code := m.clipAsk(s, req, map[string]any{"t": "clip_get"})
	switch code {
	case "busy":
		code = "busy: another clipboard action is running on the PC"
	case "timeout":
		code = "timeout: the clipboard did not answer"
	}
	if code != "" {
		m.replyErr(req.ID, code)
		return
	}
	if ans.err == "too_large" {
		m.replyErr(req.ID, "too_large: clipboard text is over the 1 MiB limit")
		return
	}
	if ans.err != "" {
		m.replyErr(req.ID, clipRefusal(ans.err))
		return
	}
	// The same 1 MiB cap as clip_set: a bigger clipboard is not sent to the relay (and so not to a model).
	if len(ans.text) > MaxClipBytes {
		m.replyErr(req.ID, fmt.Sprintf("too_large: clipboard text is %d bytes, over the 1 MiB limit", len(ans.text)))
		return
	}
	m.reply(req.ID, map[string]any{"text": ans.text})
}

// clipSet answers ok only with the helper's word that Windows took the text: "confirmed".
func (m *Manager) clipSet(req request) {
	s, _, code := m.gate(req.SessionID)
	if code != "" {
		m.replyErr(req.ID, code)
		return
	}
	if req.Text == nil {
		m.replyErr(req.ID, "bad_request: text required")
		return
	}
	if len(*req.Text) > MaxClipBytes {
		m.replyErr(req.ID, "too_large: clipboard text over 1 MiB")
		return
	}
	ans, code := m.clipAsk(s, req, map[string]any{"t": "clip_set", "text": *req.Text})
	switch code {
	case "busy":
		code = "busy: another clipboard action is running on the PC; nothing was changed"
	case "timeout":
		code = "timeout: the PC's program did not answer; it is not known whether the text was replaced"
	case "helper_lost":
		code = "helper_lost: the PC's program was lost; it is not known whether the text was replaced"
	}
	if code != "" {
		m.replyErr(req.ID, code)
		return
	}
	if ans.err != "" {
		m.replyErr(req.ID, clipRefusal(ans.err))
		return
	}
	m.reply(req.ID, map[string]any{"confirmed": true})
}

// clipAsk runs one clipboard request with the session's helper; it is not sent again. code says why there is no answer
// of the helper: "busy", "helper_lost", "timeout", "session_ended" or an error of the gate.
func (m *Manager) clipAsk(s *sess, req request, ask map[string]any) (ans clipAnswer, code string) {
	if !lockWithin(s.ctx, &s.clipMu, pasteLockWait) {
		if s.ctx.Err() != nil {
			return ans, "session_ended"
		}
		return ans, "busy"
	}
	defer s.clipMu.Unlock()
	_, hc, code := m.gate(req.SessionID) // looked at after the wait: the helper may have been replaced meanwhile
	if code != "" {
		return ans, code
	}
	m.noteAction(s, req.AIAction)

	id := uuid.NewString()
	m.mu.Lock()
	hc.clipReq = id
	select { // drop the answer of an earlier request that nobody took
	case <-hc.clip:
	default:
	}
	m.mu.Unlock()
	ask["req"] = id

	if hc.send(ask) != nil {
		return ans, "helper_lost"
	}
	t := time.NewTimer(m.t.Clip)
	defer t.Stop()
	select {
	case ans = <-hc.clip:
		return ans, ""
	case <-t.C:
		return ans, "timeout"
	case <-hc.lost:
		return ans, "helper_lost"
	case <-s.ctx.Done():
		return ans, "session_ended"
	}
}

// onClipAnswer offers the answer to the request it belongs to. One with another id, or none, is late: it is dropped.
func (m *Manager) onClipAnswer(hc *helperConn, req string, a clipAnswer) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if req != "" && req == hc.clipReq {
		offer(hc.clip, a)
	}
}

// clipRefusal is the error for the relay of a word the helper answered.
func clipRefusal(word string) string {
	switch word {
	case link.PasteClipboardBusy, link.PasteClipboardFailed:
		return word
	case link.ClipNotDone:
		return "failed: the PC's program did not carry out the request; nothing was done"
	}
	return "failed: " + cleanText(word, 200)
}

// ---- screenshot: helper CHUNKs carrying a PNG, forwarded to the relay ----

type shot struct {
	got   int64
	h     hash.Hash
	head  []byte // first bytes, for the PNG IHDR
	once  sync.Once
	done  chan error
	limit int64
	// collect keeps the PNG in buf instead of forwarding the CHUNKs to the relay (a stall picture the daemon holds
	// until the relay asks for it with job_shot).
	collect bool
	buf     []byte
}

func (sh *shot) finish(err error) { sh.once.Do(func() { sh.done <- err; close(sh.done) }) }

var pngSig = []byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n'}

// pngSize reads width and height from the IHDR chunk.
func pngSize(head []byte) (int, int, bool) {
	if len(head) < 24 || !bytes.Equal(head[:8], pngSig) || string(head[12:16]) != "IHDR" {
		return 0, 0, false
	}
	return int(binary.BigEndian.Uint32(head[16:20])), int(binary.BigEndian.Uint32(head[20:24])), true
}

func (m *Manager) screenshot(req request) {
	s, hc, code := m.gate(req.SessionID)
	if code != "" {
		m.replyErr(req.ID, code)
		return
	}
	tid, err := uuid.Parse(req.TransferID)
	if err != nil {
		m.replyErr(req.ID, "bad_request: bad transfer_id")
		return
	}
	mon := 0
	if req.Monitor != nil {
		mon = *req.Monitor
	}
	key := [16]byte(tid)
	sh := &shot{h: sha256.New(), done: make(chan error, 1), limit: maxShotBytes}
	m.mu.Lock()
	if s.shots == nil {
		m.mu.Unlock()
		m.replyErr(req.ID, "session_ended")
		return
	}
	s.shots[key] = sh
	m.mu.Unlock()
	defer func() {
		m.mu.Lock()
		if s.shots != nil {
			delete(s.shots, key)
		}
		m.mu.Unlock()
	}()
	m.noteAction(s, req.AIAction)
	if err := hc.send(map[string]any{"t": "screenshot", "monitor": mon, "transfer_id": tid.String()}); err != nil {
		m.replyErr(req.ID, "helper_lost")
		return
	}
	t := time.NewTimer(m.t.Screenshot)
	defer t.Stop()
	select {
	case err := <-sh.done:
		if err != nil {
			m.replyErr(req.ID, "screenshot_failed: "+err.Error())
			return
		}
	case <-t.C:
		m.replyErr(req.ID, "timeout: no screenshot from the PC")
		return
	case <-hc.lost:
		m.replyErr(req.ID, "helper_lost")
		return
	}
	w, h, _ := pngSize(sh.head)
	m.reply(req.ID, map[string]any{"w": w, "h": h, "size": sh.got, "sha256": hex.EncodeToString(sh.h.Sum(nil))})
}

// onShotChunk forwards a helper CHUNK of a pending screenshot to the relay
// byte for byte; a CHUNK that matches no pending request is dropped.
func (m *Manager) onShotChunk(s *sess, hc *helperConn, frame []byte) {
	ch, err := link.DecodeChunk(frame)
	if err != nil {
		return
	}
	m.mu.Lock()
	var sh *shot
	if s.hc == hc && s.servingLocked() && s.shots != nil {
		sh = s.shots[ch.TransferID]
	}
	m.mu.Unlock()
	if sh == nil {
		return
	}
	if int64(ch.Offset) != sh.got || sh.got+int64(len(ch.Data)) > sh.limit {
		sh.finish(errors.New("bad chunk"))
		return
	}
	if len(sh.head) < 24 {
		need := 24 - len(sh.head)
		if need > len(ch.Data) {
			need = len(ch.Data)
		}
		sh.head = append(sh.head, ch.Data[:need]...)
	}
	sh.h.Write(ch.Data)
	sh.got += int64(len(ch.Data))
	if sh.collect {
		sh.buf = append(sh.buf, ch.Data...)
	} else if err := m.up.SendBinary(frame); err != nil {
		sh.finish(err)
		return
	}
	if ch.Last() {
		sh.finish(nil)
	}
}
