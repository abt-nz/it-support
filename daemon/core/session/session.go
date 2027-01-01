// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package session is the daemon's support-session state machine (PROTOCOL.md
// §A, service side of §E). It is the one place that enforces the
// PC user's safeguards, and every one of them fails closed:
//
//   - consent: `ask` is the default mode (a missing or unknown mode asks).
//     Only an explicit consent_result "granted" grants; "timeout", our own
//     timer, a lost helper, an Abort, or ANY other value refuses the session.
//     A prompt goes only to a signed-in, unlocked user (consent.go).
//   - indicator: after consent the helper must confirm the on-screen
//     indicator (operator name + Abort) with `indicator_state {shown:true}`
//     within IndicatorTimeout. Until it does, the relay gets no `res ok`, no
//     tile, no cursor, and no input/exec/file/clipboard request is served.
//     A helper that dies mid-session is respawned; the indicator must be
//     confirmed again within RespawnTimeout or the session ends.
//   - Abort on the PC ends the session at once, for every connected operator
//     (session_ended client_abort).
//   - parallel sessions (feature "multi_session", TargetLauncher only): up to MaxSessions sessions at once, one per
//     Windows session, each with its own helper, consent, indicator, stream (tiles carry the session's stream
//     number), jobs and uploads. A plain launcher keeps one session.
//   - several operators (feature "multi_operator"): per session, up to
//     MaxOperators participants. A joiner is asked like the opener (`ask`
//     mode: the same consent dialog, marked as a join and listing who is
//     already connected), one prompt at a time; the indicator names every
//     connected operator and is re-confirmed with the full list BEFORE the
//     join is answered ok.
//   - the PC's own consent policy (SetConsentPolicy; consent.go): while it is on, a `no_prompt` request is asked like
//     an `ask` one, and a session or participant the PC user did not allow is refused or ended.
//   - logon screen (feature "logon_screen", ConsoleLauncher only; follow.go): a `logon:true` start opens the console's
//     logon or lock screen of a PC with nobody at it as a no_prompt session, FOLLOWS the console (a user signing
//     in, another session taking the console, a logoff: the helper goes there) and reports where it is
//     (session_target, res.screen); Ctrl+Alt+Del ({k:"sas"} in input) is stripped and sent by the service itself.
//   - the picture (stream.go): each session has its own queue and sender; the helper captures the next frame only
//     when the one before has left the PC, and a frame that waited too long gives way to a current full picture.
//   - AI actions (feature "ai_actions"; actions.go): the indicator also shows what the AI operators are doing;
//     those rows are optional and never refuse or delay a request.
//   - no screen image (screenerror.go): the helper's screen_error goes to the relay as a code, a step and a Windows
//     error number; the PC's own log gets the context and, at the end, the tile counters.
//   - a user logoff, a console switch, the service stopping, or the tunnel
//     dropping ends the session; nothing keeps running without the relay
//     (which owns the forced journal and recording).
package session

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode"

	"github.com/abt-nz/it-support/daemon/core/ipc"
	"github.com/abt-nz/it-support/daemon/core/ops"
	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// Uplink is what the manager needs from the relay tunnel (*link.Link).
type Uplink interface {
	Send(v any) error
	// SendBinary writes one §B frame; a SCREEN_TILE may block on the
	// flow-control window (at most 4 unacked frames).
	SendBinary(frame []byte) error
	ResetScreenWindow()
}

// Helper is one launched helper process with its PID-verified pipe.
type Helper interface {
	PID() int
	// OSSession is the Windows session id the helper runs in.
	OSSession() uint32
	Send(v any) error
	Recv() (ipc.Frame, error)
	// Close closes the pipe and terminates the helper process.
	Close() error
}

// Launcher starts helpers in the active console session.
type Launcher interface {
	// UserPresent reports whether a user is logged on to the active session
	// (ask mode needs somebody to answer the consent prompt).
	UserPresent() bool
	// Launch starts `<exe> --helper --pipe <name>` for sessionID and
	// returns its pipe once the launched PID (and only it) has connected.
	Launch(ctx context.Context, sessionID string) (Helper, error)
}

