// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package link is the support daemon's tunnel to its relay: enrollment with the
// install key, the device key (ed25519, DPAPI-sealed on Windows), the outbound WSS dial with hello and
// proof of possession, the §B frame codec, screen flow control and the reconnect loop.
//
// The relay link: dial, frame loop and state guards (link.go), reconnect with backoff + jitter,
// enrollment (persist 0600, POST shape) and the DPAPI-sealed key store.
package link

import (
	"context"
	"crypto/ed25519"
	"crypto/tls"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"math/rand"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/core/winusers"
	"github.com/gorilla/websocket"
)

const (
	ProtoVersion = 1

	handshakeTimeout = 30 * time.Second
	minReadTimeout   = 60 * time.Second // §A: the read deadline is three heartbeats, at least this
	maxReadTimeout   = 10 * time.Minute // and at most this
	writeTimeout     = 30 * time.Second
	maxMessageBytes  = 8 << 20 // clip_set carries up to 1 MiB of text; CHUNKs are 28+256 KiB
)

// Retry delays for the reconnect loop.
const (
	defaultMinBackoff = time.Second
	defaultMaxBackoff = time.Minute
	authMaxBackoff    = 5 * time.Minute
	replacedBackoff   = 30 * time.Second
	keyWaitDelay      = 30 * time.Minute // bad_key / revoked: wait for a new install key (reinstall, rotation)
	noKeyDelay        = 5 * time.Minute  // nothing to enroll with yet
	pcExistsDelay     = time.Hour        // 409 pc_exists: only an operator can resolve it (never a tight retry)
	maxRetryAfter     = time.Hour        // a wait the relay asks for with 429 is at most this
	capacityBackoff   = 30 * time.Second // reject capacity: the shortest wait
)

// installKeyPoll is how often Run looks at the install key source (a variable for tests).
var installKeyPoll = 15 * time.Second

// ErrNotConnected is returned by Send/SendBinary while no tunnel is up.
var ErrNotConnected = errors.New("link: not connected")

// OSInfo is hello.os / enroll.os.
type OSInfo struct {
	Name  string `json:"name"`
	Build string `json:"build"`
}

// Monitor is one entry of hello.monitors.
type Monitor struct {
	I       int  `json:"i"`
	X       int  `json:"x"`
	Y       int  `json:"y"`
	W       int  `json:"w"`
	H       int  `json:"h"`
	Primary bool `json:"primary"`
}

// User is hello.user (nil = nobody logged on).
type User struct {
	Name string `json:"name"`
}

// HelloInfo is what the caller knows about the PC at dial time.
type HelloInfo struct {
	Hostname string
	OS       OSInfo
	User     *User
	Monitors []Monitor
	Features []string // default: DefaultFeatures plus Config.ExtraFeatures
	// Elevated is hello.elevated (quick mode only): the process runs with an administrator token. Nil =
	// the key is not sent at all, so a service daemon's hello is unchanged.
	Elevated *bool
	// WinUsers is hello.win_users (feature FeatureTargetUser): the Windows sessions with a user. Nil = the key
	// is not sent; non-nil but empty = "win_users":[] (nobody is logged on).
	WinUsers []winusers.User
}

// DefaultFeatures is §A's feature list. "multi_operator": the daemon serves session_join / session_leave
// (up to 3 operators on one session); a relay never sends them to a daemon without it. "jobs": the daemon serves
// job_start / job_status / job_output / job_kill / job_release and sends job_event (background exec). "screen_errors": the
// daemon sends screen_error while it cannot make the screen image (FeatureScreenErrors). "input_guard": the
// daemon drops remote input on its own windows and says so (FeatureInputGuard). "input_failed": the daemon says what
// input Windows did not take (FeatureInputFailed). 'job_stall' is added on Windows builds only (features_windows.go).
var DefaultFeatures = []string{"exec", "screen", "input", "files", "clipboard", "multi_operator", "jobs", FeatureScreenErrors,
	FeaturePictureLate, FeatureInputGuard, FeatureInputFailed}

// FeatureSupportRequests is the hello / welcome feature of the PC user <-> support request channel
// (PROTOCOL.md "Support requests"). It is NOT in DefaultFeatures: only the installed service lists it.
const FeatureSupportRequests = "support_requests"

// FeatureTargetUser is the hello feature of "the relay names the Windows user a session is for"
// (PROTOCOL.md "Target user (multi-user PCs)"): session_start/session_join carry a target, hello.win_users and
// the win_users frame report the PC's users. Only the installed Windows service lists it (never the quick EXE
// or the headless build); the welcome does not echo it.
const FeatureTargetUser = "target_user"

// FeatureMultiSession is the hello feature of "several support sessions at once on this PC, one per Windows
// session" (PROTOCOL.md "Parallel sessions"): session_start carries a stream number, SCREEN_TILE header byte 3
// names the session a tile belongs to. It is listed ONLY together with FeatureTargetUser (the installed Windows
// service with a TargetLauncher), never in DefaultFeatures, never by the quick EXE or the headless build; the
// welcome does not echo it.
const FeatureMultiSession = "multi_session"

