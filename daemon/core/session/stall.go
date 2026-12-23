// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"hash"
	"strconv"
	"strings"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ops"
	"github.com/abt-nz/it-support/daemon/core/winprobe"
	"github.com/google/uuid"
)

// Stall detection of background jobs (feature "job_stall", PROTOCOL.md §A "Background jobs"). The detector itself is
// ops.Detector; this file wires it to a job, to the two window probes and to the protocol:
//
//   - the user's session (run_as=user, quick mode): the helper, which runs in the console session, answers probe_windows
//     and takes the pictures (probe_shot);
//   - session 0 (run_as=system): the service itself walks the desktops of its own window station and tries to draw each
//     window with PrintWindow (Windows may paint nothing there: the report then has shot_error and no picture).
//
// A stall is reported with a job_event "stalled"; the relay then fetches the report (job_report) and each picture
// (job_shot). The report and its pictures stay in the job until the next stall replaces them or the job is released.

// StallHooks is the stall detector's environment. The platform default (Windows only) is used when none is set; tests
// inject fakes and short thresholds.
type StallHooks struct {
	Config ops.StallConfig
	// Sampler gives a job's accounting; nil = the job itself.
	Sampler func(j *ops.Job) ops.Sampler
	// Probe and Shots build the window probe and the picture source for a job. runAs is the job's run_as; self is true on
	// a quick-support PC (no service, no session 0).
	Probe func(runAs string, self bool) ops.WindowProbe
	Shots func(runAs string, self bool) ops.ShotTaker
	// Procs lists the job's processes for the report; nil = ops.ProcessTree.
	Procs func(pids []int) []ops.ProcInfo
}

// SetStall sets the stall detector's environment (nil switches stall detection off). Call it before the first job starts.
func (m *Manager) SetStall(h *StallHooks) {
	m.mu.Lock()
	m.stall = h
	m.mu.Unlock()
}

// PlatformStallHooks is the default environment: the real probes on Windows, nil elsewhere (no stall detection).
func (m *Manager) platformStallHooks() *StallHooks {
	if !winprobe.Supported {
		return nil
	}
	return &StallHooks{Config: ops.DefaultStallConfig()}
}

func (m *Manager) stallHooks() *StallHooks {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.stall
}

// startStallWatch starts the detector loop of a job that has just been started. The loop ends with the job or the session.
func (m *Manager) startStallWatch(s *sess, id string, rec *jobRec, er ops.ExecRequest) {
	h := m.stallHooks()
	if h == nil {
		return
	}
	var sampler ops.Sampler = rec.job
	if h.Sampler != nil {
		sampler = h.Sampler(rec.job)
	}
	var probe ops.WindowProbe = platformProbe{m: m, s: s, runAs: er.RunAs, self: er.Self}
	if h.Probe != nil {
		probe = h.Probe(er.RunAs, er.Self)
	}
	var shots ops.ShotTaker = platformProbe{m: m, s: s, runAs: er.RunAs, self: er.Self}
	if h.Shots != nil {
		shots = h.Shots(er.RunAs, er.Self)
	}
	procs := h.Procs
	if procs == nil {
		procs = ops.ProcessTree
	}
	rec.det = ops.NewDetector(h.Config, sampler, probe, shots, procs, m.now)
	rec.stallDone = make(chan struct{})
	ctx, cancel := context.WithCancel(s.ctx)
	go func() {
		select {
		case <-rec.job.Done():
		case <-ctx.Done():
		}
		cancel()
	}()
	go func() {
		defer close(rec.stallDone)
		defer cancel()
		rec.det.Run(ctx, func(ev ops.StallEvent) { m.onStall(s, id, rec, ev) })
	}()
}

// onStall stores a stall and tells the relay.
func (m *Manager) onStall(s *sess, id string, rec *jobRec, ev ops.StallEvent) {
	if s.ctx.Err() != nil {
		return
	}
	out := map[string]any{"t": "job_event", "session_id": s.id, "job_id": id, "seq": rec.evSeq.Add(1), "stall_seq": ev.Seq,
		"at": m.now().Unix()}
	switch ev.Kind {
	case ops.StallStalled:
		rec.stallMu.Lock()
		rec.report, rec.shots = ev.Report, ev.Shots
		rec.stallMu.Unlock()
		out["event"] = "stalled"
		out["windows"] = len(ev.Report.Windows)
		out["idle_s"] = ev.Report.IdleS
		m.logf("session %s: job %s stalled (seq %d, %d windows)", s.id, id, ev.Seq, len(ev.Report.Windows))
	case ops.StallResumed:
		out["event"] = "resumed"
		m.logf("session %s: job %s resumed (stall %d)", s.id, id, ev.Seq)
	default:
		return
	}
	if err := m.up.Send(out); err != nil {
		m.logf("session %s: job_event %s: %v", s.id, id, err)
	}
}

