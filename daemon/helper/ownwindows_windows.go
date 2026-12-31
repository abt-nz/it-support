// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"errors"
	"fmt"
	"sync"
	"syscall"
	"time"
	"unsafe"

	"github.com/lxn/walk"
	"github.com/lxn/win"
	"golang.org/x/sys/windows"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// Remote input does nothing in the helper's own windows. Two hooks of the window thread see each input message when
// the thread takes it from its queue: before a window is activated, before walk's shortcuts and any window procedure,
// also in the move and menu loops of Windows. WH_MOUSE eats what guardMouse refuses; WH_GETMESSAGE makes a remote key
// message nothing (in WH_KEYBOARD GetMessageExtraInfo still belongs to the message before).

const (
	whGetMessage  = 3
	whMouse       = 7
	hcAction      = 0
	wmMouseHWheel = 0x020E
)

var (
	procSetWindowsHookEx    = modUser32.NewProc("SetWindowsHookExW")
	procCallNextHookEx      = modUser32.NewProc("CallNextHookEx")
	procGetMessageExtraInfo = modUser32.NewProc("GetMessageExtraInfo")
)

// own is what the hooks know about the thread's windows. Window thread only.
var own struct {
	// prompt: a consent prompt is on the screen. Set and cleared in closures of the thread's queue, which no modal
	// loop runs, so never while a window is held.
	prompt bool
	drag   bool // the hold that runs was begun by a viewer
	quiet  bool // the latest press that was let through is remote: it activates no window
}

// mouseHookStruct is MOUSEHOOKSTRUCT.
type mouseHookStruct struct {
	pt    win.POINT
	hwnd  win.HWND
	hit   uint32
	extra uintptr
}

var (
	guardOnce sync.Once
	guardErr  error
)

// guardedUIThread is getUIThread for a process that shows session windows: with the hooks on the thread. After an
// error no such window may be shown.
func guardedUIThread() (*uiThread, error) {
	u, err := getUIThread()
	if err != nil {
		return nil, err
	}
	guardOnce.Do(func() {
		done := make(chan error, 1)
		u.root.Synchronize(func() { done <- hookThread() })
		select {
		case err := <-done:
			guardErr = err
		case <-time.After(5 * time.Second):
			guardErr = errors.New("helper: input guard: timed out")
		}
	})
	return u, guardErr
}

// hookThread puts the hooks on the calling thread.
func hookThread() error {
	for _, h := range []struct{ id, proc uintptr }{{whMouse, mouseHook}, {whGetMessage, getMessageHook}} {
		if r, _, err := procSetWindowsHookEx.Call(h.id, h.proc, 0, uintptr(windows.GetCurrentThreadId())); r == 0 {
			return fmt.Errorf("helper: input guard: SetWindowsHookEx(%d): %w", h.id, err)
		}
	}
	return nil
}

// The hook procedures are created once: syscall.NewCallback slots are never freed. (The direct conversion of lParam
// does not pass go vet.)
var mouseHook = syscall.NewCallback(func(code, wParam, lParam uintptr) uintptr {
	if int32(code) >= 0 &&
		eatMouse(uint32(wParam), *(**mouseHookStruct)(unsafe.Pointer(&lParam)), int32(code) == hcAction) {
		return 1
	}
	r, _, _ := procCallNextHookEx.Call(0, code, wParam, lParam)
	return r
})

var getMessageHook = syscall.NewCallback(func(code, wParam, lParam uintptr) uintptr {
	if int32(code) >= 0 {
		dropRemoteKey(*(**win.MSG)(unsafe.Pointer(&lParam)), wParam&win.PM_REMOVE != 0)
	}
	r, _, _ := procCallNextHookEx.Call(0, code, wParam, lParam)
	return r
})

// eatMouse judges a mouse message of the window thread; true: it is not taken, and it leaves the queue. removed: it
// leaves the queue with this call also when it is taken; otherwise it is only looked at and comes again.
func eatMouse(msg uint32, m *mouseHookStruct, removed bool) bool {
	held := drag.held.Load() != 0
	own.drag = own.drag && held // a press that began no loop leaves no permission behind
	viewer, remote := markOf(m.extra)
	if !remote {
		own.quiet = false
		return false
	}
	e := guardEvent{viewer: viewer, kind: guardOther}
	switch msg {
	case win.WM_MOUSEMOVE, win.WM_NCMOUSEMOVE:
		e.kind = guardMove
	case win.WM_LBUTTONDOWN, win.WM_NCLBUTTONDOWN:
		e.kind = guardLeftDown
	case win.WM_LBUTTONUP, win.WM_NCLBUTTONUP:
		e.kind = guardLeftUp
	}
	w := drag.windows[m.hwnd]
	e.caption = msg == win.WM_NCLBUTTONDOWN && m.hit == win.HTCAPTION && w != nil && w.viewerDrag
	pass, byViewer := guardMouse(guardState{prompt: own.prompt, held: held, drag: own.drag}, e)
	if removed || !pass {
		own.drag = byViewer
	}
	if !pass {
		if countedMouse(msg) {
			noteRefused(viewer)
		}
		return true
	}
	if isPress(uint16(msg)) {
		own.quiet = true
	}
	return false
}

// countedMouse reports whether a refused mouse message is counted: a press of a button (a double click is one) or a
// wheel step.
func countedMouse(msg uint32) bool {
	switch msg {
	case win.WM_LBUTTONDBLCLK, win.WM_RBUTTONDBLCLK, win.WM_MBUTTONDBLCLK, win.WM_XBUTTONDBLCLK,
		win.WM_NCLBUTTONDBLCLK, win.WM_NCRBUTTONDBLCLK, win.WM_NCMBUTTONDBLCLK, win.WM_NCXBUTTONDBLCLK,
		win.WM_MOUSEWHEEL, wmMouseHWheel:
		return true
	}
	return isPress(uint16(msg))
}

// dropRemoteKey makes a remote key message nothing. It is counted once, when it leaves the queue.
func dropRemoteKey(m *win.MSG, removed bool) {
	down := m.Message == win.WM_KEYDOWN || m.Message == win.WM_SYSKEYDOWN
	if !down && m.Message != win.WM_KEYUP && m.Message != win.WM_SYSKEYUP {
		return
	}
	info, _, _ := procGetMessageExtraInfo.Call()
	viewer, remote := markOf(info)
	if !remote {
		return
	}
	if down && removed {
		noteRefused(viewer)
	}
	m.Message = win.WM_NULL
}

// noteRefused counts one refused press, wheel step or key for the running session.
func noteRefused(viewer bool) {
	window := link.RefusedWindowIndicator
	if own.prompt {
		window = link.RefusedWindowPrompt
	}
	hookRefusals.Load().note(window, viewer, 1)
}

// watchQuick watches a window of the quick exe, once, and gives it the keyboard by a press of the person only, as
// the service's windows have it: without that an eaten remote press leaves no window in front at all. UI thread only.
func watchQuick(mw *walk.MainWindow, viewerDrag bool) {
	if drag.windows[mw.Handle()] != nil {
		return
	}
	notByItself(mw.Handle())
	watchHold(mw, &watchedWindow{pressActivates: true, viewerDrag: viewerDrag, dropped: func(pxRect, bool) {}})
}
