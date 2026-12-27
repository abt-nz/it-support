// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package update

import (
	"context"
	"crypto/ed25519"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math/rand"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/core"
)

// Defaults: a check every 6 h plus 0–60 min jitter so a mass install does not hit the relay
// at once; a new binary gets at most 2 starts and 10 minutes to reach welcome before it is rolled back.
const (
	DefaultInterval      = 6 * time.Hour
	DefaultMaxJitter     = 60 * time.Minute
	DefaultDeferRetry    = time.Minute
	DefaultConfirmWindow = 10 * time.Minute
	DefaultMaxStarts     = 2
	badRetryAfter        = 24 * time.Hour // a rolled-back sha is not tried again for this long

	manifestTimeout = 30 * time.Second
	downloadTimeout = 10 * time.Minute
	stateFileName   = "update_state.json"
)

// Gate lets the session layer block new sessions while a swap runs. HoldIdle returns ok=false when a
// session is active (the update is deferred); otherwise it holds new sessions off until release.
type Gate interface {
	HoldIdle() (release func(), ok bool)
}

// GateFunc adapts a function to Gate.
type GateFunc func() (func(), bool)

func (f GateFunc) HoldIdle() (func(), bool) { return f() }

// Config configures an Updater.
type Config struct {
	StateDir string // holds update_state.json (link.DefaultStateDir())
	ExePath  string // the running executable; os.Executable() when empty
	// BaseURL returns the relay base (link.EnrollURL(): no trailing slash); /dist/* lives under it.
	BaseURL func() string
	Keys    []ed25519.PublicKey // ReleaseKeys() when nil
	Gate    Gate                // nil: always idle (tests, CLI)
	// Restart is called after a successful swap or rollback. It must make the process exit with a
	// non-zero code so the SCM recovery action starts the binary now at ExePath. When it returns, the
	// Updater keeps running (tests).
	Restart    func(reason string)
	HTTPClient *http.Client
	Logf       func(format string, args ...any)
	// Version is the running build's stamp, the anti-rollback floor (version.go); core.Version when empty.
	Version string
	GOOS    string // runtime.GOOS when empty
	GOARCH  string // runtime.GOARCH when empty

	Interval      time.Duration
	MaxJitter     time.Duration
	DeferRetry    time.Duration
	ConfirmWindow time.Duration
	MaxStarts     int
	Now           func() time.Time
}

// trialState is the update on trial: written BEFORE the swap, cleared by the first welcome.
type trialState struct {
	SHA256    string    `json:"sha256"`
	Version   string    `json:"version"`
	FromSHA   string    `json:"from_sha256"`
	SwappedAt time.Time `json:"swapped_at"`
	Starts    int       `json:"starts"`
}

type persisted struct {
	Pending *trialState `json:"pending,omitempty"`
	BadSHA  string      `json:"bad_sha256,omitempty"`
	BadAt   time.Time   `json:"bad_at,omitempty"`
}

// BootResult tells the caller what Boot did.
type BootResult int

const (
	BootNormal     BootResult = iota // no update on trial
	BootTrial                        // this binary is an update on trial: Confirm() on welcome
	BootRolledBack                   // the previous binary is back in place: exit non-zero now
)

// Updater runs the update checks and the trial watchdog.
type Updater struct {
	cfg  Config
	path string

	mu       sync.Mutex
	st       persisted
	trial    bool
	deadline time.Time
	hint     chan struct{}
	warned   bool
	selfSHA  string
}