// jobReport answers job_report: the latest stall report. A seq that is not the latest one is stale.
func (m *Manager) jobReport(req request) {
	_, rec, ok := m.jobFor(req, true)
	if !ok {
		return
	}
	rec.stallMu.Lock()
	rep := rec.report
	rec.stallMu.Unlock()
	if rep == nil || rep.StallSeq != req.StallSeq {
		m.replyErr(req.ID, "not_found: no such stall report (it was replaced or there was none)")
		return
	}
	m.reply(req.ID, map[string]any{"report": rep})
}

// jobShot answers job_shot: res with the picture's size and hash, then the PNG as CHUNKs of transfer_id.
func (m *Manager) jobShot(req request) {
	s, rec, ok := m.jobFor(req, true)
	if !ok {
		return
	}
	if _, err := uuid.Parse(req.TransferID); err != nil {
		m.replyErr(req.ID, "bad_request: bad transfer_id")
		return
	}
	rec.stallMu.Lock()
	rep, shots := rec.report, rec.shots
	rec.stallMu.Unlock()
	if rep == nil || rep.StallSeq != req.StallSeq || req.Index < 0 || req.Index >= len(shots) {
		m.replyErr(req.ID, "not_found: no such stall picture (it was replaced or there was none)")
		return
	}
	sh := shots[req.Index]
	m.reply(req.ID, map[string]any{"w": sh.W, "h": sh.H, "size": len(sh.PNG), "sha256": sh.SHA256})
	if err := ops.StreamBytes(s.ctx, sh.PNG, req.TransferID, m.up.SendBinary); err != nil {
		m.logf("session %s: job_shot stream: %v", s.id, err)
	}
}

// ---- the platform probe: helper (user session) + service (session 0) ----

type probeAnswer struct {
	windows  []winprobe.Window
	desktops []winprobe.Desktop
	monitors []int
	err      string
}

// onProbeResult hands a helper's probe_windows_result to the waiting request.
func (m *Manager) onProbeResult(hc *helperConn, raw []byte) {
	var r struct {
		Req      string             `json:"req"`
		Windows  []winprobe.Window  `json:"windows"`
		Desktops []winprobe.Desktop `json:"desktops"`
		Monitors []int              `json:"monitors"`
		Error    string             `json:"error"`
	}
	if json.Unmarshal(raw, &r) != nil || r.Req == "" {
		return
	}
	hc.probeMu.Lock()
	ch := hc.probes[r.Req]
	hc.probeMu.Unlock()
	if ch == nil {
		return // late or unknown
	}
	select {
	case ch <- probeAnswer{windows: r.Windows, desktops: r.Desktops, monitors: r.Monitors, err: r.Error}:
	default:
	}
}

type platformProbe struct {
	m     *Manager
	s     *sess
	runAs string
	self  bool
}

var errNoHelper = errors.New("the helper is not up (indicator not confirmed)")

// helperProbe asks the helper of the session for the windows of pids in the user's session.
func (m *Manager) helperProbe(ctx context.Context, s *sess, pids []int) (probeAnswer, error) {
	_, hc, code := m.gate(s.id)
	if code != "" {
		return probeAnswer{}, errNoHelper
	}
	req := uuid.NewString()
	ch := make(chan probeAnswer, 1)
	hc.probeMu.Lock()
	if hc.probes == nil {
		hc.probes = map[string]chan probeAnswer{}
	}
	hc.probes[req] = ch
	hc.probeMu.Unlock()
	defer func() {
		hc.probeMu.Lock()
		delete(hc.probes, req)
		hc.probeMu.Unlock()
	}()
	if err := hc.send(map[string]any{"t": "probe_windows", "req": req, "pids": pids}); err != nil {
		return probeAnswer{}, errors.New("helper_lost")
	}
	select {
	case a := <-ch:
		if a.err != "" {
			return a, errors.New(a.err)
		}
		return a, nil
	case <-ctx.Done():
		return probeAnswer{}, errors.New("the helper did not answer in time")
	case <-hc.lost:
		return probeAnswer{}, errors.New("helper_lost")
	}
}

