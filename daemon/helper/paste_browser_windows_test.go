// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"encoding/json"
	"fmt"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
	"unsafe"

	"github.com/lxn/win"
	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// Paste into the real Edge and Chrome (tools/ci/paste-browsers.sh; not part of the required checks). The scene is the
// one of TestPasteOnWindows: the real runner, real boxes, real injected input, and beside them a browser with a page of
// four stripes. The page tells what happened to it in its title, which is read without a message to the browser. Every
// attempt prints one PROBE line, every browser one VERDICT line. A scene that does not come up is a PRECONDITION and no
// verdict; what happens after ctrl+v was asked for is a finding.

// pbServed chooses the expectations of the rows `plain`, `password`, `dead` and `hold`: false, a reader without a
// window is refused (the cause of the failure is shown when these rows fail that way); true, it is given the text.
//
// `dead` is not another reader: a page that cancels ctrl+v does not keep the browser from reading the clipboard, and
// nothing is entered. With pbServed the paste then succeeds as unverified and the field stays empty.
const pbServed = true

const (
	pbRepeatsEnv = "IT_SUPPORT_TEST_PASTE_REPEATS" // of `plain` and `password`
	pbRepeats    = 10
	pbControls   = 5 // of every other row
	pbHold       = 1500 * time.Millisecond

	pbFlagOff = "--disable-features=NonBlockingOsClipboardReads"
)

// pbPage has four stripes: `reset`, `plain`, `password` and `dead`, the last of which cancels ctrl+v: nothing is
// entered there, whatever the browser reads.
const pbPage = `<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>paste test</title>
<style>
html,body{margin:0;padding:0;width:100%;height:100%;overflow:hidden}
.s{position:fixed;left:0;width:100%;height:25%;box-sizing:border-box;margin:0;border:2px solid #666;font:16px sans-serif}
#reset{top:0;background:#ddd}
#plain{top:25%}
#password{top:50%;background:#eef}
#dead{top:75%;background:#fee}
</style></head><body>
<div class="s" id="reset">reset</div>
<input class="s" id="plain" type="text" autocomplete="off" spellcheck="false">
<input class="s" id="password" type="password" autocomplete="off">
<input class="s" id="dead" type="text" autocomplete="off" spellcheck="false">
<script>
const nonce = location.hash.slice(1);
const ids = ['plain', 'password', 'dead'];
const el = id => document.getElementById(id);
let seq = 0, keyV = 0, prevented = 0, pasteEvents = 0;
function tell() {
  const a = document.activeElement;
  document.title = 'itsp:' + nonce + '|' + encodeURIComponent(JSON.stringify({
    seq, focus: a && ids.includes(a.id) ? a.id : '', hasFocus: document.hasFocus(), keyV, prevented, pasteEvents,
    plain: el('plain').value, password: el('password').value, dead: el('dead').value}));
}
el('reset').addEventListener('mousedown', e => {
  e.preventDefault();
  if (document.activeElement) document.activeElement.blur();
  for (const id of ids) el(id).value = '';
  keyV = prevented = pasteEvents = 0;
  seq++;
  tell();
});
const isV = e => e.ctrlKey && e.keyCode === 86;
el('dead').addEventListener('keydown', e => { if (isV(e)) e.preventDefault(); });
document.addEventListener('keydown', e => {
  if (isV(e)) { keyV++; if (e.defaultPrevented) prevented++; }
  tell();
});
document.addEventListener('paste', () => { pasteEvents++; tell(); });
for (const type of ['keyup', 'mouseup', 'input', 'focusin', 'focusout']) document.addEventListener(type, () => tell());
window.addEventListener('focus', tell);
window.addEventListener('blur', tell);
setInterval(tell, 50);
tell();
</script></body></html>
`

var (
	procPBSuspend = windows.NewLazySystemDLL("ntdll.dll").NewProc("NtSuspendProcess")
	procPBResume  = windows.NewLazySystemDLL("ntdll.dll").NewProc("NtResumeProcess")

	// the callback is made once: its slots are never freed
	pbEnum struct {
		prefix string
		found  win.HWND
	}
	pbEnumCB = syscall.NewCallback(func(h, _ uintptr) uintptr {
		if win.IsWindowVisible(win.HWND(h)) && strings.Contains(pbTitle(win.HWND(h)), pbEnum.prefix) {
			pbEnum.found = win.HWND(h)
			return 0
		}
		return 1
	})
)

