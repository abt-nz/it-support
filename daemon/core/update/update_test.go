// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package update

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	mrand "math/rand"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// The installer's deterministic vectors (installer/testdata/sign_vectors.json, from sign_manifest.py vectors).
func TestSignVectors(t *testing.T) {
	p := filepath.Join("..", "..", "..", "..", "installer", "testdata", "sign_vectors.json")
	b, err := os.ReadFile(p)
	if err != nil {
		t.Skipf("sign vectors not present: %v", err)
	}
	var v struct {
		PubkeyB64      string `json:"pubkey_b64"`
		OtherPubkeyB64 string `json:"other_pubkey_b64"`
		SeedB64        string `json:"seed_b64"`
		ManifestUTF8   string `json:"manifest_utf8"`
		SigB64         string `json:"sig_b64"`
		Cases          []struct {
			Name         string   `json:"name"`
			ManifestUTF8 string   `json:"manifest_utf8"`
			SigB64       string   `json:"sig_b64"`
			Pubkeys      []string `json:"pubkeys"`
			Verifies     bool     `json:"verifies"`
		} `json:"cases"`
	}
	if err := json.Unmarshal(b, &v); err != nil {
		t.Fatal(err)
	}
	named := map[string]string{"pubkey_b64": v.PubkeyB64, "other_pubkey_b64": v.OtherPubkeyB64}
	if len(v.Cases) < 4 {
		t.Fatalf("only %d cases", len(v.Cases))
	}
	seed, _ := base64.StdEncoding.DecodeString(v.SeedB64)
	if len(seed) == ed25519.SeedSize {
		priv := ed25519.NewKeyFromSeed(seed)
		if got := base64.StdEncoding.EncodeToString(ed25519.Sign(priv, []byte(v.ManifestUTF8))); got != v.SigB64 {
			t.Errorf("Go signature %s != vector %s", got, v.SigB64)
		}
	}
	for _, c := range v.Cases {
		var raw []string
		for _, n := range c.Pubkeys {
			raw = append(raw, named[n])
		}
		keys := ParsePublicKeys(raw...)
		if len(keys) != len(c.Pubkeys) {
			t.Fatalf("%s: key parse", c.Name)
		}
		err := VerifyManifest([]byte(c.ManifestUTF8), []byte(c.SigB64), keys)
		if (err == nil) != c.Verifies {
			t.Errorf("%s: verifies=%v, want %v (err %v)", c.Name, err == nil, c.Verifies, err)
		}
	}
}

func TestVerifyManifestFailsClosed(t *testing.T) {
	pub, priv, _ := ed25519.GenerateKey(rand.Reader)
	m := []byte(`{"version":"x","artifacts":[]}`)
	sig := []byte(base64.StdEncoding.EncodeToString(ed25519.Sign(priv, m)) + "\n")
	if err := VerifyManifest(m, sig, nil); !errors.Is(err, ErrNoReleaseKey) {
		t.Fatalf("no keys: %v", err)
	}
	if got := ParsePublicKeys("", "not base64!", base64.StdEncoding.EncodeToString([]byte("short"))); len(got) != 0 {
		t.Fatal("invalid slots must be ignored")
	}
	if err := VerifyManifest(m, sig, []ed25519.PublicKey{pub}); err != nil {
		t.Fatalf("valid (trailing newline tolerated): %v", err)
	}
	if err := VerifyManifest(m, nil, []ed25519.PublicKey{pub}); !errors.Is(err, ErrBadSignature) {
		t.Fatalf("empty sig: %v", err)
	}
	if err := VerifyManifest(append(m, ' '), sig, []ed25519.PublicKey{pub}); !errors.Is(err, ErrBadSignature) {
		t.Fatalf("modified bytes: %v", err)
	}
	// ReleaseKey slots compiled empty in tests: updates are disabled.
	if len(ReleaseKeys()) != 0 {
		t.Fatal("test binary must not carry release keys")
	}
}

// distServer serves /support/dist/* like the relay's dist.py.
type distServer struct {
	srv        *httptest.Server
	mu         sync.Mutex
	manifest   []byte
	sig        []byte
	files      map[string][]byte
	fileHits   int32
	manifestOK bool
}