// FeatureLogonScreen is the hello feature of "a support session to a PC with nobody at it" (PROTOCOL.md "Logon
// screen"): session_start carries logon:true, the daemon answers res.screen, sends session_target, follows the
// console, and takes {k:"sas"} in input. Listed ONLY together with FeatureTargetUser, and only when the launcher
// knows the console session (session.ConsoleLauncher); never by the quick EXE or the headless build; the welcome
// does not echo it.
const FeatureLogonScreen = "logon_screen"

// FeatureConsentRequired is the hello feature of "this PC admits nobody without its user's Allow" (PROTOCOL.md
// "Consent required by the PC"). It is a hint: the daemon's own refusal is the authority. Listed only by the installed
// Windows service while the requirement is on, decided at every hello; the welcome does not echo it.
const FeatureConsentRequired = "consent_required"

// UpdateHint is welcome.update: unsigned, a TRIGGER only. The update package decides from the signed
// manifest, never from this.
type UpdateHint struct {
	Version string `json:"version"`
	SHA256  string `json:"sha256"`
}

// Welcome is the relay's welcome frame.
type Welcome struct {
	ServerTime float64     `json:"server_time"`
	HeartbeatS int         `json:"heartbeat_s"`
	Update     *UpdateHint `json:"update"`
	// Features is welcome.features: what the relay serves to this PC (absent = none). "support_requests" is
	// sent only to an installed PC whose hello listed it.
	Features []string `json:"features,omitempty"`
	// Skew is server_time minus the local clock at receipt (informational: nothing here depends on the
	// local clock being right).
	Skew time.Duration `json:"-"`
}

// RejectError is a §A reject (with the close code the reason implies).
type RejectError struct {
	Reason string
	Code   int
}

func (e *RejectError) Error() string {
	return fmt.Sprintf("link: relay rejected the tunnel: %s (%d)", e.Reason, e.Code)
}

var rejectCodes = map[string]int{"auth": 4401, "bad_hello": 4401, "bad_proto": 4401, "revoked": 4403, "unknown_pc": 4404, "replaced": 4409, "busy": 1013, "capacity": 1013}

func newReject(reason string) *RejectError {
	return &RejectError{Reason: reason, Code: rejectCodes[reason]}
}

// Message is one inbound text frame that the link does not consume itself (everything except
// ping, screen_ack and the handshake). Raw holds the whole frame.
type Message struct {
	T         string
	ID        string
	SessionID string
	Raw       json.RawMessage
}

// Decode unmarshals the whole frame into v.
func (m Message) Decode(v any) error { return json.Unmarshal(m.Raw, v) }

// Handler receives the tunnel's traffic. Calls come from the single read goroutine, in wire order (so
// CHUNKs of one transfer and input batches stay ordered); a handler must return quickly and run long work
// (exec, file IO) on its own goroutine.
type Handler interface {
	OnConnected(w Welcome)
	OnMessage(m Message)
	OnBinary(frame []byte) // R→D CHUNK frames (file_put)
	OnDisconnected(err error)
}

// HandlerFuncs adapts plain functions to Handler; nil fields are no-ops.
type HandlerFuncs struct {
	Connected    func(Welcome)
	Msg          func(Message)
	Binary       func([]byte)
	Disconnected func(error)
}

func (h HandlerFuncs) OnConnected(w Welcome) {
	if h.Connected != nil {
		h.Connected(w)
	}
}
func (h HandlerFuncs) OnMessage(m Message) {
	if h.Msg != nil {
		h.Msg(m)
	}
}
func (h HandlerFuncs) OnBinary(b []byte) {
	if h.Binary != nil {
		h.Binary(b)
	}
}
func (h HandlerFuncs) OnDisconnected(err error) {
	if h.Disconnected != nil {
		h.Disconnected(err)
	}
}

// Config configures a Link.
type Config struct {
	StateDir string // DefaultStateDir() when empty
	// EnrollURL is the relay base from the MSI registry (no /enroll, no trailing slash; contract
	// choice A). Empty: the value persisted at the last enrollment.
	EnrollURL string
	// InstallKey returns the install key the MSI wrote ("" when gone). It is polled at New, before every
	// enrollment and every installKeyPoll while Run runs, enrolled or not (a repair writes the value
	// again without a restart of the service); a new value is sealed into the state dir (a reinstall may
	// carry a rotated key, it does NOT mean the PC is un-enrolled). Enrollment sends the sealed copy. Nil =
	// no install key and no polling.
	InstallKey func() string
	// OnInstallKeySealed runs as soon as the value InstallKey returns is sealed and reads back the same,
	// enrolled or not (Windows: ClearMSIInstallKey, so the key does not stay in the registry). It runs
	// again while InstallKey keeps returning that value, so it must be harmless to repeat. The link never
	// runs two calls of it (or of InstallKey) at once.
	OnInstallKeySealed func()
	Version            string
	Hello              func() HelloInfo
	// AllowInsecure permits ws:// and http:// to a non-loopback host (dev/test only). Off by default:
	// the tunnel carries exec as SYSTEM, so the relay must be authenticated by TLS.
	AllowInsecure bool
	// Installed is set by the Windows service: the tunnel address must be on the host of the enroll URL, and plain
	// ws:// or http:// is refused even for a loopback host (AllowInsecure still permits it).
	Installed bool
	// Store replaces the on-disk state dir (quick mode: NewMemoryStore). nil = files in StateDir.
	Store StateStore
	// QuickTicket switches the link to quick mode (core/quick): enroll once with this one-time ticket
	// instead of an install key, and never wait out a refusal: Run returns the terminal error (bad ticket,
	// revoked, an auth reject, ...) instead of retrying for 30 minutes.
	QuickTicket string
	// ExtraFeatures are added to hello.features when the Hello callback gives none of its own
	// (installed service: FeatureSupportRequests; never set in quick mode, so the quick hello is unchanged).
	ExtraFeatures []string
	HTTPClient    *http.Client
	Dialer        *websocket.Dialer
	Logf          func(format string, args ...any)
	MinBackoff    time.Duration
	MaxBackoff    time.Duration
}