func pbTitle(h win.HWND) string {
	var buf [4200]uint16
	procFocusGetWindowTextW.Call(uintptr(h), uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)))
	return windows.UTF16ToString(buf[:])
}

func pbClass(h win.HWND) string {
	var buf [128]uint16
	win.GetClassName(h, &buf[0], len(buf))
	return windows.UTF16ToString(buf[:])
}

// pbDescribe names a window in a message about a scene that failed.
func pbDescribe(h win.HWND) string {
	if h == 0 {
		return "no window"
	}
	var pid uint32
	win.GetWindowThreadProcessId(h, &pid)
	return fmt.Sprintf("%#x class %q pid %d title %+.40q", h, pbClass(h), pid, pbTitle(h))
}

// ---- the browser ----

// pbBrowserPath is where exe is, "" when it is not installed.
func pbBrowserPath(exe string) string {
	for _, root := range []registry.Key{registry.LOCAL_MACHINE, registry.CURRENT_USER} {
		k, err := registry.OpenKey(root, `SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\`+exe, registry.QUERY_VALUE)
		if err != nil {
			continue
		}
		path, _, err := k.GetStringValue("")
		k.Close()
		path = strings.Trim(path, `"`)
		if err == nil && pbIsFile(path) {
			return path
		}
	}
	rest := map[string]string{"msedge.exe": `Microsoft\Edge\Application`, "chrome.exe": `Google\Chrome\Application`}[exe]
	for _, env := range []string{"ProgramFiles", "ProgramFiles(x86)", "LocalAppData"} {
		if base := os.Getenv(env); base != "" {
			if path := filepath.Join(base, rest, exe); pbIsFile(path) {
				return path
			}
		}
	}
	return ""
}

func pbIsFile(path string) bool {
	info, err := os.Stat(path)
	return err == nil && !info.IsDir()
}

func pbVersion(path string) string {
	var zero windows.Handle
	size, err := windows.GetFileVersionInfoSize(path, &zero)
	if err != nil || size == 0 {
		return "unknown"
	}
	block := make([]byte, size)
	if err := windows.GetFileVersionInfo(path, 0, size, unsafe.Pointer(&block[0])); err != nil {
		return "unknown"
	}
	var info *windows.VS_FIXEDFILEINFO
	var n uint32
	if err := windows.VerQueryValue(unsafe.Pointer(&block[0]), `\`, unsafe.Pointer(&info), &n); err != nil || info == nil {
		return "unknown"
	}
	return fmt.Sprintf("%d.%d.%d.%d", info.FileVersionMS>>16, info.FileVersionMS&0xffff,
		info.FileVersionLS>>16, info.FileVersionLS&0xffff)
}

// pbBrowser is one start of a browser: its window, and the process of that window.
type pbBrowser struct {
	name, version string
	cmd           *exec.Cmd
	waited        chan struct{}
	h             win.HWND
	pid           uint32
	proc          windows.Handle // of the window's process: to suspend it and to end it
	profile       string
	ended         bool
}

// pbState is what the page says in its title.
type pbState struct {
	Seq         int    `json:"seq"`
	Focus       string `json:"focus"`
	HasFocus    bool   `json:"hasFocus"`
	KeyV        int    `json:"keyV"`
	Prevented   int    `json:"prevented"`
	PasteEvents int    `json:"pasteEvents"`
	Plain       string `json:"plain"`
	Password    string `json:"password"`
	Dead        string `json:"dead"`

	nonce string
}

func (s pbState) field(name string) string {
	return map[string]string{"plain": s.Plain, "password": s.Password, "dead": s.Dead}[name]
}

func (b *pbBrowser) state() (s pbState, ok bool) {
	_, rest, ok := strings.Cut(pbTitle(b.h), "itsp:")
	if !ok {
		return s, false
	}
	nonce, rest, ok := strings.Cut(rest, "|")
	if !ok {
		return s, false
	}
	token, _, _ := strings.Cut(rest, " ") // the browser may add its name behind the title
	text, err := url.PathUnescape(token)
	if err != nil || json.Unmarshal([]byte(text), &s) != nil {
		return s, false
	}
	s.nonce = nonce
	return s, true
}

// wait polls the title until cond holds.
func (b *pbBrowser) wait(d time.Duration, cond func(pbState) bool) (last pbState, ok bool) {
	ok = waitFor(d, func() bool {
		s, read := b.state()
		if read {
			last = s
		}
		return read && cond(s)
	})
	return last, ok
}

func pbFindWindow(nonce string, d time.Duration) (h win.HWND) {
	pbEnum.prefix, pbEnum.found = "itsp:"+nonce, 0
	waitFor(d, func() bool {
		_ = windows.EnumWindows(pbEnumCB, nil) // an error also when the callback stopped it
		return pbEnum.found != 0
	})
	return pbEnum.found
}

// pbStart starts the browser with a fresh profile on the page and places its window beside the boxes. flags are added.
func (r *pbRun) pbStart(t *testing.T, name, path, version string, flags ...string) *pbBrowser {
	t.Helper()
	dir := t.TempDir()
	page := filepath.Join(dir, "page.html")
	if err := os.WriteFile(page, []byte(pbPage), 0o600); err != nil {
		t.Fatalf("PRECONDITION: %v", err)
	}
	var b *pbBrowser
	for _, how := range []string{"--app", "--new-window"} {
		r.starts++
		nonce := fmt.Sprintf("%x-%d", time.Now().UnixNano(), r.starts)
		address := "file:///" + filepath.ToSlash(page) + "#" + nonce
		// not t.TempDir: a file that stays locked would fail the test
		profile, err := os.MkdirTemp("", "itsp-profile-*")
		if err != nil {
			t.Fatalf("PRECONDITION: %v", err)
		}
		args := append([]string{"--user-data-dir=" + profile, "--no-first-run", "--no-default-browser-check",
			"--disable-background-mode", "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding"}, flags...)
		if how == "--app" {
			args = append(args, "--app="+address)
		} else {
			args = append(args, "--new-window", address)
		}
		b = &pbBrowser{name: name, version: version, cmd: exec.Command(path, args...), waited: make(chan struct{}), profile: profile}
		if err := b.cmd.Start(); err != nil {
			t.Fatalf("PRECONDITION: %s does not start: %v", name, err)
		}
		go func(b *pbBrowser) { _ = b.cmd.Wait(); close(b.waited) }(b)
		started := b
		t.Cleanup(func() { started.end(t) })
		if b.h = pbFindWindow(nonce, 60*time.Second); b.h != 0 {
			t.Logf("%s %s started with %s %s", name, version, how, strings.Join(flags, " "))
			break
		}
		t.Logf("%s: no window with %s within 60 s; in front: %s", name, how, pbDescribe(win.GetForegroundWindow()))
		b.end(t)
	}
	if b.h == 0 {
		t.Fatalf("PRECONDITION: %s shows no window with the page", name)
	}
	win.GetWindowThreadProcessId(b.h, &b.pid)
	proc, err := windows.OpenProcess(windows.PROCESS_SUSPEND_RESUME|windows.PROCESS_TERMINATE|windows.SYNCHRONIZE, false, b.pid)
	if err != nil {
		t.Fatalf("PRECONDITION: the process %d of the window of %s: %v", b.pid, name, err)
	}
	b.proc = proc
	t.Logf("%s: window class %q pid %d (started pid %d)", name, pbClass(b.h), b.pid, b.cmd.Process.Pid)
	r.place(t, b)
	if _, ok := b.wait(15*time.Second, func(s pbState) bool { return s.Seq == 0 }); !ok {
		t.Fatalf("PRECONDITION: the page of %s says nothing: %s", name, pbDescribe(b.h))
	}
	time.Sleep(2 * time.Second) // what a fresh browser still does to its window
	area := b.area()
	t.Logf("%s: window %+v, page area %+v, page window classes %d", name, rectOfWindow(b.h), area,
		len(focusDescendants(b.h, "Chrome_RenderWidgetHostHWND")))
	return b
}

// place puts the browser's window to the right of the boxes and clear of the indicator.
func (r *pbRun) place(t *testing.T, b *pbBrowser) {
	t.Helper()
	var indicator pxRect
	done := make(chan struct{})
	r.s.ui.root.Synchronize(func() {
		if mw := helperWins.ind; mw != nil {
			indicator = rectOfWindow(mw.Handle())
		}
		close(done)
	})
	<-done
	work, _ := trayWorkArea()
	want := pxRect{rectOfWindow(r.s.boxes.h).R + 8, work.T + 8, work.R - 4, work.B - 8}
	if indicator.R > want.L && indicator.L < want.R && indicator.B > want.T && indicator.T < want.B {
		if indicator.T-work.T < work.B-indicator.B {
			want.T = indicator.B + 8
		} else {
			want.B = indicator.T - 8
		}
	}
	procFocusShowWindowAsync.Call(uintptr(b.h), win.SW_SHOWNORMAL)
	time.Sleep(500 * time.Millisecond)
	win.SetWindowPos(b.h, win.HWND_TOP, int32(want.L), int32(want.T), int32(want.R-want.L), int32(want.B-want.T), 0)
	t.Logf("screen work area %+v, boxes %+v, indicator %+v, browser wanted at %+v", work, rectOfWindow(r.s.boxes.h), indicator, want)
}

// area is the part of the screen that shows the page.
func (b *pbBrowser) area() pxRect {
	for _, c := range focusDescendants(b.h, "Chrome_RenderWidgetHostHWND") {
		if r := rectOfWindow(c); r.R-r.L > 100 && r.B-r.T > 100 {
			return r
		}
	}
	var r win.RECT
	win.GetClientRect(b.h, &r)
	var origin win.POINT
	win.ClientToScreen(b.h, &origin)
	return pxRect{int(origin.X), int(origin.Y), int(origin.X + r.Right), int(origin.Y + r.Bottom)}
}

// click clicks into the middle of a stripe, 0 to 3, as the person.
func (b *pbBrowser) click(t *testing.T, stripe int) {
	t.Helper()
	a := b.area()
	x, y := (a.L+a.R)/2, a.T+(a.B-a.T)*(2*stripe+1)/8
	win.SetCursorPos(int32(x), int32(y))
	if under := focusRootAt(x, y); under != b.h {
		t.Fatalf("PRECONDITION: at stripe %d of %s is %s, not the browser's window", stripe, b.name, pbDescribe(under))
	}
	ptClick(t)
}

// reset empties the page's fields and counters.
func (b *pbBrowser) reset(t *testing.T) {
	t.Helper()
	before, ok := b.state()
	if !ok {
		t.Fatalf("PRECONDITION: the page of %s says nothing: %s", b.name, pbDescribe(b.h))
	}
	b.click(t, 0)
	if s, ok := b.wait(5*time.Second, func(s pbState) bool {
		return s.Seq == before.Seq+1 && s.Plain == "" && s.Password == "" && s.Dead == "" && s.Focus == ""
	}); !ok {
		t.Fatalf("PRECONDITION: the click on reset does not reach the page of %s: %+v, in front: %s", b.name, s,
			pbDescribe(win.GetForegroundWindow()))
	}
}

// focus clicks into a field of the page and wants the keyboard there.
func (b *pbBrowser) focus(t *testing.T, field string) {
	t.Helper()
	b.click(t, map[string]int{"plain": 1, "password": 2, "dead": 3}[field])
	if s, ok := b.wait(5*time.Second, func(s pbState) bool {
		return s.Focus == field && s.HasFocus && win.GetForegroundWindow() == b.h
	}); !ok {
		t.Fatalf("PRECONDITION: the %s field of %s does not get the keyboard: %+v, in front: %s", field, b.name, s,
			pbDescribe(win.GetForegroundWindow()))
	}
}

// end closes the browser and ends what does not close: only the process of the window with our nonce and the one that
// was started here. The profile is removed as far as it can be.
func (b *pbBrowser) end(t *testing.T) {
	if b.ended {
		return
	}
	b.ended = true
	if b.h != 0 {
		win.PostMessage(b.h, win.WM_CLOSE, 0, 0)
	}
	if b.proc != 0 {
		if s, _ := windows.WaitForSingleObject(b.proc, 10000); s != windows.WAIT_OBJECT_0 {
			t.Logf("%s: the window's process does not end by itself, it is ended", b.name)
			_ = windows.TerminateProcess(b.proc, 1)
			_, _ = windows.WaitForSingleObject(b.proc, 10000)
		}
		_ = windows.CloseHandle(b.proc)
		b.proc = 0
	}
	select {
	case <-b.waited:
	case <-time.After(time.Second):
		_ = b.cmd.Process.Kill()
		select {
		case <-b.waited:
		case <-time.After(10 * time.Second):
			t.Logf("%s: the started process does not end", b.name)
		}
	}
	for range 10 {
		if os.RemoveAll(b.profile) == nil {
			break
		}
		time.Sleep(300 * time.Millisecond)
	}
}

// ---- one paste, watched ----

// pbSeen is a change of `asked` of the paste, or its read, by the poll.
type pbSeen struct {
	what string
	at   time.Time
}

type pbWatch struct {
	stop, done chan struct{}
	serving    time.Time
	seen       []pbSeen
}

// pbWatchPaste looks every millisecond at the paste that is about to begin: when it starts to serve, who it refuses and
// when it is read. It only reads.
func pbWatchPaste() *pbWatch {
	w := &pbWatch{stop: make(chan struct{}), done: make(chan struct{})}
	old := map[any]bool{}
	pasteWindows.Range(func(_, v any) bool { old[v] = true; return true })
	go func() {
		defer close(w.done)
		var p *winPaste
		var last int32
		read := false
		for {
			if p == nil {
				pasteWindows.Range(func(_, v any) bool {
					if !old[v] {
						p = v.(*winPaste)
					}
					return p == nil
				})
			}
			if p != nil {
				now := time.Now()
				if w.serving.IsZero() && p.serving.Load() {
					w.serving = now
				}
				if a := p.asked.Load(); a != last {
					last = a
					w.seen = append(w.seen, pbSeen{map[int32]string{pasteAskedOther: "other", pasteAskedUnknown: "unknown"}[a], now})
				}
				if !read && signalled(p.read) {
					read = true
					w.seen = append(w.seen, pbSeen{"read", now})
				}
			}
			select {
			case <-w.stop:
				return
			case <-time.After(time.Millisecond):
			}
		}
	}()
	return w
}

func (w *pbWatch) end() {
	close(w.stop)
	<-w.done
}

func (w *pbWatch) since(from time.Time, what ...string) string {
	for _, s := range w.seen {
		for _, want := range what {
			if s.what == want && !from.IsZero() {
				return strconv.FormatInt(s.at.Sub(from).Milliseconds(), 10)
			}
		}
	}
	return "-"
}

// ---- the rows ----

// pbAttempt is one paste and what came of it.
type pbAttempt struct {
	row, box               string
	err, asked, reader     string
	clipboard              string
	keyV, prevented        int
	pasteEvents            int
	field                  string // empty, text, old, other
	watch                  *pbWatch
	polledUnknown          bool
	heldFor                time.Duration // `hold`: how long the browser was suspended
	askedHeld              bool          // `hold`: somebody without a window asked, or somebody read, while it was
	afterResume            string
	page                   bool // keyV, prevented and pasteEvents are of the page
	unexpectedFieldContent string
}

type pbRun struct {
	s       *ptScene
	repeats int
	starts  int
	got     map[string]map[string][]pbAttempt // browser ("none": before any) -> row
}

func pbKind(text string) string {
	switch text {
	case "":
		return "empty"
	case ptTyped:
		return "text"
	case ptOld:
		return "old"
	}
	return "other"
}

func pbDash(s string) string {
	if s == "" {
		return "-"
	}
	return s
}

// send pastes and watches. held runs right after the paste was sent.
func (r *pbRun) send(t *testing.T, a *pbAttempt, held func()) {
	t.Helper()
	a.watch = pbWatchPaste()
	defer a.watch.end()
	req, mark := r.s.send(t, ptTyped)
	if held != nil {
		held()
	}
	m := r.s.pipe.await(t, mark, "paste_result", 20*time.Second)
	if m["req"] != req {
		t.Fatalf("DEFECT: paste_result %v, want req %s", m, req)
	}
	a.err, _ = m["error"].(string)
	a.asked, _ = m["asked"].(string)
	a.clipboard, _ = m["clipboard"].(string)
	a.reader, _ = m["reader"].(string)
}

func (r *pbRun) record(t *testing.T, browser, version string, n int, a pbAttempt) {
	var polled []string
	for _, s := range a.watch.seen {
		polled = append(polled, s.what+"@"+pbWatchOffset(a.watch.serving, s.at))
		a.polledUnknown = a.polledUnknown || s.what == "unknown"
	}
	counters := [3]string{"-", "-", "-"}
	if a.keyV >= 0 {
		counters[0] = strconv.Itoa(a.keyV)
	}
	if a.page {
		counters[1], counters[2] = strconv.Itoa(a.prevented), strconv.Itoa(a.pasteEvents)
	}
	line := fmt.Sprintf("PROBE browser=%s version=%s row=%s n=%d error=%s asked=%s asked_after_ms=%s clipboard=%s keyV=%s prevented=%s pasteEvents=%s field=%s box=%s polled=%s",
		browser, version, a.row, n, pbDash(a.err), pbDash(a.asked), a.watch.since(a.watch.serving, "unknown", "other"),
		pbDash(a.clipboard), counters[0], counters[1], counters[2], a.field, a.box, pbDash(strings.Join(polled, ",")))
	if a.reader != "" {
		line += " reader=" + strconv.QuoteToASCII(a.reader)
	}
	if a.heldFor > 0 {
		held := "no"
		if a.askedHeld {
			held = "yes"
		}
		line += fmt.Sprintf(" held_ms=%d asked_while_held=%s asked_after_resume_ms=%s", a.heldFor.Milliseconds(), held, a.afterResume)
	}
	if a.unexpectedFieldContent != "" {
		line += " content=" + a.unexpectedFieldContent
	}
	t.Log(line)
	if r.got[browser] == nil {
		r.got[browser] = map[string][]pbAttempt{}
	}
	r.got[browser][a.row] = append(r.got[browser][a.row], a)
}

func pbWatchOffset(serving, at time.Time) string {
	if serving.IsZero() {
		return "?"
	}
	return strconv.FormatInt(at.Sub(serving).Milliseconds(), 10)
}

// own is a paste into a box of the test's own: `never` does not read, `nowindow` reads without a window. page, when
// there is a browser open behind, is emptied first and looked at after.
func (r *pbRun) own(t *testing.T, row, box string, page *pbBrowser) {
	t.Helper()
	browser, version := "none", "-"
	if page != nil {
		browser, version = page.name, page.version
	}
	for n := 1; n <= pbControls; n++ {
		if page != nil {
			page.reset(t)
		}
		r.s.reset(t)
		r.s.focus(t, box)
		mark := r.s.boxes.mark()
		a := pbAttempt{row: row, box: box}
		r.send(t, &a, nil)
		if _, ok := r.s.boxes.waitLine(mark, "v "+box, time.Second); ok {
			a.keyV = 1
		}
		time.Sleep(500 * time.Millisecond)
		text := r.s.read(t, box)
		a.field = pbKind(text)
		if page != nil {
			s, ok := page.state()
			if !ok || s.Plain+s.Password+s.Dead != "" || s.KeyV != 0 {
				a.unexpectedFieldContent = fmt.Sprintf("the_page_behind_was_reached:%v", ok)
				a.field = "other"
			}
		}
		r.record(t, browser, version, n, a)
	}
}

// attempt is a paste into a field of the page.
func (r *pbRun) attempt(t *testing.T, b *pbBrowser, row, field string, n int) {
	t.Helper()
	r.s.setText(t, "set", ptOld)
	b.reset(t)
	b.focus(t, field)
	a := pbAttempt{row: row, box: field, page: true}
	var held func()
	var resumedAt time.Time
	var suspendedAt time.Time
	resume := func() {}
	if row == "hold" {
		if status, _, _ := procPBSuspend.Call(uintptr(b.proc)); status != 0 {
			t.Fatalf("PRECONDITION: %s cannot be suspended: status %#x", b.name, status)
		}
		suspendedAt = time.Now()
		resumed := false
		resume = func() {
			if !resumed {
				resumed = true
				resumedAt = time.Now()
				procPBResume.Call(uintptr(b.proc))
			}
		}
		defer resume()
		held = func() {
			time.Sleep(pbHold)
			resume()
		}
	}
	r.send(t, &a, held)
	// the helper's clipboard=restored is its own word: the old text and its marks are looked at here
	wantClipboard(t, fmt.Sprintf("%s row %s n=%d", b.name, row, n), ptOld, true)
	if row == "hold" {
		a.heldFor = resumedAt.Sub(suspendedAt)
		for _, s := range a.watch.seen {
			if s.at.Before(resumedAt) && s.what != "other" {
				a.askedHeld = true
			}
		}
		a.afterResume = a.watch.since(resumedAt, "unknown", "read", "other")
	}
	if a.err == "" {
		b.wait(3*time.Second, func(s pbState) bool { return s.field(field) == ptTyped })
	} else {
		time.Sleep(500 * time.Millisecond)
	}
	s, ok := b.state()
	if !ok {
		t.Errorf("PRECONDITION: the page of %s says nothing after the paste: %s", b.name, pbDescribe(b.h))
	}
	a.keyV, a.prevented, a.pasteEvents, a.field = s.KeyV, s.Prevented, s.PasteEvents, pbKind(s.field(field))
	if !ok {
		a.field = "other"
	} else if a.field == "other" {
		a.unexpectedFieldContent = strconv.QuoteToASCII(s.field(field))
	}
	r.record(t, b.name, b.version, n, a)
}

// person is an ordinary ctrl+v by injected keys: without it the scene cannot paste at all.
func (r *pbRun) person(t *testing.T, b *pbBrowser) {
	t.Helper()
	for _, field := range []string{"plain", "password"} {
		r.s.setText(t, "set", ptTyped)
		b.reset(t)
		b.focus(t, field)
		ptPersonKey(t, win.VK_CONTROL, true)
		ptPersonKey(t, 'V', true)
		ptPersonKey(t, 'V', false)
		ptPersonKey(t, win.VK_CONTROL, false)
		s, ok := b.wait(5*time.Second, func(s pbState) bool { return s.field(field) == ptTyped })
		t.Logf("PROBE browser=%s version=%s row=person n=1 error=- asked=- asked_after_ms=- clipboard=- keyV=%d prevented=%d pasteEvents=%d field=%s box=%s",
			b.name, b.version, s.KeyV, s.Prevented, s.PasteEvents, pbKind(s.field(field)), field)
		if !ok {
			t.Fatalf("PRECONDITION: an ordinary ctrl+v does not paste into the %s field of %s: %+v", field, b.name, s)
		}
	}
}

// ---- the verdict ----

// pbWanted reports whether an attempt went as the table of its row says.
func pbWanted(a pbAttempt) bool {
	refused := a.err == "not_read" && a.field == "empty"
	served := a.err == "" && a.clipboard == "restored" && a.field == "text"
	verified := a.reader == ""
	listed := verified || a.reader == link.PasteReaderUnverified
	unknown := a.asked == "unknown"
	quiet := !unknown && !a.polledUnknown // `other` is logged, not judged
	switch a.row {
	case "own_never_before", "own_never_behind":
		return refused && quiet
	case "own_nowindow":
		return refused && unknown
	case "plain", "password":
		if pbServed {
			return served && listed
		}
		return refused && unknown && a.keyV == 1
	case "dead":
		cancelled := a.keyV == 1 && a.prevented == 1
		if pbServed { // handed over, and not in the field
			return a.err == "" && a.clipboard == "restored" && a.field == "empty" &&
				a.reader == link.PasteReaderUnverified && cancelled
		}
		return refused && unknown && cancelled
	case "hold":
		if pbServed {
			return served && listed && !a.askedHeld
		}
		return refused && unknown && !a.askedHeld
	case "flag_off":
		return served && verified
	}
	return false
}

// verdict prints what the rows of a browser show. With pbServed it fails the test for either browser; without it, the
// one-off look for the cause, Edge alone decides.
func (r *pbRun) verdict(t *testing.T, name string) {
	rows := []struct {
		row  string
		from string
		want int
	}{
		{"plain", name, r.repeats}, {"password", name, r.repeats}, {"dead", name, pbControls},
		{"own_never_before", "none", pbControls}, {"own_nowindow", "none", pbControls},
		{"own_never_behind", name, pbControls}, {"hold", name, pbControls}, {"flag_off", name, 2 * pbControls},
	}
	var counts []string
	complete, allButFlagOff, otherReader, pasted, pastes := true, true, false, 0, 0
	for _, row := range rows {
		got := r.got[row.from][row.row]
		ok := 0
		for _, a := range got {
			if pbWanted(a) {
				ok++
			}
			switch a.row {
			case "own_never_before", "own_never_behind":
				otherReader = otherReader || a.asked == "unknown" || a.polledUnknown
			case "hold":
				otherReader = otherReader || a.askedHeld
			case "plain", "password":
				pastes++
				if a.err == "" && a.field == "text" {
					pasted++
				}
			}
		}
		counts = append(counts, fmt.Sprintf("%s=%d/%d", row.row, ok, len(got)))
		complete = complete && len(got) == row.want
		if row.row != "flag_off" {
			allButFlagOff = allButFlagOff && ok == row.want
		}
	}
	var cause string
	switch {
	case !complete:
		cause = "no_verdict"
	case otherReader:
		cause = "other_reader"
	case !pbServed && pasted == pastes:
		cause = "not_reproduced"
	case allButFlagOff && pbServed:
		cause = "served"
	case allButFlagOff:
		cause = "shown"
	default:
		cause = "mixed"
	}
	t.Logf("VERDICT browser=%s cause=%s served_expected=%v %s", name, cause, pbServed, strings.Join(counts, " "))
	good := "shown"
	if pbServed {
		good = "served"
	}
	if (pbServed || name == "edge") && cause != good && cause != "no_verdict" {
		t.Errorf("DEFECT: the verdict for %s is %s, want %s", name, cause, good)
	}
}

// programs starts the boxes and the other program anew: a program of the test lives 12 minutes.
func (r *pbRun) programs(t *testing.T) {
	t.Helper()
	r.s.other = startPasteProgram(t, "other")
	r.s.boxes = startPasteProgram(t, "boxes")
	r.s.box = ptBoxesOf(t, r.s.boxes)
}

func (r *pbRun) browser(t *testing.T, name, exe string) {
	defer r.verdict(t, name) // also after a scene that failed
	path := pbBrowserPath(exe)
	if path == "" {
		t.Fatalf("PRECONDITION: %s is not installed", name)
	}
	version := pbVersion(path)
	t.Logf("%s version %s", name, version)
	r.programs(t)

	b := r.pbStart(t, name, path, version)
	r.person(t, b)
	for _, field := range []string{"plain", "password"} {
		for n := 1; n <= r.repeats; n++ {
			r.attempt(t, b, field, field, n)
		}
	}
	for n := 1; n <= pbControls; n++ {
		r.attempt(t, b, "dead", "dead", n)
	}
	r.own(t, "own_never_behind", "never", b)
	for n := 1; n <= pbControls; n++ {
		r.attempt(t, b, "hold", "plain", n)
	}
	r.person(t, b)
	b.end(t)

	off := r.pbStart(t, name, path, version, pbFlagOff)
	r.person(t, off)
	n := 0
	for _, field := range []string{"plain", "password"} {
		for range pbControls {
			n++
			r.attempt(t, off, "flag_off", field, n)
		}
	}
	r.person(t, off)
	off.end(t)
}

func TestPasteIntoBrowsers(t *testing.T) {
	useLocale(t, LocaleEN)
	ui, err := getUIThread()
	if err != nil {
		t.Fatalf("PRECONDITION: no window thread: %v", err)
	}
	cursor := cursorNow()
	t.Cleanup(func() { win.SetCursorPos(cursor.X, cursor.Y) })
	win.SetCursorPos(10, 10)
	before := cursorNow()
	ptMouse(t, 25, 25, win.MOUSEEVENTF_MOVE)
	if !waitFor(2*time.Second, func() bool { return cursorNow() != before }) {
		t.Fatal("PRECONDITION: no injected input: nothing here can be proved")
	}
	r := &pbRun{s: &ptScene{ui: ui}, repeats: pbRepeats, got: map[string]map[string][]pbAttempt{}}
	if v := os.Getenv(pbRepeatsEnv); v != "" {
		if r.repeats, err = strconv.Atoi(v); err != nil || r.repeats < 1 {
			t.Fatalf("PRECONDITION: %s=%q", pbRepeatsEnv, v)
		}
	}
	r.s.connect(t)

	t.Run("before any browser", func(t *testing.T) {
		r.programs(t)
		r.own(t, "own_never_before", "never", nil)
		r.own(t, "own_nowindow", "nowindow", nil)
	})
	t.Run("edge", func(t *testing.T) { r.browser(t, "edge", "msedge.exe") })
	t.Run("chrome", func(t *testing.T) { r.browser(t, "chrome", "chrome.exe") })
}
