// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"errors"
	"fmt"
	"sync"
	"time"
)

// ScreenError is why one frame of the screen could not be made: a pair of link.ScreenErrorSteps and the Windows
// error number of the call that failed (0 = not given).
type ScreenError struct {
	Code, Step string
	Errno      uint32
}

func (e *ScreenError) Error() string {
	if e.Code == "monitors" && e.Step == "none" {
		return "helper: no monitors enumerated"
	}
	return fmt.Sprintf("helper: no screen image: %s/%s (Windows error %d)", e.Code, e.Step, e.Errno)
}

// screenErrorOf is the ScreenError in err, or "capture/other" for an error that names no step.
func screenErrorOf(err error) *ScreenError {
	var se *ScreenError
	if errors.As(err, &se) {
		return se
	}
	return &ScreenError{Code: "capture", Step: "other"}
}

const (
	screenErrorAfter = 3 * time.Second // a failure is told once it has lasted this long, unbroken
	screenErrorEvery = 5 * time.Second // and then again this often while it lasts
)

// screenFailure times the unbroken run of failed frames. It is on the runner, not in the stream loop: a keyframe
// request restarts the loop and must not restart the 3 s.
type screenFailure struct {
	mu          sync.Mutex
	since, sent time.Time
	after       time.Duration // 0 = screenErrorAfter
	every       time.Duration // 0 = screenErrorEvery
}

// ok ends the run of failures: a frame was made.
func (f *screenFailure) ok() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.since, f.sent = time.Time{}, time.Time{}
}

// failed records a failed frame at now and reports whether it is time to tell the service.
func (f *screenFailure) failed(now time.Time) (report bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	after, every := f.after, f.every
	if after == 0 {
		after = screenErrorAfter
	}
	if every == 0 {
		every = screenErrorEvery
	}
	if f.since.IsZero() {
		f.since = now
	}
	if now.Sub(f.since) < after || (!f.sent.IsZero() && now.Sub(f.sent) < every) {
		return false
	}
	f.sent = now
	return true
}

// screenFailed records a failed frame of the stream and, once the failure has lasted, sends screen_error. It reports
// whether it sent one.
func (r *runner) screenFailed(err error) (reported bool) {
	if !r.screenFail.failed(time.Now()) {
		return false
	}
	se := screenErrorOf(err)
	_ = r.conn.WriteJSON(ScreenErrorMsg{T: "screen_error", Code: se.Code, Step: se.Step, Errno: se.Errno})
	return true
}