// Link is one daemon's tunnel. Send/SendBinary are safe for concurrent use.
type Link struct {
	cfg   Config
	store StateStore
	priv  ed25519.PrivateKey

	mu             sync.Mutex
	state          *enrollState
	forceEnroll    bool
	pcExistsLogged bool    // the pc_exists recovery hint is logged once per process
	noKeyLogged    bool    // the same for "no install key"
	quickEnrolled  bool    // quick mode: the one-time ticket was spent (a second enrollment is never tried)
	cur            *wsConn // live connection (nil when down)
	dialed         *wsConn // connected by Dial, not yet served by Run
	welcome        *Welcome

	tileMu sync.Mutex // one SCREEN_TILE writer at a time (seq order == wire order)

	// keyMu makes one step of reading the install key source, sealing the value and OnInstallKeySealed, so
	// the watcher and the enrollment never seal an older value over a newer one. It is never taken with mu
	// held, and nothing under it uses the network.
	keyMu       sync.Mutex
	keyMismatch bool // the read-back mismatch is in the log already (guarded by keyMu)
}

type wsConn struct {
	c       *websocket.Conn
	wmu     sync.Mutex
	win     *ScreenWindow
	welcome Welcome
	done    chan struct{}
	once    sync.Once
}

func (w *wsConn) close() {
	w.once.Do(func() {
		close(w.done)
		w.win.Close()
		_ = w.c.Close()
	})
}

func (w *wsConn) write(kind int, data []byte) error {
	w.wmu.Lock()
	defer w.wmu.Unlock()
	_ = w.c.SetWriteDeadline(time.Now().Add(writeTimeout))
	if err := w.c.WriteMessage(kind, data); err != nil {
		go w.close() // the read loop sees the closed socket and the Run loop redials
		return fmt.Errorf("link: write: %w", err)
	}
	return nil
}

// New opens the state dir, loads or creates the device key and imports a fresh install key.
func New(cfg Config) (*Link, error) {
	if cfg.StateDir == "" {
		cfg.StateDir = DefaultStateDir()
	}
	if cfg.Logf == nil {
		cfg.Logf = log.Printf
	}
	if cfg.HTTPClient == nil {
		cfg.HTTPClient = &http.Client{
			Timeout:   30 * time.Second,
			Transport: &http.Transport{Proxy: http.ProxyFromEnvironment, TLSClientConfig: &tls.Config{MinVersion: tls.VersionTLS12}},
		}
	}
	if cfg.Dialer == nil {
		cfg.Dialer = &websocket.Dialer{
			Proxy:            http.ProxyFromEnvironment,
			HandshakeTimeout: handshakeTimeout,
			TLSClientConfig:  &tls.Config{MinVersion: tls.VersionTLS12},
		}
	}
	if cfg.MinBackoff <= 0 {
		cfg.MinBackoff = defaultMinBackoff
	}
	if cfg.MaxBackoff <= 0 {
		cfg.MaxBackoff = defaultMaxBackoff
	}
	st := cfg.Store
	if st == nil {
		fs, err := newStore(cfg.StateDir)
		if err != nil {
			return nil, err
		}
		st = fs
	}
	priv, regenerated, err := st.loadOrCreateDeviceKey()
	if err != nil {
		return nil, err
	}
	es, err := st.loadState()
	if err != nil {
		return nil, err
	}
	l := &Link{cfg: cfg, store: st, priv: priv, state: es}
	dirty := false
	if regenerated && es.PCID != "" {
		// The relay holds the old public key: enroll again with the sealed install key. The ws_url is
		// dropped ON DISK too, so a restart still enrolls instead of dialing with a key the relay refuses.
		cfg.Logf("link: device key was unreadable and was regenerated; enrolling again")
		l.forceEnroll = true
		es.WSURL, dirty = "", true
	}
	if u := strings.TrimRight(strings.TrimSpace(cfg.EnrollURL), "/"); u != "" && u != es.EnrollURL {
		if es.PCID != "" {
			// The relay moved (MSI reinstall with another EnrollUrl). ws_url came from the old relay's
			// enrollment answer and is never derived locally: enroll again at the new base (the same device
			// key makes that idempotent on the same relay) and take ws_url from its answer.
			cfg.Logf("link: enroll URL changed (%s -> %s); enrolling again for a fresh ws_url", es.EnrollURL, u)
			es.WSURL = ""
		}
		es.EnrollURL, dirty = u, true
	}
	if dirty {
		if err := st.saveState(es); err != nil {
			return nil, err
		}
	}
	if es.WSURL != "" {
		if err := l.checkRelay(es.WSURL, es.EnrollURL); err != nil {
			// Dropped in memory only: link.json gets the new address when the enrollment succeeds. Until then an update on
			// trial that has to be rolled back leaves the previous version what it had.
			cfg.Logf("%v; enrolling again at %s", err, es.EnrollURL)
			es.WSURL = ""
		}
	}
	if err := l.importInstallKey(); err != nil {
		return nil, err
	}
	return l, nil
}