// Probe implements ops.WindowProbe.
func (p platformProbe) Probe(ctx context.Context, pids []int) (ops.ProbeResult, error) {
	var res ops.ProbeResult
	var errs []string
	looked := 0
	if a, err := p.m.helperProbe(ctx, p.s, pids); err != nil {
		errs = append(errs, "user session: "+err.Error())
	} else {
		looked++
		res.Windows = append(res.Windows, winprobe.Sanitize(a.windows)...)
		res.Desktops = append(res.Desktops, a.desktops...)
		res.Monitors = a.monitors
	}
	if !p.self && p.runAs != "user" { // a run_as=user job lives in the user's window station, which the service cannot see
		if lr, err := winprobe.Probe(ctx, pids); err != nil {
			errs = append(errs, "session 0: "+err.Error())
		} else {
			looked++
			res.LocalWindows = winprobe.Visible(lr.Windows)
			res.Windows = append(res.Windows, lr.Windows...)
			res.Desktops = append(res.Desktops, lr.Desktops...)
		}
	}
	for _, d := range res.Desktops {
		if d.Error != "" {
			errs = append(errs, d.Station+`\`+d.Desktop+": "+d.Error)
		}
	}
	res.Errors = errs
	if looked == 0 {
		return res, errors.New(strings.Join(errs, "; "))
	}
	return res, nil
}

// Shots implements ops.ShotTaker: monitors of the user's session through the helper, session 0 windows through
// PrintWindow in the service.
func (p platformProbe) Shots(ctx context.Context, pr ops.ProbeResult, pids []int) ([]ops.StallShot, error) {
	var out []ops.StallShot
	var errs []string
	for _, mon := range pr.Monitors {
		if len(out) >= ops.MaxStallShots || ctx.Err() != nil {
			break
		}
		png, w, h, err := p.m.helperShot(ctx, p.s, mon)
		if err != nil {
			errs = append(errs, "monitor "+itoa(mon)+": "+err.Error())
			continue
		}
		sh, err := ops.ShotFromPNG("WinSta0", "Default", w, h, png)
		if err != nil {
			errs = append(errs, err.Error())
			continue
		}
		out = append(out, sh)
	}
	if pr.LocalWindows > 0 && len(out) < ops.MaxStallShots && ctx.Err() == nil {
		imgs, err := winprobe.Capture(ctx, pids)
		if err != nil {
			errs = append(errs, "session 0: "+err.Error())
		}
		for _, im := range imgs {
			if len(out) >= ops.MaxStallShots {
				break
			}
			sh, err := ops.ShotFromImage(im.Station, im.Desktop, im.Img)
			if err != nil {
				errs = append(errs, err.Error())
				continue
			}
			out = append(out, sh)
		}
	}
	if len(out) == 0 {
		if len(errs) == 0 {
			errs = append(errs, "no window to draw")
		}
		return nil, errors.New(strings.Join(errs, "; "))
	}
	return out, nil
}

// helperShot asks the helper for a PNG of one monitor (probe_shot) and keeps it in memory.
func (m *Manager) helperShot(ctx context.Context, s *sess, monitor int) ([]byte, int, int, error) {
	_, hc, code := m.gate(s.id)
	if code != "" {
		return nil, 0, 0, errNoHelper
	}
	tid := uuid.New()
	key := [16]byte(tid)
	sh := &shot{h: newHash(), done: make(chan error, 1), limit: ops.MaxStallShotBytes, collect: true}
	m.mu.Lock()
	if s.shots == nil {
		m.mu.Unlock()
		return nil, 0, 0, errors.New("session_ended")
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
	if err := hc.send(map[string]any{"t": "probe_shot", "req": uuid.NewString(), "monitor": monitor, "transfer_id": tid.String()}); err != nil {
		return nil, 0, 0, errors.New("helper_lost")
	}
	t := time.NewTimer(m.t.Screenshot)
	defer t.Stop()
	select {
	case err := <-sh.done:
		if err != nil {
			return nil, 0, 0, err
		}
	case <-ctx.Done():
		return nil, 0, 0, errors.New("the helper did not answer in time")
	case <-t.C:
		return nil, 0, 0, errors.New("no picture from the helper")
	case <-hc.lost:
		return nil, 0, 0, errors.New("helper_lost")
	}
	w, h, _ := pngSize(sh.head)
	return sh.buf, w, h, nil
}

func itoa(n int) string { return strconv.Itoa(n) }

func newHash() hash.Hash { return sha256.New() }