func newDist(t *testing.T) *distServer {
	d := &distServer{files: map[string][]byte{}, manifestOK: true}
	mux := http.NewServeMux()
	mux.HandleFunc("/support/dist/manifest.json", func(w http.ResponseWriter, r *http.Request) {
		d.mu.Lock()
		defer d.mu.Unlock()
		if !d.manifestOK {
			http.NotFound(w, r)
			return
		}
		_, _ = w.Write(d.manifest)
	})
	mux.HandleFunc("/support/dist/manifest.sig", func(w http.ResponseWriter, r *http.Request) {
		d.mu.Lock()
		defer d.mu.Unlock()
		if d.sig == nil {
			http.NotFound(w, r)
			return
		}
		_, _ = w.Write(d.sig)
	})
	mux.HandleFunc("/support/dist/file", func(w http.ResponseWriter, r *http.Request) {
		atomic.AddInt32(&d.fileHits, 1)
		d.mu.Lock()
		defer d.mu.Unlock()
		b, ok := d.files[r.URL.Query().Get("name")]
		if !ok {
			http.NotFound(w, r)
			return
		}
		_, _ = w.Write(b)
	})
	d.srv = httptest.NewServer(mux)
	t.Cleanup(d.srv.Close)
	return d
}

func (d *distServer) base() string { return d.srv.URL + "/support" }

func shaHex(b []byte) string { s := sha256.Sum256(b); return hex.EncodeToString(s[:]) }

// publish signs a manifest for body with priv (nil priv = no signature file).
func (d *distServer) publish(t *testing.T, priv ed25519.PrivateKey, version string, body []byte, declaredSHA string) {
	t.Helper()
	name := "it-support-windows-amd64-" + shaHex(body)[:12] + ".exe"
	if declaredSHA == "" {
		declaredSHA = shaHex(body)
	}
	m := fmt.Sprintf("{\n  \"version\": %q,\n  \"artifacts\": [\n    {\"os\": \"windows\", \"arch\": \"amd64\", \"file\": %q, \"sha256\": %q, \"size\": %d}\n  ]\n}\n",
		version, name, declaredSHA, len(body))
	d.mu.Lock()
	defer d.mu.Unlock()
	d.manifest = []byte(m)
	d.files[name] = body
	d.sig = nil
	if priv != nil {
		d.sig = []byte(base64.StdEncoding.EncodeToString(ed25519.Sign(priv, d.manifest)))
	}
}

type fixture struct {
	dir, exe string
	d        *distServer
	pub      ed25519.PublicKey
	priv     ed25519.PrivateKey
	restarts chan string
	busy     atomic.Bool
	now      time.Time
	nowMu    sync.Mutex
}

var oldBinary = []byte("MZ old binary v1")
var newBinary = []byte("MZ new binary v2 -- signed")

func newFixture(t *testing.T) *fixture {
	f := &fixture{dir: t.TempDir(), d: newDist(t), restarts: make(chan string, 8), now: time.Unix(1_800_000_000, 0)}
	f.exe = filepath.Join(f.dir, "it-support.exe")
	if err := os.WriteFile(f.exe, oldBinary, 0o755); err != nil {
		t.Fatal(err)
	}
	f.pub, f.priv, _ = ed25519.GenerateKey(rand.Reader)
	return f
}

func (f *fixture) clock() time.Time {
	f.nowMu.Lock()
	defer f.nowMu.Unlock()
	return f.now
}

func (f *fixture) advance(d time.Duration) {
	f.nowMu.Lock()
	defer f.nowMu.Unlock()
	f.now = f.now.Add(d)
}

func (f *fixture) updater(t *testing.T, mut ...func(*Config)) *Updater {
	t.Helper()
	cfg := Config{
		StateDir: f.dir, ExePath: f.exe, BaseURL: f.d.base, Keys: []ed25519.PublicKey{f.pub},
		Gate: GateFunc(func() (func(), bool) {
			if f.busy.Load() {
				return nil, false
			}
			return func() {}, true
		}),
		Restart: func(r string) { f.restarts <- r },
		Logf:    safeLogf(t), GOOS: "windows", GOARCH: "amd64", Now: f.clock,
	}
	for _, m := range mut {
		m(&cfg)
	}
	u, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	return u
}

