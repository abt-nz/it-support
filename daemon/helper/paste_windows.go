// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"bytes"
	"errors"
	"runtime"
	"slices"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unsafe"

	"github.com/lxn/win"
	"golang.org/x/sys/windows"

	"github.com/abt-nz/it-support/daemon/brand"
	"github.com/abt-nz/it-support/daemon/core/link"
)

// The Windows side of a paste (paste.go). The text goes on the clipboard by delayed rendering: Windows asks a window
// of ours for it when somebody reads, so it can be given to the program with the focus and to nobody before it, and
// that read is what tells that the text was taken. The window is message only and has a thread of its own: the desktop
// worker owns no window, and walk's thread runs modal loops. The window thread never waits for the worker, the runner
// or a lock held across a job: EmptyClipboard on the worker and GetClipboardData in the target send messages to it.

// Own procs: lxn/win throws the last error away, and does not declare them all.
var (
	procPasteOpenClipboard               = modUser32.NewProc("OpenClipboard")
	procPasteCloseClipboard              = modUser32.NewProc("CloseClipboard")
	procPasteEmptyClipboard              = modUser32.NewProc("EmptyClipboard")
	procPasteSetClipboardData            = modUser32.NewProc("SetClipboardData")
	procPasteGetClipboardData            = modUser32.NewProc("GetClipboardData")
	procPasteEnumClipboardFormats        = modUser32.NewProc("EnumClipboardFormats")
	procPasteIsClipboardFormatAvailable  = modUser32.NewProc("IsClipboardFormatAvailable")
	procPasteRegisterClipboardFormat     = modUser32.NewProc("RegisterClipboardFormatW")
	procPasteGetOpenClipboardWindow      = modUser32.NewProc("GetOpenClipboardWindow")
	procPasteGetClipboardOwner           = modUser32.NewProc("GetClipboardOwner")
	procPasteChangeWindowMessageFilterEx = modUser32.NewProc("ChangeWindowMessageFilterEx")
	procPasteGetGUIThreadInfo            = modUser32.NewProc("GetGUIThreadInfo")
	procPasteGetAsyncKeyState            = modUser32.NewProc("GetAsyncKeyState")
	procPasteCountClipboardFormats       = modUser32.NewProc("CountClipboardFormats")
	procPasteSendMessageTimeout          = modUser32.NewProc("SendMessageTimeoutW")
	procPasteGlobalSize                  = windows.NewLazySystemDLL("kernel32.dll").NewProc("GlobalSize")
)

const (
	pasteCFText        = 1
	pasteCFOEMText     = 7
	pasteCFUnicodeText = 13
	pasteCFLocale      = 16

	pasteMsgFilterAllow = 1
	pasteWMEnd          = win.WM_APP + 1
	pasteWMKeep         = win.WM_APP + 2
	pasteKept           = 1 // the window procedure's answer to pasteWMKeep

	pasteWindowWait = 500 * time.Millisecond // for the window to come up, to keep, and to go
	pasteOpenTries  = 5
	pasteOpenEvery  = 20 * time.Millisecond

	pasteFocusWait  = 300 * time.Millisecond // for a click or a key just sent to move the focus
	pasteFocusEvery = 20 * time.Millisecond

	// The longest old text that is copied to be put back, in bytes of its memory.
	pasteMaxOld = 8 << 20

	pasteAskedOther   = 1
	pasteAskedUnknown = 2
)

// pasteFormatNames are the registered formats a plain text may come with: they hold no content. The first
// pasteMarkCount keep a text out of the clipboard history and the cloud; we set them, each as a DWORD 0.
var pasteFormatNames = []string{
	"ExcludeClipboardContentFromMonitorProcessing",
	"CanIncludeInClipboardHistory",
	"CanUploadToCloudClipboard",
	"Clipboard Viewer Ignore",
}

const pasteMarkCount = 3

var (
	_ Paster = (*windowsBackend)(nil)

	pasteWindows sync.Map // win.HWND -> *winPaste

	// The window procedure is created once: syscall.NewCallback slots are never freed.
	pasteWndProcCB = syscall.NewCallback(pasteWndProc)

	// pasteClass registers the window class once; nil when Windows refused it.
	pasteClass = sync.OnceValue(func() *uint16 {
		name := syscall.StringToUTF16Ptr(brand.ProductName + "-paste")
		wc := win.WNDCLASSEX{LpfnWndProc: pasteWndProcCB, HInstance: win.GetModuleHandle(nil), LpszClassName: name}
		wc.CbSize = uint32(unsafe.Sizeof(wc))
		if win.RegisterClassEx(&wc) == 0 {
			return nil
		}
		return name
	})
)

