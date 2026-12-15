// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"reflect"
	"sync"
	"testing"
	"time"
)

// listBackend records what the indicator was asked to name.
type listBackend struct {
	Backend
	mu    sync.Mutex
	shows [][]IndicatorOperator
}

func (l *listBackend) ShowIndicator(ops []IndicatorOperator) error {
	l.mu.Lock()
	l.shows = append(l.shows, append([]IndicatorOperator(nil), ops...))
	l.mu.Unlock()
	return l.Backend.ShowIndicator(ops)
}

func (l *listBackend) last() []IndicatorOperator {
	l.mu.Lock()
	defer l.mu.Unlock()
	if len(l.shows) == 0 {
		return nil
	}
	return l.shows[len(l.shows)-1]
}

func (l *listBackend) count() int {
	l.mu.Lock()
	defer l.mu.Unlock()
	return len(l.shows)
}

// Each indicator_show names the operators it lists; a repeated show re-labels the same window and is confirmed again.
func TestRunnerRelabelsTheIndicatorForEveryShow(t *testing.T) {
	lb := &listBackend{Backend: newBackend()}
	r, peer, ctx, cancels := newTestRunner(t, lb)
	frames := readFrames(peer, 3)

	one := []IndicatorOperator{{Name: "Анна", Kind: "manual"}}
	three := []IndicatorOperator{{Name: "Анна", Kind: "manual"}, {Name: "Борис", Kind: "ai"}, {Name: "Вера", Kind: "manual"}}
	r.dispatch(ctx, mustJSON(t, IndicatorShowMsg{T: "indicator_show", Operator: "Анна", Kind: "manual", Operators: one}))
	r.dispatch(ctx, mustJSON(t, IndicatorShowMsg{T: "indicator_show", Operator: "Анна", Kind: "manual", Operators: three}))
	r.dispatch(ctx, mustJSON(t, IndicatorShowMsg{T: "indicator_show", Operator: "Борис", Kind: "ai", Operators: three[1:]}))

	for i := 0; i < 3; i++ {
		if st := nextFrame(t, frames); st["t"] != "indicator_state" || st["shown"] != true {
			t.Fatalf("show %d: %v", i, st)
		}
	}
	if lb.count() != 3 {
		t.Fatalf("backend shows = %d", lb.count())
	}
	if got := lb.shows[1]; !reflect.DeepEqual(got, three) {
		t.Fatalf("second show named %v", got)
	}
	if got := lb.last(); !reflect.DeepEqual(got, three[1:]) {
		t.Fatalf("after a leave the indicator names %v", got)
	}
	if cancels.Load() != 0 {
		t.Fatal("a relabel must not end the run")
	}
}

// A service that predates several operators sends only operator/kind: the indicator still names that one.
func TestRunnerIndicatorFromAnOldServiceNamesTheSingleOperator(t *testing.T) {
	lb := &listBackend{Backend: newBackend()}
	r, peer, ctx, _ := newTestRunner(t, lb)
	frames := readFrames(peer, 1)
	r.dispatch(ctx, mustJSON(t, map[string]any{"t": "indicator_show", "operator": "Анна", "kind": "ai"}))
	if st := nextFrame(t, frames); st["shown"] != true {
		t.Fatalf("state = %v", st)
	}
	if got := lb.last(); !reflect.DeepEqual(got, []IndicatorOperator{{Name: "Анна", Kind: "ai"}}) {
		t.Fatalf("indicator named %v", got)
	}
}

// A join prompt reaches the dialog with join/connected intact, and its answer is relayed like the first prompt's.
type joinBackend struct {
	Backend
	got chan ConsentRequestMsg
}

func (j *joinBackend) ShowConsentDialog(req ConsentRequestMsg, c *ConsentCountdown) {
	j.got <- req
	c.Deny()
}

func TestRunnerPassesTheJoinPromptToTheDialog(t *testing.T) {
	jb := &joinBackend{Backend: newBackend(), got: make(chan ConsentRequestMsg, 1)}
	r, peer, ctx, _ := newTestRunner(t, jb)
	frames := readFrames(peer, 1)
	r.dispatch(ctx, mustJSON(t, map[string]any{"t": "consent_request", "operator": "Борис", "mode": "ask", "kind": "manual",
		"purpose": "помочь", "timeout_s": 5, "join": true, "connected": []string{"Анна", "Вера"}}))
	select {
	case req := <-jb.got:
		if !req.Join || !reflect.DeepEqual(req.Connected, []string{"Анна", "Вера"}) || req.Operator != "Борис" {
			t.Fatalf("dialog got %+v", req)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("dialog not shown")
	}
	if res := nextFrame(t, frames); res["t"] != "consent_result" || res["result"] != "denied" {
		t.Fatalf("answer = %v", res)
	}
}
