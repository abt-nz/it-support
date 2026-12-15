// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"errors"
	"image"
	"testing"
	"time"
)

// ---- runner integration ----

// deskBackend is the stub backend that also follows a scripted desktop and records where input / capture ran.
type deskBackend struct {
	Backend
	f      *fakeFollower
	inputs chan []ResolvedInputEvent
}

func (d *deskBackend) AttachInputDesktop() (string, error) { return d.f.AttachInputDesktop() }

func (d *deskBackend) SendInputEvents(evs []ResolvedInputEvent) error {
	d.f.note("input")
	d.inputs <- evs
	return nil
}

func (d *deskBackend) CaptureMonitor(m int) (*image.RGBA, error) {
	d.f.note("capture")
	return d.Backend.CaptureMonitor(m)
}

func TestRunnerInputGoesThroughDesktopWorkerAndReportsDesktop(t *testing.T) {
	f := &fakeFollower{kinds: []string{"winlogon"}}
	d := &deskBackend{Backend: newBackend(), f: f, inputs: make(chan []ResolvedInputEvent, 4)}
	r, peer, ctx, _ := newTestRunner(t, d)
	frames := readFrames(peer, 2)
	r.desk = newDeskWorker(d, "default", r.sendDesktop, 0)
	defer r.desk.Stop()
	r.indicatorUp.Store(true)

	r.dispatch(ctx, mustJSON(t, InputMsg{T: "input", Ev: []InputEvent{{K: "text", S: "pw"}, {K: "sas"}}}))

	select {
	case evs := <-d.inputs:
		if len(evs) != 1 || evs[0].Kind != "text" || evs[0].Text != "pw" {
			t.Fatalf("resolved %+v: text kept, sas ignored", evs)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("input never reached the backend")
	}
	m := nextFrame(t, frames)
	if m["t"] != "desktop" || m["desktop"] != "winlogon" {
		t.Fatalf("want H->S desktop winlogon, got %v", m)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	last := f.events[len(f.events)-2:]
	if last[0] != "attach" || last[1] != "input" {
		t.Fatalf("input must be preceded by an attach on the worker thread: %v", f.events)
	}
}

func TestRunnerCaptureAndClipboardRunOnWorker(t *testing.T) {
	f := &fakeFollower{kinds: []string{"default"}}
	d := &deskBackend{Backend: newBackend(), f: f, inputs: make(chan []ResolvedInputEvent, 4)}
	r, _, _, _ := newTestRunner(t, d)
	r.desk = newDeskWorker(d, "default", r.sendDesktop, 0)
	if _, err := r.capture(0); err != nil {
		t.Fatal(err)
	}
	f.mu.Lock()
	ev := append([]string(nil), f.events...)
	f.mu.Unlock()
	if len(ev) != 2 || ev[0] != "attach" || ev[1] != "capture" {
		t.Fatalf("capture not attached first: %v", ev)
	}
	r.desk.Stop()
	<-r.desk.dead
	if _, err := r.capture(0); !errors.Is(err, errDeskStopped) {
		t.Fatalf("capture on a stopped worker: %v", err)
	}
}