// winPaste is one paste and its window.
type winPaste struct {
	hwnd    win.HWND
	targets []uint32 // in front when the job looked, so they may be given the text; not changed once the window is there
	// text is ours, no NUL: the window thread renders it and clears it on Keep; PutBack compares it until then.
	text    []uint16
	old     []uint16 // the text that was there, with hadText; put and PutBack, on the worker
	hadText bool
	locale  []byte // CF_LOCALE of the old text, nil when there was none

	emptied bool // PutBack has emptied the clipboard; its jobs' own

	// msg is the window thread's, for its loop. A field, not a variable of the loop: GetMessage keeps its address
	// while it runs the window procedure, and a procedure that grows the stack moves what is on it. The message would
	// be written to the old place and lost, and with it the one that ends the window.
	msg win.MSG

	serving    atomic.Bool  // the paste has begun: a reader with a window of a target's process is given the text
	sending    atomic.Bool  // ctrl+v is being sent or is out: before it, no reader without a window is given the text
	unverified atomic.Bool  // the text was handed to a reader that could not be told
	putting    atomic.Bool  // our own restore is emptying the clipboard
	asked      atomic.Int32 // who was last refused
	kept       atomic.Bool  // Keep has been done: the text is gone and the restore waits
	left       atomic.Bool  // the text was rendered and nobody is known to have emptied the clipboard since
	gone       atomic.Bool  // WM_DESTROY has come or the message loop has ended: the window answers no more

	read, lost, end, done chan struct{}
	readOnce, lostOnce    sync.Once
	endOnce               sync.Once
}

// beginPasteWindows is BeginPaste: one job of the desktop worker.
func beginPasteWindows(text []uint16, until time.Time, send func(chord func() error) (bool, error)) (PasteRun, string) {
	targets, code := pasteTarget()
	if code != "" {
		clear(text)
		return nil, code
	}
	p := newWinPaste(targets, text)
	if !p.show() {
		return nil, link.PasteClipboardFailed
	}
	changed, code := p.put()
	switch {
	case !changed:
		p.End()
		return nil, code
	case code != "":
		return p, code
	case !time.Now().Before(until): // a hung owner of the old content can hold put: the service has given up
		return p, link.PasteBusy
	}
	p.serving.Store(true)
	// The gate runs the chord only past its prompt check, with its lock held: nothing refuses the paste after it.
	paused, err := send(func() error {
		p.sending.Store(true)
		return pasteChord()
	})
	if paused {
		code = link.PastePromptOpen
	} else if err != nil {
		code = link.PasteKeysFailed
	}
	if code != "" {
		p.serving.Store(false)
		p.sending.Store(false)
	}
	return p, code
}

func newWinPaste(targets []uint32, text []uint16) *winPaste {
	return &winPaste{targets: targets, text: text,
		read: make(chan struct{}), lost: make(chan struct{}), end: make(chan struct{}), done: make(chan struct{})}
}

// pasteGUIThreadInfo is GUITHREADINFO.
type pasteGUIThreadInfo struct {
	size, flags                                        uint32
	active, focus, capture, menuOwner, moveSize, caret win.HWND
	caretRect                                          win.RECT
}

// pasteFrontWindows are the window in front and the focus in it (they differ for a hosted control), none when no
// window is in front. It waits for nobody: the window thread asks too.
func pasteFrontWindows() []win.HWND {
	front := win.GetForegroundWindow()
	if front == 0 {
		return nil
	}
	windowsInFront := []win.HWND{front}
	info := pasteGUIThreadInfo{}
	info.size = uint32(unsafe.Sizeof(info))
	if ok, _, _ := procPasteGetGUIThreadInfo.Call(0, uintptr(unsafe.Pointer(&info))); ok != 0 && info.focus != 0 {
		windowsInFront = append(windowsInFront, info.focus)
	}
	return windowsInFront
}

// pasteInFront are the processes of pasteFrontWindows.
func pasteInFront() (pids []uint32) {
	for _, h := range pasteFrontWindows() {
		var pid uint32
		if win.GetWindowThreadProcessId(h, &pid); pid != 0 {
			pids = append(pids, pid)
		}
	}
	return pids
}