// PublicKey is the device public key (std base64 of 32 bytes), as sent at enrollment.
func (l *Link) PublicKey() string { return pubB64(l.priv) }

// PCID is the enrolled pc_id ("" before enrollment).
func (l *Link) PCID() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.state.PCID
}

// EnrollURL is the relay base (the update package fetches /dist/* under it).
func (l *Link) EnrollURL() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.state.EnrollURL
}

// Connected reports a live tunnel past welcome.
func (l *Link) Connected() bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.cur != nil
}

// importInstallKey seals a new install key from the MSI source, then lets the source be cleared.
func (l *Link) importInstallKey() error {
	if l.cfg.InstallKey == nil {
		return nil
	}
	l.keyMu.Lock()
	defer l.keyMu.Unlock()
	fresh := strings.TrimSpace(l.cfg.InstallKey())
	if fresh == "" {
		l.keyMismatch = false
		return nil
	}
	changed, err := l.store.putInstallKey(fresh)
	if err != nil {
		return err
	}
	if l.store.installKey() != fresh {
		if !l.keyMismatch {
			l.keyMismatch = true
			l.cfg.Logf("link: the sealed install key does not read back; the source value is kept")
		}
		return nil
	}
	l.keyMismatch = false
	if changed {
		l.cfg.Logf("link: install key sealed into the state dir")
	}
	if l.cfg.OnInstallKeySealed != nil {
		l.cfg.OnInstallKeySealed()
	}
	return nil
}

// retryClearInstallKey runs OnInstallKeySealed again when the source still holds the sealed key.
func (l *Link) retryClearInstallKey() {
	if l.cfg.InstallKey == nil || l.cfg.OnInstallKeySealed == nil {
		return
	}
	l.keyMu.Lock()
	defer l.keyMu.Unlock()
	if v := strings.TrimSpace(l.cfg.InstallKey()); v != "" && v == l.store.installKey() {
		l.cfg.OnInstallKeySealed()
	}
}

// watchInstallKey imports a value the install key source gets while the link runs, until ctx ends. A
// failure is logged when it differs from the one before; it never ends the link.
func (l *Link) watchInstallKey(ctx context.Context) {
	t := time.NewTicker(installKeyPoll)
	defer t.Stop()
	logged := ""
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
		}
		failure := ""
		if err := l.importInstallKey(); err != nil {
			failure = err.Error()
		}
		if failure != "" && failure != logged {
			l.cfg.Logf("link: import the install key: %s", failure)
		}
		logged = failure
	}
}

func (l *Link) hello() HelloInfo {
	var h HelloInfo
	if l.cfg.Hello != nil {
		h = l.cfg.Hello()
	}
	if h.Monitors == nil {
		h.Monitors = []Monitor{}
	}
	if h.Features == nil {
		h.Features = DefaultFeatures
		if len(l.cfg.ExtraFeatures) > 0 {
			h.Features = append(append([]string(nil), DefaultFeatures...), l.cfg.ExtraFeatures...)
		}
	}
	return h
}