// New validates cfg and loads the persisted state.
func New(cfg Config) (*Updater, error) {
	if cfg.StateDir == "" {
		return nil, errors.New("update: empty state dir")
	}
	if cfg.ExePath == "" {
		exe, err := os.Executable()
		if err != nil {
			return nil, fmt.Errorf("update: locate executable: %w", err)
		}
		cfg.ExePath = exe
	}
	if cfg.Keys == nil {
		cfg.Keys = ReleaseKeys()
	}
	if cfg.Logf == nil {
		cfg.Logf = log.Printf
	}
	if cfg.HTTPClient == nil {
		cfg.HTTPClient = &http.Client{Transport: &http.Transport{
			Proxy: http.ProxyFromEnvironment, TLSClientConfig: &tls.Config{MinVersion: tls.VersionTLS12}}}
	}
	if cfg.Version == "" {
		cfg.Version = core.Version
	}
	if cfg.GOOS == "" {
		cfg.GOOS = runtime.GOOS
	}
	if cfg.GOARCH == "" {
		cfg.GOARCH = runtime.GOARCH
	}
	if cfg.Interval <= 0 {
		cfg.Interval = DefaultInterval
	}
	if cfg.MaxJitter < 0 {
		cfg.MaxJitter = 0
	} else if cfg.MaxJitter == 0 {
		cfg.MaxJitter = DefaultMaxJitter
	}
	if cfg.DeferRetry <= 0 {
		cfg.DeferRetry = DefaultDeferRetry
	}
	if cfg.ConfirmWindow <= 0 {
		cfg.ConfirmWindow = DefaultConfirmWindow
	}
	if cfg.MaxStarts <= 0 {
		cfg.MaxStarts = DefaultMaxStarts
	}
	if cfg.Now == nil {
		cfg.Now = time.Now
	}
	u := &Updater{cfg: cfg, path: filepath.Join(cfg.StateDir, stateFileName), hint: make(chan struct{}, 1)}
	if b, err := os.ReadFile(u.path); err == nil {
		_ = json.Unmarshal(b, &u.st) // a broken file reads as "no update on trial"
	}
	return u, nil
}

func (u *Updater) saveLocked() error {
	b, err := json.MarshalIndent(u.st, "", "  ")
	if err != nil {
		return err
	}
	tmp := u.path + ".tmp"
	if err := os.WriteFile(tmp, b, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, u.path)
}

// Boot runs first thing at service start. It counts the starts of an update on trial and rolls it back
// after MaxStarts starts or ConfirmWindow without welcome; outside a trial it removes old debris.
func (u *Updater) Boot() (BootResult, error) {
	u.mu.Lock()
	defer u.mu.Unlock()
	exe := u.cfg.ExePath
	p := u.st.Pending
	if p == nil {
		cleanupLeftovers(exe, u.cfg.Logf)
		return BootNormal, nil
	}
	self, err := sha256OfFile(exe)
	if err != nil {
		return BootNormal, fmt.Errorf("update: hash own executable: %w", err)
	}
	if self != p.SHA256 {
		// Not the binary on trial: the swap never happened, the new version put the previous one back before it read this
		// file, or an MSI (re)install replaced the exe.
		u.cfg.Logf("update: pending %s is not the running binary; trial dropped", p.Version)
		u.st.Pending = nil
		if self == p.FromSHA { // the previous binary is back without a record of it: not at once again
			u.st.BadSHA, u.st.BadAt = p.SHA256, u.cfg.Now()
		}
		err := u.saveLocked()
		cleanupLeftovers(exe, u.cfg.Logf)
		return BootNormal, err
	}
	p.Starts++
	now := u.cfg.Now()
	elapsed := now.Sub(p.SwappedAt)
	if p.Starts > u.cfg.MaxStarts || elapsed > u.cfg.ConfirmWindow {
		reason := fmt.Sprintf("start %d, %s since the swap, no welcome", p.Starts, elapsed.Round(time.Second))
		return u.rollbackLocked(reason)
	}
	if err := u.saveLocked(); err != nil {
		return BootTrial, err
	}
	u.trial = true
	u.deadline = p.SwappedAt.Add(u.cfg.ConfirmWindow)
	if elapsed < 0 { // the clock went backwards: give the full window from now
		u.deadline = now.Add(u.cfg.ConfirmWindow)
	}
	u.cfg.Logf("update: %s on trial (start %d of %d), confirm by %s", p.Version, p.Starts, u.cfg.MaxStarts, u.deadline.Format(time.RFC3339))
	return BootTrial, nil
}

func (u *Updater) rollbackLocked(reason string) (BootResult, error) {
	p := u.st.Pending
	u.trial = false
	u.st.Pending = nil
	if p != nil {
		u.st.BadSHA, u.st.BadAt = p.SHA256, u.cfg.Now()
	}
	if err := rollbackExecutable(u.cfg.ExePath); err != nil {
		// Nothing to roll back to: keep running this binary rather than leave no service at all.
		u.cfg.Logf("update: rollback (%s) failed: %v; keeping the current binary", reason, err)
		return BootNormal, errors.Join(err, u.saveLocked())
	}
	u.cfg.Logf("update: rolled back %s (%s)", p.Version, reason)
	return BootRolledBack, u.saveLocked()
}

