// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"encoding/json"
	"regexp"
	"slices"
	"strings"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/core/showntext"
)

// What the AI agent is doing, for the indicator on the PC (feature "ai_actions", PROTOCOL.md "AI actions"). A request
// of an AI operator may carry `ai_action`; the session keeps a short log of them, and its actionPump sends the helper
// the whole state (indicator_actions) after each change. All of it is optional: a field that is not understood is
// dropped, nothing here refuses, delays or answers a request, and nothing is sent under a lock.

const (
	// codeRunCommand is the only action that has a duration (a running row) and a note.
	codeRunCommand = "run_command"
	// maxPastActions is how many finished actions are kept; with a command running one fewer is shown.
	maxPastActions = 3
	maxActionCount = 999
)

var actionCodeRe = regexp.MustCompile(`^[a-z][a-z_]{0,31}$`)

// aiAction is the `ai_action` field of a request. File and Note are the relay's text: they are cleaned again here.
type aiAction struct {
	Code string `json:"code"`
	By   string `json:"by"` // participant_id of the acting AI place; the PC takes the name from its own list
	File string `json:"file"`
	Note string `json:"note"`
}

// parseAction reads the field; false when it is absent or malformed (the request is served all the same).
func parseAction(raw json.RawMessage) (aiAction, bool) {
	var a aiAction
	if len(raw) == 0 || json.Unmarshal(raw, &a) != nil || !actionCodeRe.MatchString(a.Code) {
		return aiAction{}, false
	}
	return a, true
}

type actionEntry struct {
	id                                       int
	code, by, name, file, shell, runAs, note string
	at                                       time.Time
	count                                    int
	running                                  bool
}

// actionLog is one session's log. mu is a leaf lock: it is taken alone or under Manager.mu, never the other way
// round. kick (capacity 1) tells the pump that the state may have changed; kicks merge while it is busy.
type actionLog struct {
	mu   sync.Mutex
	seq  int
	list []actionEntry // oldest first, in the order the actions started
	sid  string        // the last non-empty SID of the session's target
	kick chan struct{}
}

func (l *actionLog) changed() { offer(l.kick, struct{}{}) }

func (l *actionLog) add(e actionEntry) int {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.seq++
	e.id, e.count = l.seq, 1
	l.list = append(l.list, e)
	l.compactLocked()
	l.changed()
	return e.id
}

// finish turns the running command id into a past one; a second call, or one for a cleared entry, does nothing.
func (l *actionLog) finish(id int) {
	l.mu.Lock()
	defer l.mu.Unlock()
	for i := range l.list {
		if e := &l.list[i]; e.id == id && e.running {
			e.running, e.note = false, "" // a note is shown only while its command runs
			l.compactLocked()
			l.changed()
			return
		}
	}
}

// compactLocked merges equal neighbours among the finished actions (counts added, the latest time) and keeps the
// newest maxPastActions of them. Running commands stay where they are.
func (l *actionLog) compactLocked() {
	out := make([]actionEntry, 0, len(l.list))
	last, past := -1, 0 // the newest finished entry in out, and how many there are
	for _, e := range l.list {
		if !e.running {
			if last >= 0 && sameAction(out[last], e) {
				p := out[last]
				e.count += p.count
				if p.at.After(e.at) {
					e.at = p.at
				}
				out = slices.Delete(out, last, last+1)
				past--
			}
			last = len(out)
			past++
		}
		out = append(out, e)
	}
	for i := 0; past > maxPastActions; {
		if out[i].running {
			i++
			continue
		}
		out = slices.Delete(out, i, i+1)
		past--
	}
	l.list = out
}

func sameAction(a, b actionEntry) bool {
	return a.code == b.code && a.by == b.by && a.file == b.file && a.shell == b.shell && a.runAs == b.runAs
}

// clear empties the log (the last AI operator left).
func (l *actionLog) clear() {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.list = nil
	l.changed()
}