// ensureEnrolled enrolls when there is no pc_id, or when a re-enroll was requested (unknown_pc,
// revoked, regenerated device key). The device key is kept across re-enrolls.
func (l *Link) ensureEnrolled(ctx context.Context) error {
	l.mu.Lock()
	need := !l.state.enrolled() || l.forceEnroll
	base := l.state.EnrollURL
	machineID := l.state.MachineID
	spent := l.quickEnrolled
	l.mu.Unlock()
	if !need {
		return nil
	}
	var res *enrollState
	var err error
	if l.cfg.QuickTicket != "" {
		if spent {
			return ErrQuickEnded // the ticket is one-time: a lost or revoked PC row is the end of the run
		}
		h := l.hello()
		res, err = postQuickEnroll(ctx, l.cfg.HTTPClient, base, quickEnrollRequest{
			QuickTicket:   l.cfg.QuickTicket,
			Hostname:      h.Hostname,
			OS:            h.OS,
			DaemonPubkey:  pubB64(l.priv),
			DaemonVersion: l.cfg.Version,
		}, l.cfg.AllowInsecure)
		if err == nil {
			l.mu.Lock()
			l.quickEnrolled = true
			l.mu.Unlock()
		}
	} else {
		if err := l.importInstallKey(); err != nil {
			return err
		}
		if base != "" {
			if err := l.checkScheme(base, "https", "http"); err != nil {
				return fmt.Errorf("%w: enroll URL: %v", ErrRelayAddress, err)
			}
		}
		h := l.hello()
		res, err = postEnroll(ctx, l.cfg.HTTPClient, base, enrollRequest{
			InstallKey:    l.store.installKey(),
			MachineID:     machineID,
			Hostname:      h.Hostname,
			OS:            h.OS,
			DaemonPubkey:  pubB64(l.priv),
			DaemonVersion: l.cfg.Version,
		}, l.cfg.AllowInsecure)
	}
	if l.cfg.Installed && errors.Is(err, errAnswerWSURL) {
		return fmt.Errorf("%w: %w", ErrRelayAddress, err)
	}
	if err != nil {
		return err
	}
	if err := l.checkRelay(res.WSURL, base); err != nil {
		return err // nothing is stored
	}
	l.mu.Lock()
	res.MachineID, res.EnrollURL = machineID, base
	prev := l.state.PCID
	l.state = res
	l.forceEnroll = false
	l.mu.Unlock()
	if err := l.store.saveState(res); err != nil {
		return err
	}
	if prev != "" && prev != res.PCID {
		l.cfg.Logf("link: enrolled again as %s (was %s)", res.PCID, prev)
	} else {
		l.cfg.Logf("link: enrolled as %s (project %s)", res.PCID, res.ProjectNum)
	}
	l.retryClearInstallKey()
	return nil
}

// Dial enrolls if needed, connects and completes hello → challenge → proof → welcome. On success the
// connection is held for the next Run, which serves it.
func (l *Link) Dial(ctx context.Context) (*Welcome, error) {
	if err := l.ensureEnrolled(ctx); err != nil {
		return nil, err
	}
	l.mu.Lock()
	st := *l.state
	l.mu.Unlock()
	if err := l.checkRelay(st.WSURL, st.EnrollURL); err != nil {
		l.mu.Lock()
		l.state.WSURL = "" // the next attempt enrolls again
		l.mu.Unlock()
		return nil, err
	}
	c, _, err := l.cfg.Dialer.DialContext(ctx, st.WSURL, nil)
	if err != nil {
		return nil, fmt.Errorf("link: dial: %w", err)
	}
	c.SetReadLimit(maxMessageBytes)
	w, err := l.handshake(ctx, c, st)
	if err != nil {
		_ = c.Close()
		var rj *RejectError
		if errors.As(err, &rj) {
			l.onReject(rj)
		}
		return nil, err
	}
	wc := &wsConn{c: c, win: NewScreenWindow(), welcome: *w, done: make(chan struct{})}
	l.mu.Lock()
	if l.dialed != nil {
		l.dialed.close()
	}
	l.dialed = wc
	l.mu.Unlock()
	return w, nil
}

// onReject turns a rejection into enrollment state: unknown_pc forgets the pc_id (the relay lost or
// never had the row), revoked asks for a re-enroll that succeeds only after an install-key rotation.
func (l *Link) onReject(rj *RejectError) {
	l.mu.Lock()
	defer l.mu.Unlock()
	switch rj.Reason {
	case "unknown_pc":
		l.state.PCID, l.state.WSURL, l.state.ProjectNum = "", "", ""
		_ = l.store.saveState(l.state)
	case "revoked":
		l.forceEnroll = true
	}
}

type inbound struct {
	T          string          `json:"t"`
	ID         string          `json:"id"`
	SessionID  string          `json:"session_id"`
	Nonce      string          `json:"nonce"`
	Reason     string          `json:"reason"`
	Seq        *uint32         `json:"seq"`
	Ts         json.RawMessage `json:"ts"`
	ServerTime float64         `json:"server_time"`
	HeartbeatS int             `json:"heartbeat_s"`
	Update     *UpdateHint     `json:"update"`
	Features   []string        `json:"features"`
}

func readText(c *websocket.Conn) (inbound, []byte, error) {
	for {
		kind, data, err := c.ReadMessage()
		if err != nil {
			return inbound{}, nil, err
		}
		if kind != websocket.TextMessage {
			return inbound{}, nil, errors.New("link: binary frame during handshake")
		}
		var m inbound
		if err := json.Unmarshal(data, &m); err != nil {
			return inbound{}, nil, fmt.Errorf("link: bad frame: %w", err)
		}
		return m, data, nil
	}
}