// pasteChromiumInFront reports whether the window in front or the focus in it is of a Chromium class. Reading a class
// name sends the window no message.
func pasteChromiumInFront() bool {
	for _, h := range pasteFrontWindows() {
		var name [256]uint16
		win.GetClassName(h, &name[0], len(name))
		if pasteChromiumClass(windows.UTF16ToString(name[:])) {
			return true
		}
	}
	return false
}

// pasteTarget says who is in front before ctrl+v. code is why nothing is pasted now.
func pasteTarget() (pids []uint32, code string) {
	if currentDesktopName() == "winlogon" { // the quick exe follows no desktop: the runner cannot tell there
		return nil, link.PasteSecureDesktop
	}
	// A click or a key sent just before moves the focus only once its program has handled it: look again for a moment
	// before saying that no window, or one of ours, has the keyboard.
	self := windows.GetCurrentProcessId()
	for end := time.Now().Add(pasteFocusWait); ; time.Sleep(pasteFocusEvery) {
		pids = pasteInFront()
		ours := slices.Contains(pids, self) // remote keys die in our own windows
		if len(pids) > 0 && !ours {
			break
		}
		if time.Now().Before(end) {
			continue
		}
		if ours {
			return nil, link.PasteOwnWindow
		}
		return nil, link.PasteNoFocus
	}
	// A key that is held would make another chord of ctrl+v. The person's keys are not let go for them.
	for _, vk := range []uintptr{win.VK_SHIFT, win.VK_CONTROL, win.VK_MENU, win.VK_LWIN, win.VK_RWIN, 'V'} {
		if state, _, _ := procPasteGetAsyncKeyState.Call(vk); state&0x8000 != 0 {
			return nil, link.PasteModifierHeld
		}
	}
	return pids, ""
}

// show brings the window up on its thread. On false the paste is over, and the text cleared.
func (p *winPaste) show() bool {
	ready := make(chan win.HWND, 1)
	go p.window(ready)
	select {
	case p.hwnd = <-ready:
		if p.hwnd != 0 {
			return true
		}
		p.End()
	case <-time.After(pasteWindowWait):
		go func() { // nobody will use it: end it when it comes
			p.hwnd = <-ready
			p.End()
		}()
	}
	return false
}

// window is the thread of the paste window, until End.
func (p *winPaste) window(ready chan<- win.HWND) {
	runtime.LockOSThread() // never unlocked: the thread ends with the goroutine
	defer close(p.done)
	var hwnd win.HWND
	if class := pasteClass(); class != nil {
		hwnd = win.CreateWindowEx(0, class, nil, 0, 0, 0, 0, 0, win.HWND_MESSAGE, 0, win.GetModuleHandle(nil), nil)
	}
	if hwnd != 0 {
		pasteWindows.Store(hwnd, p)
		// best effort: we may run as SYSTEM, and the reader, or who takes the clipboard over, with lower rights
		for _, msg := range []uintptr{win.WM_RENDERFORMAT, win.WM_DESTROYCLIPBOARD} {
			_, _, _ = procPasteChangeWindowMessageFilterEx.Call(uintptr(hwnd), msg, pasteMsgFilterAllow, 0)
		}
	}
	ready <- hwnd
	if hwnd != 0 {
		for win.GetMessage(&p.msg, 0, 0, 0) > 0 {
			win.DispatchMessage(&p.msg)
		}
		p.gone.Store(true)
		// A WM_DESTROY that somebody posted ends the loop and leaves the window: it would own the clipboard with a thread
		// that answers nothing, and whoever empties or reads the clipboard would hang. For a destroyed one this fails.
		win.DestroyWindow(hwnd)
		pasteWindows.CompareAndDelete(hwnd, p)
	}
	<-p.end // the worker is done with the texts
	clear(p.text)
	clear(p.old)
	clear(p.locale)
}