// Confirm ends a trial: call it on every welcome (it is a no-op outside a trial).
func (u *Updater) Confirm() {
	u.mu.Lock()
	defer u.mu.Unlock()
	if !u.trial {
		return
	}
	u.trial = false
	if p := u.st.Pending; p != nil {
		u.cfg.Logf("update: %s confirmed by welcome", p.Version)
	}
	u.st.Pending = nil
	if err := u.saveLocked(); err != nil {
		u.cfg.Logf("update: save state: %v", err)
	}
	cleanupLeftovers(u.cfg.ExePath, u.cfg.Logf)
}

// OnTrial reports whether this binary is an unconfirmed update.
func (u *Updater) OnTrial() bool {
	u.mu.Lock()
	defer u.mu.Unlock()
	return u.trial
}

// Hint schedules a check soon (welcome.update was non-null). The hint is unsigned and only a trigger.
func (u *Updater) Hint() {
	select {
	case u.hint <- struct{}{}:
	default:
	}
}

// NextDelay is the wait before the next periodic check: interval plus a uniform jitter in [0, maxJitter].
func NextDelay(interval, maxJitter time.Duration, rnd *rand.Rand) time.Duration {
	if maxJitter <= 0 {
		return interval
	}
	return interval + time.Duration(rnd.Int63n(int64(maxJitter)+1))
}

// Run drives the periodic checks, the hints, the deferral and the trial watchdog until ctx ends.
func (u *Updater) Run(ctx context.Context) error {
	rnd := rand.New(rand.NewSource(time.Now().UnixNano()))
	periodic := time.NewTimer(NextDelay(u.cfg.Interval, u.cfg.MaxJitter, rnd))
	defer periodic.Stop()
	retry := time.NewTimer(time.Hour)
	retry.Stop()
	defer retry.Stop()

	var watchdog <-chan time.Time
	u.mu.Lock()
	if u.trial {
		wd := time.NewTimer(time.Until(u.deadline))
		defer wd.Stop()
		watchdog = wd.C
	}
	u.mu.Unlock()

	run := func() {
		res, err := u.CheckNow(ctx)
		switch {
		case err != nil:
			u.cfg.Logf("update: check failed: %v", err)
		case res == Deferred:
			retry.Reset(u.cfg.DeferRetry)
		}
	}
	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-watchdog:
			watchdog = nil
			u.mu.Lock()
			if u.trial {
				res, err := u.rollbackLocked(fmt.Sprintf("no welcome within %s", u.cfg.ConfirmWindow))
				u.mu.Unlock()
				if err != nil {
					u.cfg.Logf("update: %v", err)
				}
				if res == BootRolledBack && u.cfg.Restart != nil {
					u.cfg.Restart("rollback: no welcome")
				}
				continue
			}
			u.mu.Unlock()
		case <-periodic.C:
			periodic.Reset(NextDelay(u.cfg.Interval, u.cfg.MaxJitter, rnd))
			run()
		case <-u.hint:
			run()
		case <-retry.C:
			run()
		}
	}
}

// CheckResult is the outcome of one check.
type CheckResult int

const (
	UpToDate  CheckResult = iota // nothing to do (also: no artifact for this OS, no base URL)
	Deferred                     // a session is active; retried after DeferRetry
	Skipped                      // trial in progress, or this sha was rolled back recently
	Installed                    // swapped; Restart was called
)

func (u *Updater) get(ctx context.Context, url string, limit int64, timeout time.Duration) ([]byte, error) {
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, err
	}
	resp, err := u.cfg.HTTPClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("update: GET %s: HTTP %d", req.URL.Path, resp.StatusCode)
	}
	b, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if err != nil {
		return nil, err
	}
	if int64(len(b)) > limit {
		return nil, fmt.Errorf("update: %s larger than %d bytes", req.URL.Path, limit)
	}
	return b, nil
}