// TargetLauncher is a Launcher that can start the helper in a chosen Windows session (multi-user PCs, feature
// "target_user"; PROTOCOL.md "Target user"). Only the installed Windows service implements it: the quick launcher
// and the headless build are plain Launchers, so a session_start target is refused there.
type TargetLauncher interface {
	Launcher
	// Users lists the Windows sessions with a user (active or disconnected).
	Users() []winusers.User
	// DefaultSession is the session an untargeted start lands in (the console session if active, else the first
	// active one); ok is false when there is none.
	DefaultSession() (uint32, bool)
	// LaunchIn is Launch pinned to the Windows session win. A session that is gone gives ErrNoUser.
	LaunchIn(ctx context.Context, sessionID string, win uint32) (Helper, error)
}

// ConsoleLauncher is a TargetLauncher that also knows the physical console's Windows session: the one that shows
// the logon screen when nobody is signed in. Only the installed Windows service implements it; it is what the hello
// feature "logon_screen" stands for (PROTOCOL.md "Logon screen"): `logon:true` starts, `session_target`, following
// the console, `res.screen`.
type ConsoleLauncher interface {
	TargetLauncher
	// ConsoleSession is the console's Windows session id (WTSGetActiveConsoleSessionId); ok is false while there
	// is none (0xFFFFFFFF during a logoff / switch-user transition) or the session is not there yet.
	ConsoleSession() (uint32, bool)
}

// DesktopReporter is implemented by a Helper that follows the input desktop itself and reports each change
// (H→S `desktop`): a lock or unlock of its Windows session needs no respawn then.
type DesktopReporter interface {
	ReportsDesktop() bool
}

type pinKey struct{}

// WithPin marks ctx for TargetLauncher.LaunchIn: the launch is for a session pinned to the user sid ("" = pinned to
// a Windows session where nobody was logged on). A launcher must then check that the Windows session still holds
// exactly that user (winusers.CheckPin) before it starts anything, and fail the launch otherwise.
func WithPin(ctx context.Context, sid string) context.Context {
	return context.WithValue(ctx, pinKey{}, sid)
}

// PinFrom reports the pin WithPin put in ctx.
func PinFrom(ctx context.Context) (sid string, pinned bool) {
	sid, pinned = ctx.Value(pinKey{}).(string)
	return sid, pinned
}

// ErrNoUser is returned by Launch when there is no session to launch into.
var ErrNoUser = errors.New("no_user")

// Timeouts are the manager's waits; DefaultTimeouts is the contract.
type Timeouts struct {
	Hello        time.Duration // helper hello after launch
	Indicator    time.Duration // indicator_state after indicator_show
	Respawn      time.Duration // respawned helper: launch + hello + indicator confirmed
	ConsentGrace time.Duration // added to consent timeout_s (the helper times out first)
	Clip         time.Duration
	Screenshot   time.Duration
	Place        time.Duration // indicator_place_result after indicator_place; 0 = the default
	Paste        time.Duration // paste_result after paste; 0 = the default
	EOFIdle      time.Duration // a tile run that stops without end-of-frame gets it after this
	KeyWait      time.Duration // how long to wait for the full picture that was asked for before asking again
	FrameMaxWait time.Duration // a frame whose sending has not begun by then is dropped; 0 = the default

	// A session that follows the console (logon:true): the console-id poll and the longest wait for a console
	// session after a logoff / disconnect. 0 = the defaults below.
	FollowPoll time.Duration
	FollowWait time.Duration
}

// DefaultTimeouts per §A/§E (indicator rule: 10 s, a margin over the helper's 5 s show timeout).
var DefaultTimeouts = Timeouts{
	Hello:        10 * time.Second,
	Indicator:    10 * time.Second, // the helper shows in 5 s, at most 8 s while its window is held by the person
	Respawn:      20 * time.Second, // process launch + pipe accept + hello (<=10 s) + indicator (10 s)
	ConsentGrace: 5 * time.Second,
	Clip:         10 * time.Second,
	Screenshot:   25 * time.Second,
	Place:        3 * time.Second,
	Paste:        12 * time.Second, // the helper needs at most about 11 s; with the 2 s lock under the relay's 15 s
	EOFIdle:      100 * time.Millisecond,
	KeyWait:      3 * time.Second,
	FrameMaxWait: 3 * time.Second,
	FollowPoll:   2 * time.Second,
	FollowWait:   30 * time.Second,
}