func pasteWndProc(hwnd, msg, wParam, lParam uintptr) uintptr {
	if v, ok := pasteWindows.Load(win.HWND(hwnd)); ok {
		p := v.(*winPaste)
		switch uint32(msg) {
		case win.WM_RENDERFORMAT:
			if wParam == pasteCFUnicodeText {
				p.render()
			}
			return 0
		case win.WM_RENDERALLFORMATS:
			return 0 // a text that nobody was given dies with the window
		case win.WM_DESTROYCLIPBOARD:
			// A wake-up only: any program may post it. Nothing is decided here, as the owner still reads as our window
			// while another program's EmptyClipboard runs; PutBack and Left look at the owner later.
			if !p.putting.Load() {
				p.lostOnce.Do(func() { close(p.lost) })
			}
			return 0
		case pasteWMKeep:
			// On the thread that renders: a render is over, with read and left set, or comes after this and is refused.
			p.serving.Store(false)
			p.sending.Store(false)
			clear(p.text)
			p.text = nil
			p.kept.Store(true)
			return pasteKept
		case pasteWMEnd:
			win.DestroyWindow(win.HWND(hwnd))
			return 0
		case win.WM_DESTROY: // by End, or by another program (a WM_CLOSE): the thread must not stay with the texts
			p.gone.Store(true) // before the wake-up
			p.lostOnce.Do(func() { close(p.lost) })
			win.PostQuitMessage(0)
			return 0
		}
	}
	return win.DefWindowProc(win.HWND(hwnd), uint32(msg), wParam, lParam)
}

// render answers a read. The reader has the clipboard open; only one of the target's processes is given the text, so
// that a program that watches the clipboard neither gets it nor uses up the one sign of a read. A reader that opened
// the clipboard without a window cannot be told. Chromium reads so: such a reader is given the text only once ctrl+v
// is being sent and while a Chromium window is in front or has the focus, both looked at now; Reader says then that
// it was not verified. Otherwise it is refused. This is best effort, not a boundary: a reader with a window is told
// by that window, and a program may pass one that is not its own; one without may be any program.
func (p *winPaste) render() {
	opener, _, _ := procPasteGetOpenClipboardWindow.Call()
	if opener == 0 {
		if !p.sending.Load() || !pasteChromiumInFront() {
			p.asked.Store(pasteAskedUnknown)
			return
		}
		if pasteSet(pasteCFUnicodeText, pasteUnicode(p.text)) {
			p.unverified.Store(true) // before the read is signalled: the runner looks at it then
			p.left.Store(true)
			p.readOnce.Do(func() { close(p.read) })
		}
		return
	}
	var pid uint32
	win.GetWindowThreadProcessId(win.HWND(opener), &pid)
	// Or in front now: a click sent right before the paste may have brought its program to the front only after the job
	// looked, and ctrl+v went there. Never a window of ours.
	if !slices.Contains(p.targets, pid) && (pid == windows.GetCurrentProcessId() || !slices.Contains(pasteInFront(), pid)) {
		p.asked.Store(pasteAskedOther)
		return
	}
	if p.serving.Load() && pasteSet(pasteCFUnicodeText, pasteUnicode(p.text)) {
		p.left.Store(true) // before the read is signalled, as above
		p.readOnce.Do(func() { close(p.read) })
	}
}

// put replaces the clipboard with our text, under one open: nobody sees it without the marks. changed says that the
// clipboard is not what it was, whatever the code.
func (p *winPaste) put() (changed bool, code string) {
	formats, ok := pasteFormats()
	if !ok {
		return false, link.PasteClipboardFailed
	}
	if !pasteOpen(p.hwnd) {
		return false, link.PasteClipboardBusy
	}
	defer func() { _, _, _ = procPasteCloseClipboard.Call() }()
	if code := p.keep(formats); code != "" {
		return false, code
	}
	marks, ok := pasteMarks(formats)
	defer pasteDrop(marks)
	if !ok {
		return false, link.PasteClipboardFailed
	}
	if r, _, _ := procPasteEmptyClipboard.Call(); r == 0 {
		return false, link.PasteClipboardFailed
	}
	// No data: rendered when asked for. The answer is 0 then also when it worked, so the error number tells.
	_, _, err := procPasteSetClipboardData.Call(pasteCFUnicodeText, 0)
	if callErrno(err) != 0 || !pasteAvailable(pasteCFUnicodeText) || !pasteGive(marks) {
		return true, link.PasteClipboardFailed
	}
	return true, ""
}

