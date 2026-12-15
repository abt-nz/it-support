// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// fakeFollower scripts the input desktop; it records which goroutine-bound "thread" each attach happened on by
// counting concurrent entries (a serialised worker never overlaps).
type fakeFollower struct {
	mu      sync.Mutex
	kinds   []string // scripted result of successive attaches; the last one repeats
	err     error
	attachs int
	events  []string
}

func (f *fakeFollower) AttachInputDesktop() (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.attachs++
	f.events = append(f.events, "attach")
	if f.err != nil {
		return "", f.err
	}
	k := f.kinds[0]
	if len(f.kinds) > 1 {
		f.kinds = f.kinds[1:]
	}
	return k, nil
}

func (f *fakeFollower) note(s string) {
	f.mu.Lock()
	f.events = append(f.events, s)
	f.mu.Unlock()
}

func TestDesktopKind(t *testing.T) {
	for name, want := range map[string]string{
		"Default": "default", "default": "default", "": "default", "WinLogon": "winlogon",
		"Winlogon": "winlogon", "Disconnect": "winlogon", "Screen-saver": "default",
	} {
		if got := desktopKind(name); got != want {
			t.Errorf("desktopKind(%q) = %q, want %q", name, got, want)
		}
	}
}

// Every job is preceded by an attach and no two jobs overlap; Post jobs keep their order.
func TestDeskWorkerSerialisesAndAttachesBeforeEachJob(t *testing.T) {
	f := &fakeFollower{kinds: []string{"default"}}
	w := newDeskWorker(f, "default", func(string) {}, 0)
	defer w.Stop()

	var inJob, overlaps atomic.Int32
	var order []int
	var mu sync.Mutex
	job := func(i int) func() {
		return func() {
			if inJob.Add(1) != 1 {
				overlaps.Add(1)
			}
			f.note("job")
			time.Sleep(time.Millisecond)
			mu.Lock()
			order = append(order, i)
			mu.Unlock()
			inJob.Add(-1)
		}
	}
	var wg sync.WaitGroup
	for g := 0; g < 8; g++ { // concurrent synchronous callers
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 20; i++ {
				w.Do(job(-1))
			}
		}()
	}
	for i := 0; i < 50; i++ {
		w.Post(job(i))
	}
	wg.Wait()
	w.Do(func() {}) // the queue is FIFO: everything posted before this has run
	if overlaps.Load() != 0 {
		t.Fatalf("%d overlapping jobs", overlaps.Load())
	}
	var posted []int
	for _, i := range order {
		if i >= 0 {
			posted = append(posted, i)
		}
	}
	for i, v := range posted {
		if v != i {
			t.Fatalf("Post order broken at %d: %v", i, posted)
		}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	for i, e := range f.events {
		if e == "job" && (i == 0 || f.events[i-1] != "attach") {
			t.Fatalf("job %d not preceded by an attach", i)
		}
	}
}

// All jobs run on ONE goroutine (the locked one): a captured-by-closure marker proves it indirectly through the
// strict serialisation above; here the desktop change is reported once per change, in order, before the job.
func TestDeskWorkerReportsDesktopChange(t *testing.T) {
	f := &fakeFollower{kinds: []string{"default", "winlogon", "winlogon", "default"}}
	var mu sync.Mutex
	var got []string
	w := newDeskWorker(f, "default", func(k string) {
		mu.Lock()
		got = append(got, k)
		mu.Unlock()
		f.note("report:" + k)
	}, 0)
	defer w.Stop()
	for i := 0; i < 5; i++ {
		w.Do(func() { f.note("job") })
	}
	mu.Lock()
	defer mu.Unlock()
	if len(got) != 2 || got[0] != "winlogon" || got[1] != "default" {
		t.Fatalf("reported %v, want [winlogon default] (no repeat, none for the hello's own kind)", got)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	// the report goes out after the attach and before the job that triggered it
	for i, e := range f.events {
		if e == "report:winlogon" && !(f.events[i-1] == "attach" && f.events[i+1] == "job") {
			t.Fatalf("report not between attach and job: %v", f.events[:i+2])
		}
	}
}

func TestDeskWorkerAttachFailureKeepsStateAndStillRuns(t *testing.T) {
	f := &fakeFollower{err: errors.New("no desktop")}
	var reports atomic.Int32
	w := newDeskWorker(f, "default", func(string) { reports.Add(1) }, 0)
	defer w.Stop()
	ran := false
	if !w.Do(func() { ran = true }) || !ran {
		t.Fatal("a failed attach must not stop the job (best effort, as before)")
	}
	if reports.Load() != 0 {
		t.Fatal("a failed attach reported a change")
	}
}

func TestDeskWorkerIdlePollReportsWithoutJobs(t *testing.T) {
	f := &fakeFollower{kinds: []string{"winlogon"}}
	got := make(chan string, 4)
	w := newDeskWorker(f, "default", func(k string) { got <- k }, 5*time.Millisecond)
	defer w.Stop()
	select {
	case k := <-got:
		if k != "winlogon" {
			t.Fatalf("kind %q", k)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("idle worker never reported the desktop change")
	}
}

func TestDeskWorkerNilFollowerJustSerialises(t *testing.T) {
	w := newDeskWorker(nil, "default", func(string) { t.Error("no follower, no report") }, time.Millisecond)
	defer w.Stop()
	n := 0
	for i := 0; i < 10; i++ {
		w.Do(func() { n++ })
	}
	if n != 10 {
		t.Fatalf("ran %d", n)
	}
}

func TestDeskWorkerStop(t *testing.T) {
	w := newDeskWorker(nil, "default", nil, 0)
	w.Stop()
	w.Stop() // idempotent
	<-w.dead
	if w.Do(func() { t.Error("ran on a stopped worker") }) || w.Post(func() { t.Error("ran") }) {
		t.Fatal("Do/Post on a stopped worker must report false")
	}
}

// A Do blocked behind a long job returns false (and never runs) when the worker stops meanwhile.
func TestDeskWorkerStopReleasesWaiters(t *testing.T) {
	w := newDeskWorker(nil, "default", nil, 0)
	release := make(chan struct{})
	started := make(chan struct{})
	go w.Do(func() { close(started); <-release })
	<-started
	res := make(chan bool, 1)
	go func() { res <- w.Do(func() { t.Error("queued job ran after stop") }) }()
	time.Sleep(20 * time.Millisecond) // let it queue
	w.Stop()
	close(release)
	select {
	case ok := <-res:
		if ok {
			t.Fatal("queued Do reported success on a stopped worker")
		}
	case <-time.After(3 * time.Second):
		t.Fatal("Do hung after Stop")
	}
}

// {k:"sas"} never reaches the backend: the service strips it and sends SendSAS itself; an old service that
// forwards it must not fail the batch around it.
func TestResolveIgnoresSas(t *testing.T) {
	evs, err := ResolveInputEvents([]Monitor{{I: 0, W: 100, H: 100, Primary: true}}, 0, []InputEvent{{K: "sas"}, {K: "text", S: "a"}, {K: "sas"}})
	if err != nil || len(evs) != 1 || evs[0].Kind != "text" {
		t.Fatalf("got %+v, %v", evs, err)
	}
}