func (l *Link) handshake(ctx context.Context, c *websocket.Conn, st enrollState) (*Welcome, error) {
	deadline := time.Now().Add(handshakeTimeout)
	if d, ok := ctx.Deadline(); ok && d.Before(deadline) {
		deadline = d
	}
	_ = c.SetReadDeadline(deadline)
	_ = c.SetWriteDeadline(deadline)
	stop := context.AfterFunc(ctx, func() { _ = c.Close() })
	defer stop()

	h := l.hello()
	var user any // JSON null when nobody is logged on
	if h.User != nil {
		user = h.User
	}
	hello := map[string]any{
		"t": "hello", "proto": ProtoVersion, "pc_id": st.PCID, "daemon_version": l.cfg.Version,
		"hostname": h.Hostname, "os": h.OS, "user": user, "monitors": h.Monitors, "features": h.Features,
	}
	if h.Elevated != nil {
		hello["elevated"] = *h.Elevated
	}
	if h.WinUsers != nil {
		hello["win_users"] = h.WinUsers
	}
	if err := c.WriteJSON(hello); err != nil {
		return nil, fmt.Errorf("link: send hello: %w", err)
	}
	proofSent := false
	for {
		m, _, err := readText(c)
		if err != nil {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			return nil, fmt.Errorf("link: handshake: %w", err)
		}
		switch m.T {
		case "reject":
			return nil, newReject(m.Reason)
		case "challenge":
			if proofSent {
				return nil, errors.New("link: protocol violation: second challenge")
			}
			nonce, derr := base64.StdEncoding.DecodeString(m.Nonce)
			if derr != nil || len(nonce) != 32 {
				return nil, errors.New("link: bad challenge nonce")
			}
			if err := c.WriteJSON(map[string]any{"t": "proof", "sig": SignPoP(l.priv, nonce, st.PCID, st.ProjectNum)}); err != nil {
				return nil, fmt.Errorf("link: send proof: %w", err)
			}
			proofSent = true
		case "welcome":
			// A welcome before our proof means the far end skipped the challenge: not our relay.
			if !proofSent {
				return nil, errors.New("link: protocol violation: welcome before proof")
			}
			w := &Welcome{ServerTime: m.ServerTime, HeartbeatS: m.HeartbeatS, Update: m.Update, Features: m.Features}
			if m.ServerTime > 0 {
				w.Skew = time.Until(time.Unix(0, int64(m.ServerTime*float64(time.Second)))) // server minus local
			}
			_ = c.SetWriteDeadline(time.Time{})
			return w, nil
		default:
			return nil, fmt.Errorf("link: protocol violation: %q before welcome", m.T)
		}
	}
}

func readTimeoutFor(w Welcome) time.Duration {
	// Three heartbeats; the interval is bounded before the multiplication, so no value overflows.
	s := min(max(w.HeartbeatS, 0), int(maxReadTimeout/(3*time.Second)))
	return max(3*time.Duration(s)*time.Second, minReadTimeout)
}

// serve runs the read loop of one connection until it drops or ctx ends.
func (l *Link) serve(ctx context.Context, wc *wsConn, h Handler) error {
	stop := context.AfterFunc(ctx, wc.close)
	defer stop()
	defer func() {
		wc.close()
		l.mu.Lock()
		if l.cur == wc {
			l.cur = nil
		}
		l.mu.Unlock()
	}()
	l.mu.Lock()
	l.cur = wc
	w := wc.welcome
	l.welcome = &w
	l.mu.Unlock()
	h.OnConnected(w)

	rt := readTimeoutFor(w)
	for {
		_ = wc.c.SetReadDeadline(time.Now().Add(rt))
		kind, data, err := wc.c.ReadMessage()
		if err != nil {
			if ctx.Err() != nil {
				return ctx.Err()
			}
			return fmt.Errorf("link: read: %w", err)
		}
		if kind == websocket.BinaryMessage {
			h.OnBinary(data)
			continue
		}
		var m inbound
		if json.Unmarshal(data, &m) != nil || m.T == "" {
			l.cfg.Logf("link: ignoring a malformed text frame (%d bytes)", len(data))
			continue
		}
		switch m.T {
		case "ping":
			ts := m.Ts
			if len(ts) == 0 {
				ts = json.RawMessage("null")
			}
			if err := wc.write(websocket.TextMessage, append(append([]byte(`{"t":"pong","ts":`), ts...), '}')); err != nil {
				return err
			}
		case "screen_ack":
			if m.Seq != nil {
				wc.win.Ack(*m.Seq)
			}
		case "reject":
			rj := newReject(m.Reason)
			l.onReject(rj)
			return rj
		case "challenge", "welcome":
			l.cfg.Logf("link: ignoring a late %q", m.T)
		default:
			h.OnMessage(Message{T: m.T, ID: m.ID, SessionID: m.SessionID, Raw: append(json.RawMessage(nil), data...)})
		}
	}
}

func (l *Link) takeDialed() *wsConn {
	l.mu.Lock()
	defer l.mu.Unlock()
	wc := l.dialed
	l.dialed = nil
	return wc
}