// safeLogf drops lines logged after the test ended (cleanup goroutines outlive a test).
func safeLogf(t *testing.T) func(string, ...any) {
	var mu sync.Mutex
	done := false
	t.Cleanup(func() { mu.Lock(); done = true; mu.Unlock() })
	return func(format string, args ...any) {
		mu.Lock()
		defer mu.Unlock()
		if !done {
			t.Logf(format, args...)
		}
	}
}

func readFile(t *testing.T, p string) []byte {
	t.Helper()
	b, err := os.ReadFile(p)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func assertExe(t *testing.T, f *fixture, want []byte) {
	t.Helper()
	if got := readFile(t, f.exe); !bytes.Equal(got, want) {
		t.Fatalf("exe = %q, want %q", got, want)
	}
}

func exists(p string) bool { _, err := os.Stat(p); return err == nil }

func TestInstallTrialConfirm(t *testing.T) {
	f := newFixture(t)
	f.d.publish(t, f.priv, "261101-20261110-120000-abc1234", newBinary, "")
	u := f.updater(t)
	res, err := u.CheckNow(context.Background())
	if err != nil || res != Installed {
		t.Fatalf("CheckNow = %v, %v", res, err)
	}
	assertExe(t, f, newBinary)
	if !bytes.Equal(readFile(t, oldPath(f.exe)), oldBinary) {
		t.Fatal(".old must hold the previous binary")
	}
	if r := <-f.restarts; r == "" {
		t.Fatal("restart reason")
	}
	// The new binary starts: trial.
	u2 := f.updater(t)
	if res, err := u2.Boot(); res != BootTrial || err != nil {
		t.Fatalf("Boot = %v, %v", res, err)
	}
	if !u2.OnTrial() {
		t.Fatal("trial")
	}
	if res, _ := u2.CheckNow(context.Background()); res != Skipped {
		t.Fatalf("no new update during a trial, got %v", res)
	}
	u2.Confirm()
	if u2.OnTrial() {
		t.Fatal("confirm")
	}
	deadline := time.Now().Add(5 * time.Second)
	for exists(oldPath(f.exe)) && time.Now().Before(deadline) {
		time.Sleep(20 * time.Millisecond)
	}
	if exists(oldPath(f.exe)) {
		t.Fatal(".old not cleaned after confirm")
	}
	// A fresh start after confirm is a normal boot; the same manifest is now up to date.
	u3 := f.updater(t)
	if res, _ := u3.Boot(); res != BootNormal {
		t.Fatalf("boot after confirm: %v", res)
	}
	if res, err := u3.CheckNow(context.Background()); res != UpToDate || err != nil {
		t.Fatalf("up to date: %v %v", res, err)
	}
}

func TestNeverSwapWithoutValidSignature(t *testing.T) {
	_, otherPriv, _ := ed25519.GenerateKey(rand.Reader)
	cases := map[string]func(f *fixture){
		"unsigned":  func(f *fixture) { f.d.publish(t, nil, "v2", newBinary, "") },
		"wrong_key": func(f *fixture) { f.d.publish(t, otherPriv, "v2", newBinary, "") },
		"tampered_after": func(f *fixture) {
			f.d.publish(t, f.priv, "v2", newBinary, "")
			f.d.mu.Lock()
			f.d.manifest = bytes.Replace(f.d.manifest, []byte("v2"), []byte("v3"), 1)
			f.d.mu.Unlock()
		},
		"garbage_sig": func(f *fixture) {
			f.d.publish(t, f.priv, "v2", newBinary, "")
			f.d.mu.Lock()
			f.d.sig = []byte("***")
			f.d.mu.Unlock()
		},
	}
	for name, setup := range cases {
		t.Run(name, func(t *testing.T) {
			f := newFixture(t)
			setup(f)
			u := f.updater(t)
			res, err := u.CheckNow(context.Background())
			if res == Installed || err == nil {
				t.Fatalf("installed without a valid signature: %v %v", res, err)
			}
			assertExe(t, f, oldBinary)
			if exists(stagedPath(f.exe)) || atomic.LoadInt32(&f.d.fileHits) != 0 {
				t.Fatal("nothing may be downloaded before the signature verifies")
			}
			if len(f.restarts) != 0 {
				t.Fatal("restart without an install")
			}
		})
	}
	// No compiled-in key at all.
	f := newFixture(t)
	f.d.publish(t, f.priv, "v2", newBinary, "")
	u := f.updater(t, func(c *Config) { c.Keys = []ed25519.PublicKey{} })
	if res, err := u.CheckNow(context.Background()); res == Installed || !errors.Is(err, ErrNoReleaseKey) {
		t.Fatalf("no keys: %v %v", res, err)
	}
	assertExe(t, f, oldBinary)
}

func TestShaMismatchNotInstalled(t *testing.T) {
	f := newFixture(t)
	// Signed manifest, but the served file does not match its sha256.
	f.d.publish(t, f.priv, "v2", newBinary, shaHex([]byte("something else")))
	u := f.updater(t)
	if res, err := u.CheckNow(context.Background()); res == Installed || err == nil {
		t.Fatalf("installed a file with the wrong hash: %v %v", res, err)
	}
	assertExe(t, f, oldBinary)
	if exists(stagedPath(f.exe)) || exists(stagedPath(f.exe)+".tmp") {
		t.Fatal("unverified file left staged")
	}
}

func TestDeferredWhileSessionActive(t *testing.T) {
	f := newFixture(t)
	f.d.publish(t, f.priv, "v2", newBinary, "")
	f.busy.Store(true)
	u := f.updater(t)
	if res, err := u.CheckNow(context.Background()); res != Deferred || err != nil {
		t.Fatalf("busy: %v %v", res, err)
	}
	if atomic.LoadInt32(&f.d.fileHits) != 0 {
		t.Fatal("downloaded during a session")
	}
	assertExe(t, f, oldBinary)

	// A session starts between the download and the swap: the verified staged file waits.
	calls := int32(0)
	u = f.updater(t, func(c *Config) {
		c.Gate = GateFunc(func() (func(), bool) {
			if atomic.AddInt32(&calls, 1) == 2 {
				return nil, false
			}
			return func() {}, true
		})
	})
	if res, err := u.CheckNow(context.Background()); res != Deferred || err != nil {
		t.Fatalf("busy at swap: %v %v", res, err)
	}
	assertExe(t, f, oldBinary)
	if !exists(stagedPath(f.exe)) {
		t.Fatal("verified staged file should be kept for the retry")
	}
	hits := atomic.LoadInt32(&f.d.fileHits)
	if res, err := u.CheckNow(context.Background()); res != Installed || err != nil {
		t.Fatalf("retry: %v %v", res, err)
	}
	if atomic.LoadInt32(&f.d.fileHits) != hits {
		t.Fatal("the staged file should be reused, not downloaded again")
	}
	assertExe(t, f, newBinary)
}

func installForTrial(t *testing.T, f *fixture) {
	t.Helper()
	f.d.publish(t, f.priv, "v2", newBinary, "")
	if res, err := f.updater(t).CheckNow(context.Background()); res != Installed || err != nil {
		t.Fatalf("install: %v %v", res, err)
	}
	<-f.restarts
}

func TestRollbackAfterTwoFailedStarts(t *testing.T) {
	f := newFixture(t)
	installForTrial(t, f)
	for i := 1; i <= DefaultMaxStarts; i++ {
		if res, err := f.updater(t).Boot(); res != BootTrial || err != nil {
			t.Fatalf("start %d: %v %v", i, res, err)
		}
	}
	if res, err := f.updater(t).Boot(); res != BootRolledBack || err != nil {
		t.Fatalf("third start: %v %v", res, err)
	}
	assertExe(t, f, oldBinary)
	// The old binary runs again and does not re-install the rolled-back sha right away.
	u := f.updater(t)
	if res, _ := u.Boot(); res != BootNormal {
		t.Fatalf("boot after rollback: %v", res)
	}
	if res, err := u.CheckNow(context.Background()); res != Skipped || err != nil {
		t.Fatalf("bad sha retried: %v %v", res, err)
	}
	f.advance(badRetryAfter + time.Minute)
	if res, err := u.CheckNow(context.Background()); res != Installed || err != nil {
		t.Fatalf("bad sha after %s: %v %v", badRetryAfter, res, err)
	}
}

func TestRollbackAfterConfirmWindow(t *testing.T) {
	f := newFixture(t)
	installForTrial(t, f)
	f.advance(DefaultConfirmWindow + time.Second)
	if res, err := f.updater(t).Boot(); res != BootRolledBack || err != nil {
		t.Fatalf("boot past the window: %v %v", res, err)
	}
	assertExe(t, f, oldBinary)
}

func TestWatchdogRollsBackWithoutWelcome(t *testing.T) {
	f := newFixture(t)
	installForTrial(t, f)
	u := f.updater(t, func(c *Config) { c.ConfirmWindow = 300 * time.Millisecond; c.Now = time.Now })
	// Trial state was written with the fixture clock; rewrite swapped_at to real time.
	u.st.Pending.SwappedAt = time.Now()
	if res, err := u.Boot(); res != BootTrial || err != nil {
		t.Fatalf("boot: %v %v", res, err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { _ = u.Run(ctx) }()
	select {
	case r := <-f.restarts:
		if r != "rollback: no welcome" {
			t.Fatalf("restart reason %q", r)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("watchdog did not roll back")
	}
	assertExe(t, f, oldBinary)
}

func TestConfirmBeforeWatchdog(t *testing.T) {
	f := newFixture(t)
	installForTrial(t, f)
	u := f.updater(t, func(c *Config) { c.ConfirmWindow = 300 * time.Millisecond; c.Now = time.Now })
	u.st.Pending.SwappedAt = time.Now()
	if res, _ := u.Boot(); res != BootTrial {
		t.Fatal("trial")
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { _ = u.Run(ctx) }()
	u.Confirm()
	time.Sleep(600 * time.Millisecond)
	if len(f.restarts) != 0 {
		t.Fatal("confirmed update rolled back")
	}
	assertExe(t, f, newBinary)
}

func TestReinstalledExeDropsTrial(t *testing.T) {
	f := newFixture(t)
	installForTrial(t, f)
	// An MSI reinstall puts a different exe in place before the next start.
	if err := os.WriteFile(f.exe, []byte("MZ msi reinstall"), 0o755); err != nil {
		t.Fatal(err)
	}
	u := f.updater(t)
	if res, err := u.Boot(); res != BootNormal || err != nil {
		t.Fatalf("boot: %v %v", res, err)
	}
	if u.st.Pending != nil {
		t.Fatal("pending trial must be dropped")
	}
	assertExe(t, f, []byte("MZ msi reinstall"))
}

func TestHintTriggersCheck(t *testing.T) {
	f := newFixture(t)
	f.d.publish(t, f.priv, "v2", newBinary, "")
	u := f.updater(t, func(c *Config) { c.Interval = time.Hour })
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { _ = u.Run(ctx) }()
	u.Hint()
	select {
	case <-f.restarts:
	case <-time.After(5 * time.Second):
		t.Fatal("hint did not trigger an install")
	}
	assertExe(t, f, newBinary)
}

func TestNextDelayJitter(t *testing.T) {
	rnd := mrand.New(mrand.NewSource(1))
	for i := 0; i < 1000; i++ {
		d := NextDelay(DefaultInterval, DefaultMaxJitter, rnd)
		if d < DefaultInterval || d > DefaultInterval+DefaultMaxJitter {
			t.Fatalf("delay %s out of [6h, 7h]", d)
		}
	}
	if NextDelay(time.Hour, 0, rnd) != time.Hour {
		t.Fatal("no jitter")
	}
}

func TestManifestArtifactValidation(t *testing.T) {
	m, err := parseManifest([]byte(`{"version":"v","artifacts":[{"os":"windows","arch":"amd64","file":"../evil.exe","sha256":"` + shaHex(nil) + `","size":1}]}`))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := m.artifactFor("windows", "amd64"); !errors.Is(err, ErrBadManifest) {
		t.Fatalf("path traversal in file name accepted: %v", err)
	}
	if a, err := m.artifactFor("linux", "amd64"); a != nil || err != nil {
		t.Fatal("no artifact for linux expected")
	}
	if _, err := parseManifest([]byte(`{"artifacts":[]}`)); err == nil {
		t.Fatal("manifest without version accepted")
	}
}