// fetchVerified downloads manifest.json + manifest.sig and returns the manifest ONLY when the signature
// verifies against a compiled-in release key.
func (u *Updater) fetchVerified(ctx context.Context, base string) (*Manifest, error) {
	raw, err := u.get(ctx, base+"/dist/manifest.json", 1<<20, manifestTimeout)
	if err != nil {
		return nil, err
	}
	sig, err := u.get(ctx, base+"/dist/manifest.sig", 4<<10, manifestTimeout)
	if err != nil {
		return nil, err
	}
	if err := VerifyManifest(raw, sig, u.cfg.Keys); err != nil {
		return nil, err
	}
	return parseManifest(raw)
}

// CheckNow runs one check: verify the signed manifest, download and verify the artifact, then swap while
// no session is active. Any verification failure means "retry later", never "install anyway".
func (u *Updater) CheckNow(ctx context.Context) (CheckResult, error) {
	if len(u.cfg.Keys) == 0 {
		u.mu.Lock()
		warned := u.warned
		u.warned = true
		u.mu.Unlock()
		if !warned {
			u.cfg.Logf("update: %v", ErrNoReleaseKey)
		}
		return UpToDate, ErrNoReleaseKey
	}
	if u.OnTrial() {
		return Skipped, nil // a new update waits until this one is confirmed
	}
	base := ""
	if u.cfg.BaseURL != nil {
		base = strings.TrimRight(strings.TrimSpace(u.cfg.BaseURL()), "/")
	}
	if base == "" {
		return UpToDate, nil
	}
	if !u.idleNow() {
		return Deferred, nil
	}
	m, err := u.fetchVerified(ctx, base)
	if err != nil {
		return UpToDate, err
	}
	a, err := m.artifactFor(u.cfg.GOOS, u.cfg.GOARCH)
	if err != nil || a == nil {
		return UpToDate, err
	}
	exe := u.cfg.ExePath
	self, err := sha256OfFile(exe)
	if err != nil {
		return UpToDate, fmt.Errorf("update: hash own executable: %w", err)
	}
	if self == a.SHA256 {
		return UpToDate, nil
	}
	// Signed is not enough: an older signed release is a valid manifest too (anti-rollback).
	if err := checkNotDowngrade(u.cfg.Version, m.Version); err != nil {
		return Skipped, err
	}
	u.mu.Lock()
	recentlyBad := u.st.BadSHA == a.SHA256 && u.cfg.Now().Sub(u.st.BadAt) < badRetryAfter
	u.mu.Unlock()
	if recentlyBad {
		return Skipped, nil
	}
	dl := base + "/dist/file?name=" + url.QueryEscape(a.File) + "&v=" + a.SHA256
	dctx, cancel := context.WithTimeout(ctx, downloadTimeout)
	staged, err := stage(dctx, u.cfg.HTTPClient, dl, exe, a)
	cancel()
	if err != nil {
		return UpToDate, err
	}
	release, ok := u.holdIdle()
	if !ok {
		return Deferred, nil // keep the verified staged file; the retry reuses it
	}
	defer release()
	// The staged file is re-hashed right before the swap: it sat on disk while the gate was busy.
	if sha, err := sha256OfFile(staged); err != nil || sha != a.SHA256 {
		_ = os.Remove(staged)
		return UpToDate, fmt.Errorf("update: staged file changed before the swap")
	}
	u.mu.Lock()
	u.st.Pending = &trialState{SHA256: a.SHA256, Version: m.Version, FromSHA: self, SwappedAt: u.cfg.Now()}
	if err := u.saveLocked(); err != nil {
		u.st.Pending = nil
		u.mu.Unlock()
		return UpToDate, fmt.Errorf("update: save trial state: %w", err)
	}
	if err := swapExecutable(exe, staged); err != nil {
		u.st.Pending = nil
		_ = u.saveLocked()
		u.mu.Unlock()
		return UpToDate, err
	}
	u.mu.Unlock()
	u.cfg.Logf("update: installed %s (sha %.12s…); restarting", m.Version, a.SHA256)
	if u.cfg.Restart != nil {
		u.cfg.Restart("update to " + m.Version)
	}
	return Installed, nil
}

func (u *Updater) idleNow() bool {
	release, ok := u.holdIdle()
	if ok {
		release()
	}
	return ok
}

func (u *Updater) holdIdle() (func(), bool) {
	if u.cfg.Gate == nil {
		return func() {}, true
	}
	release, ok := u.cfg.Gate.HoldIdle()
	if release == nil {
		release = func() {}
	}
	return release, ok
}