// keep reads what the open clipboard holds. Only nothing or a plain text can be put back.
func (p *winPaste) keep(contentFree []uintptr) (code string) {
	hasText := false
	for format := uintptr(0); ; {
		next, _, err := procPasteEnumClipboardFormats.Call(format)
		if next == 0 {
			if callErrno(err) != 0 {
				return link.PasteClipboardFailed
			}
			break
		}
		switch format = next; {
		case format == pasteCFText || format == pasteCFOEMText || format == pasteCFUnicodeText:
			hasText = true
		case format == pasteCFLocale || slices.Contains(contentFree, format):
		default:
			return link.PasteClipboardNotText
		}
	}
	if !hasText {
		return ""
	}
	old, ok, huge := pasteGetText()
	if huge {
		return link.PasteClipboardNotText
	}
	if !ok {
		return link.PasteClipboardFailed
	}
	p.old, p.hadText = old, true
	if locale, ok := pasteGet(pasteCFLocale); ok && len(locale) >= 4 {
		p.locale = locale[:4]
	}
	return ""
}

// PutBack is one try of the restore, a job of the worker: all with the clipboard open, so that nothing changes between
// the look and the change. What is not ours any more is left alone. The clipboard's sequence number is no help:
// rendering may raise it. After Keep a try does not sleep, copies the old text only once the clipboard is open, and
// knows the clipboard as ours by its owner alone.
func (p *winPaste) PutBack() string {
	kept := p.kept.Load()
	// A window that is gone is not asked and the clipboard is not touched: EmptyClipboard would send to its owner.
	if kept && p.gone.Load() {
		return link.PasteChangedByOther
	}
	// Another owner is told also of a closed clipboard. No owner is looked at below, once it is open.
	if owner, _ := pasteOwner(); kept && signalled(p.lost) && owner != 0 && owner != p.hwnd {
		return link.PasteChangedByOther
	}
	// After a switch to another desktop (lock, UAC) the worker may be refused our window: the clipboard is then opened
	// without one. EmptyClipboard leaves it without an owner then; SetClipboardData takes data all the same, as in
	// clipboardSetText, although the documentation of OpenClipboard says it fails.
	open := pasteOpen
	if kept {
		open = pasteOpenNow
	}
	if !open(p.hwnd) && !open(0) {
		return link.PasteNotRestored
	}
	defer func() { _, _, _ = procPasteCloseClipboard.Call() }()
	owner, _ := pasteOwner()
	count, _, _ := procPasteCountClipboardFormats.Call()
	// Empty after an earlier try of ours that could not set the old text: still ours to fill.
	if owner != p.hwnd && !(p.emptied && count == 0) {
		if kept { // the text is gone: nothing to compare with
			return link.PasteChangedByOther
		}
		now, ok, _ := pasteGetText()
		ours := ok && slices.Equal(now, p.text)
		clear(now)
		if !ours {
			return link.PasteChangedByOther
		}
	}
	var items []pasteItem // made before the clipboard is emptied; the text first
	defer func() { pasteDrop(items) }()
	if p.hadText {
		formats, ok := pasteFormats()
		if !ok {
			return link.PasteNotRestored
		}
		text := pasteItem{pasteCFUnicodeText, pasteUnicode(p.old)}
		marks, ok := pasteMarks(formats)
		items = append([]pasteItem{text}, marks...)
		if !ok || text.mem == 0 {
			return link.PasteNotRestored
		}
		if p.locale != nil {
			items = append(items, pasteItem{pasteCFLocale, pasteBytes(p.locale)})
		}
	}
	p.putting.Store(true)
	emptied, _, _ := procPasteEmptyClipboard.Call()
	p.putting.Store(false)
	if emptied == 0 {
		return link.PasteNotRestored
	}
	p.emptied = true
	p.left.Store(false)
	if p.hadText {
		// The text first: when it is refused the clipboard stays empty, which the next try knows as ours. All under one
		// open, so nobody sees the text without the marks.
		if !pasteGive(items[:1]) {
			return link.PasteNotRestored
		}
		pasteGive(items[1:]) // a mark that fails does not cost the user their text
	}
	return link.PasteRestored
}

// Keep asks the window thread to give the text to nobody from now on and to clear it; see PasteRun.
func (p *winPaste) Keep() bool {
	if p.hwnd == 0 {
		return false
	}
	var result uintptr
	r, _, _ := procPasteSendMessageTimeout.Call(uintptr(p.hwnd), pasteWMKeep, 0, 0, 0, // SMTO_NORMAL
		uintptr(pasteWindowWait.Milliseconds()), uintptr(unsafe.Pointer(&result)))
	return r != 0 && result == pasteKept
}