func (t Timeouts) placeWait() time.Duration {
	if t.Place <= 0 {
		return DefaultTimeouts.Place
	}
	return t.Place
}

func (t Timeouts) pasteWait() time.Duration {
	if t.Paste <= 0 {
		return DefaultTimeouts.Paste
	}
	return t.Paste
}

func (t Timeouts) followPoll() time.Duration {
	if t.FollowPoll <= 0 {
		return DefaultTimeouts.FollowPoll
	}
	return t.FollowPoll
}

func (t Timeouts) followWait() time.Duration {
	if t.FollowWait <= 0 {
		return DefaultTimeouts.FollowWait
	}
	return t.FollowWait
}

func (t Timeouts) frameMaxWait() time.Duration {
	if t.FrameMaxWait <= 0 {
		return DefaultTimeouts.FrameMaxWait
	}
	return t.FrameMaxWait
}

// keyWait is how long the request number tries (0 = the first) waits for its full picture: KeyWait, doubled each
// time, at most five times KeyWait (3, 6, 12, then every 15 s).
func (t Timeouts) keyWait(tries int) time.Duration {
	base := t.KeyWait
	if base <= 0 {
		base = DefaultTimeouts.KeyWait
	}
	return min(base<<min(tries, 3), 5*base)
}

const (
	DefaultConsentS = 60
	MaxConsentS     = 120
	MaxRespawns     = 5
	// MaxOperators is how many operators (people or AI) may be connected to one session at once; the relay
	// enforces the same number.
	MaxOperators = 3
	// MaxSessions is how many support sessions one PC runs at once (feature multi_session: one per Windows
	// session, TargetLauncher only); the relay enforces the same number.
	MaxSessions  = 8
	MaxClipBytes = 1 << 20
	maxShotBytes = 64 << 20
	tileQueueCap = 4096
)

type state int

const (
	stStarting   state = iota // launched, consent / indicator pending
	stActive                  // indicator confirmed: stream, input and ops allowed
	stRespawning              // helper lost, a new one is being brought up
	stEnded
)

// Manager owns up to MaxSessions sessions, one per Windows session (TargetLauncher only; plain launchers: one),
// each with up to MaxOperators operators.
type Manager struct {
	up       Uplink
	launcher Launcher
	t        Timeouts
	logf     func(string, ...any)
	now      func() time.Time
	uploads  *ops.Uploads
	// beforeUpload runs in filePut after the gate, before the upload begins. Set by New; tests replace it.
	beforeUpload func()

	mu       sync.Mutex
	sessions map[string]*sess // live sessions by support session id
	held     bool             // an update swap holds new sessions off

	// Quick-support policy (SetQuick): one session_start per process lifetime, exec runs with the process's
	// own rights (never as SYSTEM). All guarded by mu.
	quick      bool
	quickUsed  bool
	quickEnded func(by string)

	stall *StallHooks // background-job stall detection (stall.go); nil = off; guarded by mu

	sas func() error // sends Ctrl+Alt+Del (SendSAS) for the console session; nil = unsupported (guarded by mu)

	aiActions bool // the relay of this tunnel serves "ai_actions" (never for a quick PC; guarded by mu)

	// The PC's consent policy (consent.go), guarded by mu. consentOn is a latch: it never goes back to false.
	consentPolicy            ConsentPolicy
	consentOn                bool
	consentSeen, consentRead bool // the last read, for logging a change
	consentNote              string

	access func(Access) // told what happens to access (access.go); nil = nobody listens; guarded by mu

	teardown teardownGroup // helper teardowns started by end() that have not finished
	down     bool          // Shutdown is draining: no new sessions (guarded by mu)

	closed chan struct{}
	once   sync.Once
}