// target notes whose session this is now. Another user than the last one gets an empty log: one user's file names
// must not reach the next one, also over the way user A -> logon screen ("") -> user B.
func (l *actionLog) target(sid string) {
	if sid == "" {
		return
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.sid != "" && !strings.EqualFold(l.sid, sid) {
		l.list = nil
		l.changed()
	}
	l.sid = sid
}

// hasAILocked reports whether an AI operator is connected. Caller holds Manager.mu.
func (s *sess) hasAILocked() bool {
	return slices.ContainsFunc(s.operators, func(o opRec) bool { return o.kind == "ai" })
}

// addAction logs e for the AI operator `by`; 0 when nothing is shown (no agreed feature, or `by` is not a connected
// AI operator). It adds under m.mu, so it cannot slip in behind the clear of the last AI operator's leave.
func (m *Manager) addAction(s *sess, by string, e actionEntry) int {
	pid := cleanText(by, 64)
	m.mu.Lock()
	defer m.mu.Unlock()
	if !m.aiActions || pid == "" {
		return 0
	}
	for _, o := range s.operators {
		if o.pid == pid && o.kind == "ai" {
			e.by, e.name, e.at = o.pid, o.name, m.now()
			return s.actions.add(e)
		}
	}
	return 0
}

// noteAction logs the action of an accepted request that is done at once. A run_command is beginCommand's.
func (m *Manager) noteAction(s *sess, raw json.RawMessage) {
	a, ok := parseAction(raw)
	if !ok || a.Code == codeRunCommand {
		return
	}
	e := actionEntry{code: a.Code}
	if a.Code == "send_file" || a.Code == "get_file" {
		e.file = showntext.FileName(a.File, showntext.MaxFile)
	}
	m.addAction(s, a.By, e)
}

// beginCommand logs a run_command as running; done (idempotent, never nil) ends its row. shell and runAs are those
// of the request that is executed, so the line cannot disagree with what runs. Any other code is noteAction's.
func (m *Manager) beginCommand(s *sess, raw json.RawMessage, shell, runAs string) (done func()) {
	a, ok := parseAction(raw)
	if !ok || a.Code != codeRunCommand {
		return func() {}
	}
	note, why := showntext.Note(a.Note) // the relay checked it; the PC applies the same rules itself
	if why != "" {
		note = ""
	}
	id := m.addAction(s, a.By, actionEntry{code: a.Code, shell: shell, runAs: runAs, note: note, running: true})
	if id == 0 {
		return func() {}
	}
	return func() { s.actions.finish(id) }
}

// actionsMsg is S->H indicator_actions: the whole state, never a difference. Names are only there when needed.
type actionsMsg struct {
	T       string          `json:"t"`
	Running *runningActions `json:"running,omitempty"` // absent: no command runs
	Past    []pastAction    `json:"past"`              // newest first
}

type runningActions struct {
	Count   int      `json:"count"`
	Who     []string `json:"who,omitempty"`
	Shell   string   `json:"shell,omitempty"`  // only with Count 1
	RunAs   string   `json:"run_as,omitempty"` // only with Count 1
	Note    string   `json:"note,omitempty"`   // of the newest running command
	NoteWho string   `json:"note_who,omitempty"`
}

type pastAction struct {
	Code  string `json:"code"`
	At    int64  `json:"at"`
	Count int    `json:"count"`
	Who   string `json:"who,omitempty"`
	File  string `json:"file,omitempty"`
	Shell string `json:"shell,omitempty"`
	RunAs string `json:"run_as,omitempty"`
}

// actionsSnapshot is the message for s's live helper; false while there is nobody to send it to: no confirmed
// indicator, or no AI operator (the window then has no rows).
func (m *Manager) actionsSnapshot(s *sess) (*helperConn, actionsMsg, bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if s.state != stActive || !s.indicatorOK || s.hc == nil || !s.hasAILocked() {
		return nil, actionsMsg{}, false
	}
	s.actions.mu.Lock()
	defer s.actions.mu.Unlock()

	// Names are needed with several operators, and for a line of somebody who is not the only one connected.
	other := func(e actionEntry) bool { return len(s.operators) > 1 || e.by != s.operators[0].pid }
	var running, past []actionEntry // newest first
	for i := len(s.actions.list) - 1; i >= 0; i-- {
		if e := s.actions.list[i]; e.running {
			running = append(running, e)
		} else {
			past = append(past, e)
		}
	}
	msg := actionsMsg{T: "indicator_actions", Past: []pastAction{}}
	keep := maxPastActions
	if len(running) > 0 {
		keep--
		newest := running[0]
		r := &runningActions{Count: min(len(running), maxActionCount), Note: newest.note}
		if len(running) == 1 {
			r.Shell, r.RunAs = newest.shell, newest.runAs
		}
		if slices.ContainsFunc(running, other) {
			for i := len(running) - 1; i >= 0; i-- { // in start order, each name once
				if !slices.Contains(r.Who, running[i].name) {
					r.Who = append(r.Who, running[i].name)
				}
			}
			if r.Note != "" {
				r.NoteWho = newest.name
			}
		}
		msg.Running = r
	}
	for _, e := range past[:min(len(past), keep)] {
		p := pastAction{Code: e.code, At: e.at.Unix(), Count: min(e.count, maxActionCount), File: e.file,
			Shell: e.shell, RunAs: e.runAs}
		if other(e) {
			p.Who = e.name
		}
		msg.Past = append(msg.Past, p)
	}
	return s.hc, msg, true
}

// actionPump sends the state after each change, one goroutine per session: a stuck pipe holds only this goroutine,
// and what changes meanwhile is in the next message. It never takes s.indMu: the message is the whole state, the pipe
// keeps the order, the helper drops it while it has no rows, and every operator change is followed by a kick.
func (m *Manager) actionPump(s *sess) {
	for {
		select {
		case <-s.ctx.Done():
			return
		case <-s.actions.kick:
		}
		if hc, msg, ok := m.actionsSnapshot(s); ok {
			_ = hc.send(msg) // a lost helper is handled where its pipe is read
		}
	}
}
