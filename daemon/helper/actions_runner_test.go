// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"reflect"
	"sync"
	"testing"
)

// rowsBackend is the stub backend with the optional action rows; calls records what the runner asked, in order.
type rowsBackend struct {
	Backend
	mu    sync.Mutex
	calls []string
	shown []IndicatorActionsMsg
}

var _ ActionShower = (*rowsBackend)(nil)

func (b *rowsBackend) note(s string) {
	b.mu.Lock()
	b.calls = append(b.calls, s)
	b.mu.Unlock()
}

func (b *rowsBackend) ShowIndicator(ops []IndicatorOperator) error {
	b.note("show")
	return b.Backend.ShowIndicator(ops)
}

func (b *rowsBackend) ReserveActions(on bool) {
	if on {
		b.note("reserve on")
	} else {
		b.note("reserve off")
	}
}

func (b *rowsBackend) ShowActions(msg IndicatorActionsMsg) {
	b.note("actions")
	b.mu.Lock()
	b.shown = append(b.shown, msg)
	b.mu.Unlock()
}

func (b *rowsBackend) take() []string {
	b.mu.Lock()
	defer b.mu.Unlock()
	out := b.calls
	b.calls = nil
	return out
}

func showMsg(aiActions bool) map[string]any {
	m := map[string]any{"t": "indicator_show", "operator": "Boris", "kind": "ai"}
	if aiActions {
		m["ai_actions"] = true
	}
	return m
}

var someActions = map[string]any{"t": "indicator_actions", "past": []any{map[string]any{"code": "click", "at": 1767000000, "count": 2}}}

func TestRunnerReservesBeforeTheShowAndPassesActions(t *testing.T) {
	b := &rowsBackend{Backend: newBackend()}
	r, peer, ctx, cancels := newTestRunner(t, b)
	frames := readFrames(peer, 3)
	expect := func(want ...string) {
		t.Helper()
		if got := b.take(); !reflect.DeepEqual(got, want) && (len(got) != 0 || len(want) != 0) {
			t.Fatalf("backend calls %q, want %q", got, want)
		}
	}

	r.dispatch(ctx, mustJSON(t, someActions)) // no indicator yet
	expect()
	r.dispatch(ctx, mustJSON(t, showMsg(true)))
	expect("reserve on", "show")
	r.dispatch(ctx, mustJSON(t, someActions))
	expect("actions")
	if got := b.shown[0]; len(got.Past) != 1 || got.Running != nil {
		t.Fatalf("shown %+v", got)
	}
	r.dispatch(ctx, mustJSON(t, showMsg(false))) // the last AI left
	expect("reserve off", "show")
	r.dispatch(ctx, mustJSON(t, someActions))
	expect()
	r.dispatch(ctx, mustJSON(t, showMsg(true)))
	r.dispatch(ctx, mustJSON(t, IndicatorHideMsg{T: "indicator_hide"}))
	b.take()
	r.dispatch(ctx, mustJSON(t, someActions))
	expect()

	// the only answers are the three indicator_state of the three shows
	for i := 0; i < 3; i++ {
		if st := nextFrame(t, frames); st["t"] != "indicator_state" || st["shown"] != true {
			t.Fatalf("frame %d: %v", i, st)
		}
	}
	if cancels.Load() != 0 {
		t.Fatal("the run was ended")
	}
}

func TestRunnerActionsAreNotAnsweredAndNeverEndTheRun(t *testing.T) {
	for name, b := range map[string]Backend{"with rows": &rowsBackend{Backend: newBackend()}, "without": newBackend()} {
		t.Run(name, func(t *testing.T) {
			r, peer, ctx, cancels := newTestRunner(t, b)
			frames := readFrames(peer, 2)
			r.dispatch(ctx, mustJSON(t, showMsg(true)))
			if st := nextFrame(t, frames); st["t"] != "indicator_state" || st["shown"] != true {
				t.Fatalf("state %v", st)
			}
			r.dispatch(ctx, mustJSON(t, someActions))
			r.dispatch(ctx, []byte(`{"t":"indicator_actions","past":"not a list","running":7}`))
			_ = r.conn.c.Close() // dispatch has returned: whatever it wrote has been read
			if extra := <-frames; extra != nil {
				t.Fatalf("a frame after indicator_actions: %v", extra)
			}
			if cancels.Load() != 0 {
				t.Fatal("the run was ended")
			}
		})
	}
}

// The quick window's backend has no rows, whatever a message says.
func TestTheQuickSurfaceHasNoActionRows(t *testing.T) {
	if _, ok := any(&surfaceBackend{}).(ActionShower); ok {
		t.Fatal("surfaceBackend shows actions")
	}
}