// New returns a manager. logf may be nil.
func New(up Uplink, l Launcher, t Timeouts, logf func(string, ...any)) *Manager {
	if logf == nil {
		logf = func(string, ...any) {}
	}
	m := &Manager{
		up: up, launcher: l, t: t, logf: logf, now: time.Now,
		uploads: ops.NewUploads(), beforeUpload: func() {},
		sessions: map[string]*sess{},
		closed:   make(chan struct{}),
	}
	m.stall = m.platformStallHooks()
	return m
}

// EndStartRefused is the `by` the quick callback gets when start() refused the session (no helper, indicator
// not confirmed, consent denied): no session ever ran. It is never journaled or sent to the relay.
const EndStartRefused = "start_refused"

// SetQuick puts the manager in quick-support mode (the exe has no service and runs with the user's
// rights): only the FIRST session_start is accepted (a later one gets busy; joins still work), exec runs as
// the process itself and run_as=system is refused. onEnded (may be nil) is called, without locks held, each
// time a session ends, with the end reason ("" = the tunnel was lost). Call it before the link runs.
func (m *Manager) SetQuick(onEnded func(by string)) {
	m.mu.Lock()
	m.quick, m.quickEnded = true, onEnded
	m.mu.Unlock()
}

// lookupLocked returns the live session with this id (nil for "" or an ended or unknown one). Caller holds m.mu.
func (m *Manager) lookupLocked(id string) *sess {
	if id == "" {
		return nil
	}
	s := m.sessions[id]
	if s == nil || s.state == stEnded {
		return nil
	}
	return s
}

// onlyLocked returns the single live session (nil when there are none or several). Caller holds m.mu.
func (m *Manager) onlyLocked() *sess {
	if len(m.sessions) != 1 {
		return nil
	}
	for _, s := range m.sessions {
		return s
	}
	return nil
}

// OperatorNames lists the operators connected to the only running session, opener first (nil when there is no
// session or several: quick mode and tests, where there is at most one).
func (m *Manager) OperatorNames() []string {
	m.mu.Lock()
	defer m.mu.Unlock()
	s := m.onlyLocked()
	if s == nil || s.state == stEnded {
		return nil
	}
	names := make([]string, 0, len(s.operators))
	for _, o := range s.operators {
		names = append(names, o.name)
	}
	return names
}

// Close stops the manager (ending any session as service_stop).
func (m *Manager) Close() {
	m.Shutdown("service_stop")
	m.once.Do(func() { close(m.closed) })
}

// Active reports whether any session exists (the updater defers while true).
func (m *Manager) Active() bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return len(m.sessions) > 0
}

// HoldIdle implements update.Gate: ok=false while any session exists (the
// update is deferred); otherwise new sessions are refused (busy) until
// release is called.
func (m *Manager) HoldIdle() (release func(), ok bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if len(m.sessions) > 0 || m.held {
		return nil, false
	}
	m.held = true
	var once sync.Once
	return func() {
		once.Do(func() {
			m.mu.Lock()
			m.held = false
			m.mu.Unlock()
		})
	}, true
}

// SessionID returns the id of the only session ("" when there is none or several).
func (m *Manager) SessionID() string {
	m.mu.Lock()
	defer m.mu.Unlock()
	if s := m.onlyLocked(); s != nil {
		return s.id
	}
	return ""
}

// liveSnapshot lists the sessions in the map now.
func (m *Manager) liveSnapshot() []*sess {
	m.mu.Lock()
	defer m.mu.Unlock()
	out := make([]*sess, 0, len(m.sessions))
	for _, s := range m.sessions {
		out = append(out, s)
	}
	return out
}

// Shutdown ends every session, telling the relay `by`.
func (m *Manager) Shutdown(by string) {
	m.mu.Lock()
	m.down = true // the link is still up: a session_start must not begin a session this call would not end
	m.mu.Unlock()
	for _, s := range m.liveSnapshot() {
		m.end(s, by, true)
	}
	m.teardown.Wait() // the helpers are gone when this returns (the service is stopping)
	m.mu.Lock()
	m.down = false // Shutdown is a drain (tests and the quick EXE reuse the manager); a start only refused while it ran
	m.mu.Unlock()
}