// Left looks at the owner after a WM_DESTROYCLIPBOARD: only another owner, or none, says that the clipboard has been
// emptied. A window that is gone tells nothing: what it rendered stays.
func (p *winPaste) Left() bool {
	if p.left.Load() && signalled(p.lost) {
		// gone is looked at after the owner: not gone now, the window was there then
		if owner, known := pasteOwner(); known && owner != p.hwnd && !p.gone.Load() {
			p.left.Store(false)
		}
	}
	return p.left.Load()
}

func (p *winPaste) Read() <-chan struct{} { return p.read }

func (p *winPaste) Lost() <-chan struct{} { return p.lost }

func (p *winPaste) Asked() string {
	switch p.asked.Load() {
	case pasteAskedOther:
		return "other"
	case pasteAskedUnknown:
		return "unknown"
	}
	return ""
}

func (p *winPaste) Reader() string {
	if p.unverified.Load() {
		return link.PasteReaderUnverified
	}
	return ""
}

// End destroys the window, which clears the texts that are still there on its thread; it comes after the last PutBack.
// No reader is given the text from here on, also when the window outlives the wait.
func (p *winPaste) End() {
	p.endOnce.Do(func() {
		p.serving.Store(false)
		p.sending.Store(false)
		close(p.end)
		if p.hwnd != 0 { // a message to no window would go to the calling thread
			win.PostMessage(p.hwnd, pasteWMEnd, 0, 0)
		}
		select {
		case <-p.done:
		case <-time.After(pasteWindowWait):
		}
	})
}

var errPasteKeys = errors.New("helper: ctrl+v was not sent")

// pasteChord sends ctrl+v in one SendInput, as virtual keys (the layout does not matter), with the mark of remote
// input. An error means that V did not go down, so that nothing was pasted.
func pasteChord() error {
	key := func(vk uint16, flags uint32) win.KEYBD_INPUT {
		return win.KEYBD_INPUT{Type: win.INPUT_KEYBOARD, Ki: win.KEYBDINPUT{WVk: vk, DwFlags: flags, DwExtraInfo: markRemote}}
	}
	in := [4]win.KEYBD_INPUT{
		key(win.VK_LCONTROL, 0), key('V', 0), key('V', win.KEYEVENTF_KEYUP), key(win.VK_LCONTROL, win.KEYEVENTF_KEYUP),
	}
	size := int32(unsafe.Sizeof(in[0]))
	sent := win.SendInput(uint32(len(in)), unsafe.Pointer(&in[0]), size)
	if sent == uint32(len(in)) {
		return nil
	}
	if sent == 2 { // let go of what went down
		win.SendInput(1, unsafe.Pointer(&in[2]), size)
	}
	if sent >= 1 {
		win.SendInput(1, unsafe.Pointer(&in[3]), size)
	}
	// With V down the target may be pasting: its read is waited for, or it would get the old text put back under it.
	if sent >= 2 {
		return nil
	}
	return errPasteKeys
}

// pasteFormats are the ids of pasteFormatNames.
func pasteFormats() (ids []uintptr, ok bool) {
	for _, name := range pasteFormatNames {
		id, _, _ := procPasteRegisterClipboardFormat.Call(uintptr(unsafe.Pointer(syscall.StringToUTF16Ptr(name))))
		if id == 0 {
			return nil, false
		}
		ids = append(ids, id)
	}
	return ids, true
}

// pasteOwner is the window that owns the clipboard, 0 for none. It needs no open clipboard. known is false when 0 is
// an error.
func pasteOwner() (owner win.HWND, known bool) {
	h, _, err := procPasteGetClipboardOwner.Call()
	return win.HWND(h), h != 0 || callErrno(err) == 0
}

// pasteOpenNow is one try to open the clipboard for hwnd.
func pasteOpenNow(hwnd win.HWND) bool {
	r, _, _ := procPasteOpenClipboard.Call(uintptr(hwnd))
	return r != 0
}

// pasteOpen opens the clipboard for hwnd; another program may hold it for a moment.
func pasteOpen(hwnd win.HWND) bool {
	for try := 1; ; try++ {
		if pasteOpenNow(hwnd) {
			return true
		}
		if try == pasteOpenTries {
			return false
		}
		time.Sleep(pasteOpenEvery)
	}
}

func pasteAvailable(format uintptr) bool {
	r, _, _ := procPasteIsClipboardFormatAvailable.Call(format)
	return r != 0
}