// Run keeps the tunnel up until ctx ends: dial (enrolling first when needed), serve, reconnect with
// backoff and jitter. It returns ctx.Err() on a clean stop. While it runs, watchInstallKey runs beside it;
// Run returns only after that has stopped.
func (l *Link) Run(ctx context.Context, h Handler) error {
	if l.cfg.InstallKey != nil {
		watchCtx, stopWatch := context.WithCancel(ctx)
		watched := make(chan struct{})
		go func() {
			defer close(watched)
			l.watchInstallKey(watchCtx)
		}()
		defer func() {
			stopWatch()
			<-watched
		}()
	}
	backoff := l.cfg.MinBackoff
	for {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		wc := l.takeDialed()
		var err error
		if wc == nil {
			if _, err = l.Dial(ctx); err == nil {
				wc = l.takeDialed()
			}
		}
		if wc != nil {
			backoff = l.cfg.MinBackoff
			err = l.serve(ctx, wc, h)
			h.OnDisconnected(err)
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if l.cfg.QuickTicket != "" && quickTerminal(err) {
			l.cfg.Logf("link: quick run over: %v", err)
			return err
		}
		delay := l.retryDelay(err, &backoff)
		if errors.Is(err, ErrPCExists) {
			l.logPCExists()
		}
		if errors.Is(err, ErrNoInstallKey) {
			l.logNoInstallKey()
		}
		l.cfg.Logf("link: tunnel down: %v; retrying in %s", err, delay.Round(time.Millisecond))
		t := time.NewTimer(delay)
		select {
		case <-t.C:
		case <-ctx.Done():
			t.Stop()
			return ctx.Err()
		}
	}
}

// quickTerminal reports an error after which a quick run never retries: the ticket is spent or refused,
// or the relay revoked / refused this PC. (A dropped connection, 429 and capacity are retried as usual.)
func quickTerminal(err error) bool {
	for _, t := range []error{ErrBadTicket, ErrBadKey, ErrRevoked, ErrPCExists, ErrNoEnrollURL, ErrQuickUnsupported, ErrQuickEnded} {
		if errors.Is(err, t) {
			return true
		}
	}
	var rj *RejectError
	if errors.As(err, &rj) {
		switch rj.Reason {
		case "revoked", "auth", "bad_hello", "bad_proto", "unknown_pc", "replaced":
			return true
		}
	}
	return false
}

// retryDelay picks the wait before the next attempt from the last error.
func (l *Link) retryDelay(err error, backoff *time.Duration) time.Duration {
	next := func(limit time.Duration) time.Duration {
		d := *backoff
		if *backoff *= 2; *backoff > limit {
			*backoff = limit
		}
		return d + jitter(d)
	}
	var rj *RejectError
	var rl *RateLimitedError
	switch {
	case errors.As(err, &rl):
		return rl.RetryAfter + jitter(rl.RetryAfter)
	case errors.Is(err, ErrBadKey), errors.Is(err, ErrRevoked):
		return keyWaitDelay + jitter(keyWaitDelay)
	case errors.Is(err, ErrPCExists):
		return pcExistsDelay + jitter(pcExistsDelay)
	case errors.Is(err, ErrNoInstallKey), errors.Is(err, ErrNoEnrollURL), errors.Is(err, ErrRelayAddress):
		return noKeyDelay + jitter(noKeyDelay)
	case errors.As(err, &rj):
		switch rj.Reason {
		case "unknown_pc", "revoked":
			return next(l.cfg.MaxBackoff) // the next attempt enrolls; ErrRevoked then sets the long wait
		case "replaced":
			if *backoff < replacedBackoff {
				*backoff = replacedBackoff
			}
			return next(5 * time.Minute)
		case "capacity":
			if *backoff < capacityBackoff {
				*backoff = capacityBackoff
			}
			return next(l.cfg.MaxBackoff)
		case "auth", "bad_hello", "bad_proto":
			return next(authMaxBackoff)
		}
	}
	return next(l.cfg.MaxBackoff)
}

// logPCExists logs the pc_exists state and its recovery once per process; the hourly retries after it
// only log the one-line "tunnel down".
func (l *Link) logPCExists() {
	l.mu.Lock()
	first := !l.pcExistsLogged
	l.pcExistsLogged = true
	pcID, machineID := l.state.PCID, l.state.MachineID
	l.mu.Unlock()
	if !first {
		return
	}
	l.cfg.Logf("link: PC OFFLINE (pc_exists): the relay already holds machine_id %s (pc %s) with another device "+
		"key, so this PC cannot enroll. Recovery: the operator removes the PC (support_pc_remove) and rotates the "+
		"install key, then the MSI is reinstalled on this PC. Retrying once an hour.", machineID, pcID)
}

// logNoInstallKey logs once per process what brings this PC back; the retries only log the one-line "tunnel down".
func (l *Link) logNoInstallKey() {
	l.mu.Lock()
	first := !l.noKeyLogged
	l.noKeyLogged = true
	l.mu.Unlock()
	if first {
		l.cfg.Logf("link: PC OFFLINE (no install key): this PC is not enrolled and neither the state directory nor the registry " +
			"holds an install key. Recovery: uninstall the agent, then install it with a current MSI from the relay. A key that an " +
			"install or repair writes is taken from the registry within about 15 seconds and used at the next attempt, within 6 minutes.")
	}
}

// jitter is up to 10% of d plus up to 1 s, so many PCs do not redial in lockstep after a relay restart.
func jitter(d time.Duration) time.Duration {
	if d <= 0 {
		return 0
	}
	n := int64(d/10) + int64(time.Second)
	return time.Duration(rand.Int63n(n))
}

func (l *Link) current() *wsConn {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.cur
}

// Send writes v as one JSON text frame (it must carry "t").
func (l *Link) Send(v any) error {
	wc := l.current()
	if wc == nil {
		return ErrNotConnected
	}
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	return wc.write(websocket.TextMessage, b)
}

// Reply answers request id with {"t":"res","id":id,"ok":true,...fields}.
func (l *Link) Reply(id string, fields map[string]any) error {
	m := make(map[string]any, len(fields)+3)
	for k, v := range fields {
		m[k] = v
	}
	m["t"], m["id"], m["ok"] = "res", id, true
	return l.Send(m)
}

// ReplyError answers request id with {"t":"res","id":id,"ok":false,"error":code}.
func (l *Link) ReplyError(id, code string) error {
	return l.Send(map[string]any{"t": "res", "id": id, "ok": false, "error": code})
}

// SendBinary writes one §B frame. A SCREEN_TILE passes the flow-control window of its stream (byte 3): its seq header
// field is REWRITTEN IN PLACE with the link's own counter, and the first tile of a frame blocks while a new frame may
// not start (see ScreenWindow; until an ack, StallTimeout, or the connection drops). Mark the last tile of every frame
// with TileFlagEndOfFrame (MarkEndOfFrame). A CHUNK is written as is.
func (l *Link) SendBinary(frame []byte) error {
	wc := l.current()
	if wc == nil {
		return ErrNotConnected
	}
	if len(frame) == 0 {
		return fmt.Errorf("%w: empty", ErrFrame)
	}
	switch frame[0] {
	case FrameScreenTile:
		if len(frame) < TileHeaderLen {
			return fmt.Errorf("%w: short SCREEN_TILE", ErrFrame)
		}
		return l.sendTile(wc, frame)
	case FrameChunk:
		if _, err := DecodeChunk(frame); err != nil {
			return err
		}
		return wc.write(websocket.BinaryMessage, frame)
	}
	return fmt.Errorf("%w: unknown type 0x%02x", ErrFrame, frame[0])
}

func (l *Link) sendTile(wc *wsConn, frame []byte) error {
	stream := frame[3]
	// The first tile of a frame waits BEFORE tileMu: one stream's wait holds no other stream back. A dropped connection
	// closes its window, which wakes the wait with ErrNotConnected.
	if !wc.win.frameOpen(stream) {
		if err := wc.win.WaitFrame(context.Background(), stream); err != nil {
			return err
		}
	}
	// assign, write and Sent under one lock: the order of the seqs is the order on the wire.
	l.tileMu.Lock()
	defer l.tileMu.Unlock()
	if wc.win.isClosed() {
		return ErrNotConnected
	}
	seq := wc.win.Assign(stream)
	frame[4], frame[5], frame[6], frame[7] = byte(seq>>24), byte(seq>>16), byte(seq>>8), byte(seq)
	if err := wc.write(websocket.BinaryMessage, frame); err != nil {
		return err
	}
	wc.win.Sent(stream, seq, len(frame), frame[1]&TileFlagEndOfFrame != 0)
	return nil
}

// WaitScreen blocks until a new frame of stream may be sent: see ScreenWindow. ErrNotConnected without a tunnel or
// when it drops.
func (l *Link) WaitScreen(ctx context.Context, stream byte) error {
	wc := l.current()
	if wc == nil {
		return ErrNotConnected
	}
	return wc.win.WaitFrame(ctx, stream)
}

// ResetScreen forgets the unacked frames of one stream (its session starts, moves or ends), so a stale count cannot
// hold the new stream back.
func (l *Link) ResetScreen(stream byte) {
	if wc := l.current(); wc != nil {
		wc.win.Reset(stream)
	}
}

// ResetScreenWindow is ResetScreen for every stream.
func (l *Link) ResetScreenWindow() {
	if wc := l.current(); wc != nil {
		wc.win.ResetAll()
	}
}

// UnackedFrames is the number of frames in flight (diagnostics, tests).
func (l *Link) UnackedFrames() int {
	if wc := l.current(); wc != nil {
		return wc.win.unacked()
	}
	return 0
}

// ScreenStats returns what the current connection's window has seen of stream's pictures; zero without a connection.
func (l *Link) ScreenStats(stream byte) ScreenStats {
	if wc := l.current(); wc != nil {
		return wc.win.Stats(stream)
	}
	return ScreenStats{}
}

// AckPeak is ScreenWindow.AckPeak of the current connection's window; zero without a connection.
func (l *Link) AckPeak(stream byte) time.Duration {
	if wc := l.current(); wc != nil {
		return wc.win.AckPeak(stream)
	}
	return 0
}

// LastWelcome returns the last welcome received (nil before the first).
func (l *Link) LastWelcome() *Welcome {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.welcome == nil {
		return nil
	}
	w := *l.welcome
	return &w
}

// Has reports whether the relay listed feature in this welcome.
func (w Welcome) Has(feature string) bool {
	for _, f := range w.Features {
		if f == feature {
			return true
		}
	}
	return false
}

// FeatureAgreed reports whether the CURRENT tunnel is up and its welcome listed feature (the daemon also
// listed it in its hello, which is what makes the relay answer it). False while the tunnel is down.
func (l *Link) FeatureAgreed(feature string) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.cur != nil && l.welcome != nil && l.welcome.Has(feature)
}