// teardownGroup counts the helper teardowns in flight. It is a sync.WaitGroup that may be reused: end() can still
// Add while Shutdown waits (the link is up until Shutdown returns), which a WaitGroup turns into a panic when the
// counter has just returned to zero.
type teardownGroup struct {
	mu   sync.Mutex
	cond *sync.Cond
	n    int
}

func (g *teardownGroup) Add(n int) {
	g.mu.Lock()
	g.n += n
	g.mu.Unlock()
}

func (g *teardownGroup) Done() {
	g.mu.Lock()
	g.n--
	if g.n <= 0 && g.cond != nil {
		g.cond.Broadcast()
	}
	g.mu.Unlock()
}

// Wait blocks until no teardown is in flight.
func (g *teardownGroup) Wait() {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.cond == nil {
		g.cond = sync.NewCond(&g.mu)
	}
	for g.n > 0 {
		g.cond.Wait()
	}
}

// opRec is one connected operator of a session (the first is the opener).
type opRec struct {
	pid, name, kind string
	// Recorded whether or not the PC requires consent, so that switching the policy on can judge a running session.
	granted bool // the PC user pressed Allow for this very place
	covered bool // granted, or admitted as the second place of a granted, connected operator
}

type sess struct {
	id, mode, kind, operator, purpose string

	// stream is the relay's number of this session on the tunnel (session_start.stream, feature multi_session;
	// 0 = none): written into byte 3 of every tile. Immutable once the session is in the map.
	stream byte

	ctx    context.Context
	cancel context.CancelFunc

	// guarded by Manager.mu
	operators   []opRec  // connected operators, opener first; the indicator names all of them
	opsVer      int      // counts the operators added and removed since the opener
	joining     bool     // a join prompt is in flight: a concurrent join gets busy
	leftPids    []string // pids that left without being connected (the relay gave up on a join in its prompt); see hasLeft
	state       state
	hc          *helperConn
	gen         int
	indicatorOK bool
	abortReq    bool // the PC user aborted while stStarting: start() refuses after the indicator confirmed
	openGranted bool // the PC user allowed the opener; it stays true when the opener leaves
	cfg         *streamCfg
	respawns    int
	shots       map[[16]byte]*shot
	jobs        jobTable // background jobs (jobs.go); has its own lock
	lastCursor  [2]int
	hasCursor   bool

	// The Windows session the helper (and exec as user) is pinned to, with a TargetLauncher: set once in start(),
	// never re-picked (respawns stay there). targetSID/targetLogin are who was there at the pick ("" = nobody).
	win         uint32
	winSet      bool
	awaitPin    bool // a TargetLauncher start() that has not pinned yet: OS events cannot be attributed, so they are ignored
	targetSID   string
	targetLogin string

	// Logon screen (feature logon_screen; follow.go). follow: the session was started with logon:true and tracks the
	// console. onConsole: the pinned session was the console at the last look. moving: a relocation is running
	// (one at a time; the 2 s poll catches whatever it missed). desktop: the input desktop the live helper reports
	// ("default" | "winlogon" | "" = unknown). endNote rides on session_ended as `detail`.
	follow    bool
	onConsole bool
	moving    bool
	desktop   string
	endNote   string

	// monitors is the helper's last list (hello, monitors); screenErrLog and screenErrIn are the cause and the tile
	// count of the last logged screen_error. All three are guarded by Manager.mu. pics counts the tiles; meter (its own
	// lock) times them on their way out.
	monitors     json.RawMessage
	screenErrLog string
	screenErrIn  uint64
	pics         pictureCount
	meter        pictureMeter
	lateSending  atomic.Bool // a picture_late is on its way

	actions actionLog // what the AI operators did (actions.go); has its own lock

	// The indicator's place (place.go). placeMu: one request at a time. movedAt, guarded by Manager.mu, is when the
	// agent last moved the window: the limit counts from it, whatever helper is there now.
	placeMu sync.Mutex
	movedAt time.Time

	// tgtMu serialises "read the target and screen, send session_target"; sentTgt is the last one sent.
	tgtMu   sync.Mutex
	sentTgt targetState

	// indMu serialises "build the list, send indicator_show, wait for indicator_state" (join, leave, relabel, respawn): two
	// of them in flight would read each other's answer and could land on the helper out of order.
	indMu sync.Mutex

	// startMu keeps the stream_start messages in the order they were decided in (stream.go). It is taken before
	// Manager.mu, never under it or under indMu. fullStarted, guarded by it, is the last helper that got a stream_start
	// with a full picture.
	startMu     sync.Mutex
	fullStarted *helperConn

	clipMu sync.Mutex
	gate   tileGate
}