// pasteLocked calls fn with the bytes of a block of global memory, all of its size.
func pasteLocked(mem win.HGLOBAL, fn func([]byte)) bool {
	size, _, _ := procPasteGlobalSize.Call(uintptr(mem))
	if size == 0 {
		return false
	}
	p := win.GlobalLock(mem)
	if p == nil {
		return false
	}
	defer win.GlobalUnlock(mem)
	fn(unsafe.Slice((*byte)(p), size))
	return true
}

// pasteGet is a copy of a format of the open clipboard.
func pasteGet(format uintptr) (data []byte, ok bool) {
	h, _, _ := procPasteGetClipboardData.Call(format)
	if h == 0 {
		return nil, false
	}
	ok = pasteLocked(win.HGLOBAL(h), func(b []byte) { data = bytes.Clone(b) })
	return data, ok
}

// pasteGetText is the text of the open clipboard up to its NUL, as it is: no pass through a Go string, which would
// change a lone surrogate. huge: its memory is over pasteMaxOld, and nothing was copied.
func pasteGetText() (text []uint16, ok, huge bool) {
	h, _, _ := procPasteGetClipboardData.Call(pasteCFUnicodeText)
	if h == 0 {
		return nil, false, false
	}
	if size, _, _ := procPasteGlobalSize.Call(h); size > pasteMaxOld {
		return nil, false, true
	}
	ok = pasteLocked(win.HGLOBAL(h), func(b []byte) {
		u := unsafe.Slice((*uint16)(unsafe.Pointer(&b[0])), len(b)/2)
		n := slices.Index(u, 0)
		if n < 0 {
			n = len(u)
		}
		text = append(make([]uint16, 0, n), u[:n]...)
	})
	return text, ok, false
}

// pasteBytes is data in global memory, as the clipboard takes it; 0 when there is none to be had.
func pasteBytes(data []byte) win.HGLOBAL {
	mem := win.GlobalAlloc(win.GMEM_MOVEABLE, uintptr(len(data)))
	if mem == 0 {
		return 0
	}
	if !pasteLocked(mem, func(b []byte) { copy(b, data) }) {
		win.GlobalFree(mem)
		return 0
	}
	return mem
}

// pasteUnicode is pasteBytes of a text with its NUL, without a copy of it left in Go memory.
func pasteUnicode(text []uint16) win.HGLOBAL {
	mem := win.GlobalAlloc(win.GMEM_MOVEABLE, uintptr(len(text)+1)*2)
	if mem == 0 {
		return 0
	}
	if !pasteLocked(mem, func(b []byte) {
		u := unsafe.Slice((*uint16)(unsafe.Pointer(&b[0])), len(text)+1)
		copy(u, text)
		u[len(text)] = 0
	}) {
		win.GlobalFree(mem)
		return 0
	}
	return mem
}

// pasteFree zeroes and frees memory that the clipboard did not take.
func pasteFree(mem win.HGLOBAL) {
	if mem == 0 {
		return
	}
	pasteLocked(mem, func(b []byte) { clear(b) })
	win.GlobalFree(mem)
}

// pasteSet gives mem to the clipboard, which owns it then; otherwise it is freed.
func pasteSet(format uintptr, mem win.HGLOBAL) bool {
	if mem == 0 {
		return false
	}
	if r, _, _ := procPasteSetClipboardData.Call(format, uintptr(mem)); r == 0 {
		pasteFree(mem)
		return false
	}
	return true
}

// pasteItem is one format with its memory, until the clipboard has it.
type pasteItem struct {
	format uintptr
	mem    win.HGLOBAL
}

// pasteMarks makes the memory of the marks.
func pasteMarks(formats []uintptr) (marks []pasteItem, ok bool) {
	ok = true
	for _, f := range formats[:pasteMarkCount] {
		m := pasteItem{f, pasteBytes(make([]byte, 4))}
		ok = ok && m.mem != 0
		marks = append(marks, m)
	}
	return marks, ok
}

// pasteGive sets every item on the open clipboard and reports whether all were taken.
func pasteGive(items []pasteItem) (ok bool) {
	ok = true
	for i := range items {
		ok = pasteSet(items[i].format, items[i].mem) && ok
		items[i].mem = 0
	}
	return ok
}

// pasteDrop frees what was not given.
func pasteDrop(items []pasteItem) {
	for i := range items {
		pasteFree(items[i].mem)
		items[i].mem = 0
	}
}
