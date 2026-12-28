// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"runtime"
	"strings"
	"sync"
	"time"
)

// DesktopFollower is implemented by a Backend whose capture / input / cursor / clipboard calls act on the CALLING
// OS thread's desktop (Windows). deskWorker calls AttachInputDesktop on its own locked thread before every job, so
// the helper follows the input desktop (Default, the logon / lock screen, UAC) for all of that work.
type DesktopFollower interface {
	// AttachInputDesktop switches the calling OS thread onto the current input desktop and returns its kind:
	// "default" or "winlogon" (see desktopKind). On an error the kind is "" and the thread stays where it was.
	AttachInputDesktop() (kind string, err error)
}

// desktopKind maps a desktop object name (UOI_NAME) to the helper protocol's two kinds. Winlogon is the logon /
// lock / UAC secure desktop; Disconnect is the desktop of a disconnected session: both are "winlogon" (capture
// there is expected to be degraded). Anything else, an unnamed desktop included, is "default".
func desktopKind(name string) string {
	if strings.EqualFold(name, "winlogon") || strings.EqualFold(name, "disconnect") {
		return "winlogon"
	}
	return "default"
}

// deskPollEvery is how often an idle worker re-checks the input desktop, so a lock or logoff is reported even
// while nothing is streaming.
const deskPollEvery = time.Second

// deskWorker runs ALL desktop-bound work (GDI capture, SendInput, cursor, clipboard) on ONE OS thread that is
// locked to its goroutine for life and creates no windows (SetThreadDesktop fails on a thread that owns windows
// or hooks; the UI thread is separate). Jobs run strictly one at a time in the order they were queued. Before
// every job the worker attaches to the input desktop; a change of its kind is reported through onDesktop.
type deskWorker struct {
	follower  DesktopFollower // nil: no desktop following, jobs just run serialised
	onDesktop func(kind string)
	poll      time.Duration // idle re-check period; <=0 disables

	jobs chan deskJob
	quit chan struct{}
	dead chan struct{} // closed when the loop has exited
	once sync.Once

	last      string // last reported kind; owned by the worker goroutine
	attachErr error  // of the last attach, nil after a good one; owned by the worker goroutine (read it only in a job)
}

type deskJob struct {
	fn   func()
	done chan struct{} // nil for Post
}

// newDeskWorker starts the worker. last is the kind already reported to the service (the hello's desktop).
func newDeskWorker(f DesktopFollower, last string, onDesktop func(string), poll time.Duration) *deskWorker {
	w := &deskWorker{
		follower:  f,
		onDesktop: onDesktop,
		poll:      poll,
		jobs:      make(chan deskJob, 64),
		quit:      make(chan struct{}),
		dead:      make(chan struct{}),
		last:      last,
	}
	go w.loop()
	return w
}

func (w *deskWorker) loop() {
	runtime.LockOSThread() // never unlocked: this goroutine owns its thread (and its desktop) for life
	defer close(w.dead)
	var tick <-chan time.Time
	if w.follower != nil && w.poll > 0 {
		t := time.NewTicker(w.poll)
		defer t.Stop()
		tick = t.C
	}
	for {
		select {
		case <-w.quit:
			return
		case <-tick:
			w.follow()
		case j := <-w.jobs:
			// A quit that raced with a queued job wins: do not start new work on a stopped worker.
			select {
			case <-w.quit:
				return
			default:
			}
			w.follow()
			j.fn()
			if j.done != nil {
				close(j.done)
			}
		}
	}
}

// follow attaches the thread to the input desktop and reports a change of its kind. Best effort: a failed attach
// leaves the thread where it was and reports nothing; its error is kept in attachErr.
func (w *deskWorker) follow() {
	if w.follower == nil {
		return
	}
	kind, err := w.follower.AttachInputDesktop()
	w.attachErr = err
	if err != nil || kind == "" || kind == w.last {
		return
	}
	w.last = kind
	if w.onDesktop != nil {
		w.onDesktop(kind)
	}
}

// Do runs fn on the worker thread and waits for it. It reports false, without running fn, when the worker is
// stopped.
func (w *deskWorker) Do(fn func()) bool {
	j := deskJob{fn: fn, done: make(chan struct{})}
	select { // a stopped worker wins over a free queue slot
	case <-w.dead:
		return false
	default:
	}
	select {
	case w.jobs <- j:
	case <-w.dead:
		return false
	}
	select {
	case <-j.done:
		return true
	case <-w.dead:
		select { // the job may have finished right before the loop exited
		case <-j.done:
			return true
		default:
			return false
		}
	}
}

// Post queues fn and returns without waiting; order among Post and Do calls is preserved. It reports false when
// the worker is stopped. It blocks while the queue is full, never drops: a lost key-up would stick a key.
func (w *deskWorker) Post(fn func()) bool {
	select {
	case <-w.dead:
		return false
	default:
	}
	select {
	case w.jobs <- deskJob{fn: fn}:
		return true
	case <-w.dead:
		return false
	}
}

// Stop ends the worker after the job in flight; queued jobs are dropped. It does not wait: a hung syscall must
// not hang the helper's shutdown.
func (w *deskWorker) Stop() {
	w.once.Do(func() { close(w.quit) })
}