type streamCfg struct {
	Monitor int
	FPSMax  int
	Quality int
}

// helperConn is one generation of helper for a session.
type helperConn struct {
	h         Helper
	gen       int
	hello     chan helloMsg
	consent   chan string
	indicator chan bool
	lost      chan struct{}
	closeOnce sync.Once

	probeMu sync.Mutex
	probes  map[string]chan probeAnswer // probe_windows requests in flight, by req

	clip    chan clipAnswer // the answer to clip_get or clip_set clipReq
	clipReq string          // guarded by Manager.mu

	place    chan placeAnswer // the answer to indicator_place placeReq
	placeReq string           // guarded by Manager.mu

	paste    chan pasteAnswer // the answer to paste pasteReq
	pasteReq string           // guarded by Manager.mu

	restoring   string // req of the paste whose restore waits, "" = none; guarded by Manager.mu
	restoreLeft bool   // the text_left of its paste_result; guarded by Manager.mu

	notShown bool // it reported its indicator as not shown while its session was not active; guarded by Manager.mu
	listVer  int  // sess.opsVer of the list in its last indicator_show; guarded by Manager.mu
}

// gone reports whether the helper's pipe has closed.
func (hc *helperConn) gone() bool {
	select {
	case <-hc.lost:
		return true
	default:
		return false
	}
}

// upLocked is the last look at a helper before its session is marked active: upActive when it is still there and has
// not reported its indicator as not shown. The caller holds Manager.mu and marks the session under the same hold.
func (hc *helperConn) upLocked() upResult {
	switch {
	case hc.notShown: // looked at first: a helper ends its run right after that report
		return upHidden
	case hc.gone():
		return upLost
	}
	return upActive
}

// servingLocked reports whether s may serve a request or send to its helper: active, the indicator confirmed and the
// helper's pipe open (helperGone may not have run yet for a closed one). The caller holds Manager.mu.
func (s *sess) servingLocked() bool {
	return s.state == stActive && s.indicatorOK && s.hc != nil && !s.hc.gone()
}

func newHelperConn(h Helper, gen int) *helperConn {
	return &helperConn{
		h: h, gen: gen,
		hello:     make(chan helloMsg, 1),
		consent:   make(chan string, 1),
		indicator: make(chan bool, 1),
		clip:      make(chan clipAnswer, 1),
		place:     make(chan placeAnswer, 1),
		paste:     make(chan pasteAnswer, 1),
		lost:      make(chan struct{}),
	}
}

func (hc *helperConn) send(v any) error { return hc.h.Send(v) }

func (hc *helperConn) close() { hc.closeOnce.Do(func() { _ = hc.h.Close() }) }

type helloMsg struct {
	PID       int             `json:"pid"`
	SessionID string          `json:"session_id"`
	Desktop   string          `json:"desktop"`
	Monitors  json.RawMessage `json:"monitors"`
}

// clipAnswer is the helper's reply to clip_get or clip_set: the text of a clip_get, or an error word (e.g. too_large).
type clipAnswer struct {
	text string
	err  string
}

func offer[T any](ch chan T, v T) {
	select {
	case ch <- v:
	default:
	}
}

// cleanText keeps printable text, collapses control characters and caps length.
func cleanText(s string, max int) string {
	s = strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return ' '
		}
		return r
	}, s)
	s = strings.TrimSpace(s)
	if r := []rune(s); len(r) > max {
		s = string(r[:max])
	}
	return s
}
