// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"runtime"
	"slices"
	"syscall"
	"testing"
	"time"
)

// The screen capture failures on real Windows, as far as a CI runner allows (docs/ci.md). No test here may skip.

// logPlainCapture records what this machine does with an ordinary capture of its first monitor, without a verdict.
func logPlainCapture(t *testing.T) {
	t.Helper()
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	monitors, err := enumMonitors()
	if err != nil || len(monitors) == 0 {
		t.Logf("plain capture: no monitor to capture (%d listed, error %v)", len(monitors), err)
		return
	}
	img, err := captureMonitor(monitors[0])
	if err != nil {
		e := screenErrorOf(err)
		t.Logf("plain capture of %+v: %s/%s errno=%d (%v)", monitors[0], e.Code, e.Step, e.Errno, err)
		return
	}
	t.Logf("plain capture of %+v: a picture of %v", monitors[0], img.Bounds())
}

func TestWindowsCallErrno(t *testing.T) {
	for _, c := range []struct {
		err  error
		want uint32
	}{
		{syscall.Errno(5), 5},
		{fmt.Errorf("BitBlt: %w", syscall.Errno(6)), 6},
		{syscall.Errno(0), 0},
		{errors.New("not a Windows error"), 0},
		{nil, 0},
	} {
		if got := callErrno(c.err); got != c.want {
			t.Errorf("callErrno(%v) = %d, want %d", c.err, got, c.want)
		}
	}
}

// A real CreateCompatibleBitmap refuses a bitmap of 2^30 x 2^30: the failure names that call.
func TestWindowsCaptureFailureHasStepAndErrno(t *testing.T) {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	img, err := captureMonitor(Monitor{W: 1 << 30, H: 1 << 30})
	if err == nil {
		t.Fatalf("a picture of 2^30 x 2^30: %v", img.Bounds())
	}
	var se *ScreenError
	if !errors.As(err, &se) {
		t.Fatalf("an error without a step: %v", err)
	}
	t.Logf("%s/%s errno=%d (%v)", se.Code, se.Step, se.Errno, err)
	if se.Code != "capture" || se.Step != "create_bitmap" {
		t.Fatalf("got %s/%s, want capture/create_bitmap", se.Code, se.Step)
	}
	logPlainCapture(t)
}

// The stream of a monitor that does not exist is reported, through the real backend and desktop worker.
func TestWindowsMissingMonitorIsReported(t *testing.T) {
	a, peer := net.Pipe()
	t.Cleanup(func() { a.Close(); peer.Close() })
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	b := &windowsBackend{} // not newBackend(), which starts the UI
	r := &runner{conn: &safeConn{c: a}, backend: b, sessionID: "t1"}
	r.cancelRun = cancel
	r.desk = newDeskWorker(b, "default", func(string) {}, 0)
	t.Cleanup(r.desk.Stop)
	r.indicatorUp.Store(true)
	r.screenFail.after, r.screenFail.every = 10*time.Millisecond, 10*time.Millisecond

	reports := make(chan ScreenErrorMsg, 1)
	go func() {
		for {
			_, payload, err := ReadFrame(peer)
			if err != nil {
				return
			}
			var m ScreenErrorMsg
			if json.Unmarshal(payload, &m) == nil && m.T == "screen_error" {
				select {
				case reports <- m:
				default:
				}
			}
		}
	}()
	r.startStream(ctx, StreamStartMsg{T: "stream_start", Monitor: 99, FPSMax: 20, Quality: 40})
	t.Cleanup(r.stopStream) // cleanups run last-in first-out: before the worker stops and the pipe closes

	select {
	case m := <-reports:
		t.Logf("reported %s/%s errno=%d", m.Code, m.Step, m.Errno)
		ok := (m.Code == "monitors" && slices.Contains([]string{"missing", "none", "enum"}, m.Step)) ||
			(m.Code == "desktop" && slices.Contains([]string{"open", "attach"}, m.Step))
		if !ok {
			t.Fatalf("got %s/%s", m.Code, m.Step)
		}
	case <-time.After(30 * time.Second):
		t.Fatal("no screen_error for a monitor that does not exist")
	}
	logPlainCapture(t)
}
