// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package contracttest

import (
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core"
	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/update"
)

// Release-manifest signature: only an ed25519 signature over the exact manifest bytes by one of the compiled-in
// keys is accepted. Vectors: installer/testdata/sign_vectors.json.

type signVectors struct {
	PubkeyB64      string `json:"pubkey_b64"`
	OtherPubkeyB64 string `json:"other_pubkey_b64"`
	Cases          []struct {
		Name     string   `json:"name"`
		Manifest string   `json:"manifest_utf8"`
		Sig      string   `json:"sig_b64"`
		Pubkeys  []string `json:"pubkeys"`
		Verifies bool     `json:"verifies"`
	} `json:"cases"`
}

func loadSignVectors(t *testing.T) signVectors {
	var v signVectors
	loadJSON(t, repoPath(t, "installer/testdata/sign_vectors.json"), &v)
	if len(v.Cases) < 6 {
		t.Fatalf("vector file shrank: %d cases", len(v.Cases))
	}
	return v
}

func (v signVectors) keys(names []string) []ed25519.PublicKey {
	var b64 []string
	for _, n := range names {
		switch n {
		case "pubkey_b64":
			b64 = append(b64, v.PubkeyB64)
		case "other_pubkey_b64":
			b64 = append(b64, v.OtherPubkeyB64)
		}
	}
	return update.ParsePublicKeys(b64...)
}

func TestVerifyManifestVectors(t *testing.T) {
	v := loadSignVectors(t)
	for _, c := range v.Cases {
		t.Run(c.Name, func(t *testing.T) {
			keys := v.keys(c.Pubkeys)
			if len(keys) != len(c.Pubkeys) {
				t.Fatalf("ParsePublicKeys dropped a valid key: %d of %d", len(keys), len(c.Pubkeys))
			}
			err := update.VerifyManifest([]byte(c.Manifest), []byte(c.Sig), keys)
			if c.Verifies && err != nil {
				t.Fatalf("a good manifest must verify: %v", err)
			}
			if !c.Verifies && err == nil {
				t.Fatal("a bad manifest/signature MUST be rejected")
			}
		})
	}
}

func TestVerifyManifestRejectsEverythingWithoutAKey(t *testing.T) {
	v := loadSignVectors(t)
	good := v.Cases[0]
	for name, keys := range map[string][]ed25519.PublicKey{"nil": nil, "empty": {}} {
		if err := update.VerifyManifest([]byte(good.Manifest), []byte(good.Sig), keys); err == nil {
			t.Errorf("%s key list: a manifest must never verify without a compiled-in key (fail closed)", name)
		}
	}
	// invalid key material is skipped, never turned into "accept"
	if got := update.ParsePublicKeys("", "not base64 !!", base64.StdEncoding.EncodeToString([]byte("too short"))); len(got) != 0 {
		t.Errorf("invalid keys must be ignored, got %d", len(got))
	}
	if err := update.VerifyManifest([]byte(good.Manifest), []byte(good.Sig), update.ParsePublicKeys("", "###")); err == nil {
		t.Error("a key list that parsed to nothing must reject")
	}
}

func TestVerifyManifestWrongKeySlotAndRotation(t *testing.T) {
	v := loadSignVectors(t)
	good := v.Cases[0]
	other := update.ParsePublicKeys(v.OtherPubkeyB64)
	if err := update.VerifyManifest([]byte(good.Manifest), []byte(good.Sig), other); err == nil {
		t.Fatal("a signature by key A must not verify under key B only")
	}
	both := update.ParsePublicKeys(v.OtherPubkeyB64, v.PubkeyB64)
	if err := update.VerifyManifest([]byte(good.Manifest), []byte(good.Sig), both); err != nil {
		t.Fatalf("the second slot must be honoured (key rotation): %v", err)
	}
	both = update.ParsePublicKeys(v.PubkeyB64, v.OtherPubkeyB64)
	if err := update.VerifyManifest([]byte(good.Manifest), []byte(good.Sig), both); err != nil {
		t.Fatalf("the first slot must be honoured: %v", err)
	}
}

func TestVerifyManifestByteExactness(t *testing.T) {
	v := loadSignVectors(t)
	good := v.Cases[0]
	keys := update.ParsePublicKeys(v.PubkeyB64)
	m := []byte(good.Manifest)
	mutations := map[string][]byte{
		"trailing newline removed": []byte(strings.TrimRight(good.Manifest, "\n")),
		"extra trailing byte":      append(append([]byte(nil), m...), ' '),
		"canonicalised json":       mustCompact(t, m),
		"one bit flipped":          flip(m, 10),
		"truncated":                m[:len(m)-3],
		"empty":                    nil,
	}
	for name, mm := range mutations {
		if err := update.VerifyManifest(mm, []byte(good.Sig), keys); err == nil {
			t.Errorf("%s: the signature covers the EXACT bytes, this must be rejected", name)
		}
	}
	// the signature is damaged
	sig, _ := base64.StdEncoding.DecodeString(good.Sig)
	badSig := append([]byte(nil), sig...)
	badSig[5] ^= 0x80
	for name, s := range map[string]string{
		"bit flipped":    base64.StdEncoding.EncodeToString(badSig),
		"empty":          "",
		"whitespace":     "  \n",
		"truncated sig":  base64.StdEncoding.EncodeToString(sig[:63]),
		"too long sig":   base64.StdEncoding.EncodeToString(append(append([]byte(nil), sig...), 0)),
		"raw not base64": string(sig),
	} {
		if err := update.VerifyManifest(m, []byte(s), keys); err == nil {
			t.Errorf("signature %s: must be rejected", name)
		}
	}
	// manifest.sig is a file: a trailing newline around the base64 is tolerated, per the API doc
	if err := update.VerifyManifest(m, []byte(good.Sig+"\n"), keys); err != nil {
		t.Errorf("surrounding whitespace in manifest.sig is documented as tolerated: %v", err)
	}
}

func mustCompact(t *testing.T, m []byte) []byte {
	var x any
	if err := json.Unmarshal(m, &x); err != nil {
		t.Fatal(err)
	}
	b, _ := json.Marshal(x)
	return b
}

func flip(b []byte, i int) []byte {
	c := append([]byte(nil), b...)
	c[i] ^= 0x01
	return c
}

func TestNoCompiledInKeyMeansNoKeys(t *testing.T) {
	if update.ReleaseKey1 != "" || update.ReleaseKey2 != "" {
		t.Skip("this test binary was built with release keys")
	}
	if got := update.ReleaseKeys(); len(got) != 0 {
		t.Fatalf("no -X key was compiled in, ReleaseKeys must be empty, got %d", len(got))
	}
	if !errors.Is(update.ErrNoReleaseKey, update.ErrNoReleaseKey) {
		t.Fatal("unreachable")
	}
}

// ---- the updater end to end against a fake /dist ----

type distSrv struct {
	*httptest.Server
	mu           sync.Mutex
	manifest     []byte
	sig          []byte // nil: manifest.sig answers 404
	exe          []byte
	fileFetches  int32
	manifestGets int32
	sigStatus    int
}

func newDist(t *testing.T, manifest, sig, exe []byte) *distSrv {
	d := &distSrv{manifest: manifest, sig: sig, exe: exe}
	mux := http.NewServeMux()
	mux.HandleFunc("/dist/manifest.json", func(w http.ResponseWriter, r *http.Request) {
		atomic.AddInt32(&d.manifestGets, 1)
		d.mu.Lock()
		defer d.mu.Unlock()
		_, _ = w.Write(d.manifest)
	})
	mux.HandleFunc("/dist/manifest.sig", func(w http.ResponseWriter, r *http.Request) {
		d.mu.Lock()
		defer d.mu.Unlock()
		if d.sig == nil {
			http.NotFound(w, r)
			return
		}
		_, _ = w.Write(d.sig)
	})
	mux.HandleFunc("/dist/file", func(w http.ResponseWriter, r *http.Request) {
		atomic.AddInt32(&d.fileFetches, 1)
		d.mu.Lock()
		defer d.mu.Unlock()
		_, _ = w.Write(d.exe)
	})
	d.Server = httptest.NewServer(mux)
	t.Cleanup(d.Close)
	return d
}

type upEnv struct {
	dir      string
	exe      string
	oldBytes []byte
	pub      ed25519.PublicKey
	priv     ed25519.PrivateKey
	restarts []string
	mu       sync.Mutex
}

func newUpEnv(t *testing.T) *upEnv {
	e := &upEnv{dir: t.TempDir(), oldBytes: []byte("OLD-BINARY")}
	e.exe = filepath.Join(e.dir, "it-support.exe")
	if err := os.WriteFile(e.exe, e.oldBytes, 0o755); err != nil {
		t.Fatal(err)
	}
	var err error
	e.pub, e.priv, err = ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	return e
}

func (e *upEnv) manifestFor(version string, exe []byte) []byte {
	sum := sha256.Sum256(exe)
	m := update.Manifest{Version: version, Artifacts: []update.Artifact{{OS: "windows", Arch: "amd64",
		File: "it-support-windows-amd64-" + hex.EncodeToString(sum[:6]) + ".exe", SHA256: hex.EncodeToString(sum[:]), Size: int64(len(exe))}}}
	b, _ := json.MarshalIndent(m, "", "  ")
	return append(b, '\n')
}

func (e *upEnv) sign(manifest []byte) []byte {
	return []byte(base64.StdEncoding.EncodeToString(ed25519.Sign(e.priv, manifest)))
}

func (e *upEnv) updater(t *testing.T, base string, keys []ed25519.PublicKey, gate update.Gate) *update.Updater {
	state := filepath.Join(e.dir, "state")
	if err := link.EnsureStateDir(state); err != nil {
		t.Fatal(err)
	}
	u, err := update.New(update.Config{StateDir: state, ExePath: e.exe,
		BaseURL: func() string { return base }, Keys: keys, Gate: gate,
		Restart: func(r string) { e.mu.Lock(); e.restarts = append(e.restarts, r); e.mu.Unlock() },
		GOOS:    "windows", GOARCH: "amd64", Logf: t.Logf})
	if err != nil {
		t.Fatal(err)
	}
	return u
}

func (e *upEnv) exeBytes(t *testing.T) []byte {
	b, err := os.ReadFile(e.exe)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func (e *upEnv) restartCount() int {
	e.mu.Lock()
	defer e.mu.Unlock()
	return len(e.restarts)
}

func withVersion(t *testing.T, v string) {
	old := core.Version
	core.Version = v
	t.Cleanup(func() { core.Version = old })
}

func TestUpdateSignedManifestIsInstalled(t *testing.T) {
	withVersion(t, "261101-20260101-aaa")
	e := newUpEnv(t)
	newExe := []byte("NEW-BINARY-BYTES")
	man := e.manifestFor("261101-20261110-bbb", newExe)
	d := newDist(t, man, e.sign(man), newExe)
	u := e.updater(t, d.URL, []ed25519.PublicKey{e.pub}, nil)
	res, err := u.CheckNow(t.Context())
	if err != nil || res != update.Installed {
		t.Fatalf("a correctly signed newer manifest must install: res=%v err=%v", res, err)
	}
	if got := e.exeBytes(t); string(got) != string(newExe) {
		t.Fatalf("exe not swapped: %q", got)
	}
	if e.restartCount() != 1 {
		t.Fatalf("Restart must be called once after the swap, got %d", e.restartCount())
	}
}

func TestUpdateUnsignedOrBadlySignedIsNeverInstalled(t *testing.T) {
	withVersion(t, "261101-20260101-aaa")
	_, otherPriv, _ := ed25519.GenerateKey(rand.Reader)
	cases := map[string]func(e *upEnv, man []byte) []byte{
		"missing manifest.sig": func(e *upEnv, man []byte) []byte { return nil },
		"signed by another key": func(e *upEnv, man []byte) []byte {
			return []byte(base64.StdEncoding.EncodeToString(ed25519.Sign(otherPriv, man)))
		},
		"zero signature":           func(e *upEnv, man []byte) []byte { return []byte(base64.StdEncoding.EncodeToString(make([]byte, 64))) },
		"garbage":                  func(e *upEnv, man []byte) []byte { return []byte("***not base64***") },
		"empty signature":          func(e *upEnv, man []byte) []byte { return []byte{} },
		"signature of other bytes": func(e *upEnv, man []byte) []byte { return e.sign(append(append([]byte(nil), man...), '\n')) },
	}
	for name, mk := range cases {
		t.Run(name, func(t *testing.T) {
			e := newUpEnv(t)
			evil := []byte("EVIL-BINARY-BYTES")
			man := e.manifestFor("261101-20261110-bbb", evil)
			d := newDist(t, man, mk(e, man), evil)
			u := e.updater(t, d.URL, []ed25519.PublicKey{e.pub}, nil)
			res, _ := u.CheckNow(t.Context())
			if res == update.Installed {
				t.Fatalf("an update with %s was INSTALLED", name)
			}
			if got := e.exeBytes(t); string(got) != string(e.oldBytes) {
				t.Fatalf("the running exe was modified: %q", got)
			}
			if e.restartCount() != 0 {
				t.Fatal("Restart must not be called")
			}
			if n := atomic.LoadInt32(&d.fileFetches); n != 0 {
				t.Errorf("the artifact must not even be downloaded before the signature is verified (%d fetches)", n)
			}
		})
	}
}

func TestUpdateTamperedManifestWithValidOldSignature(t *testing.T) {
	withVersion(t, "261101-20260101-aaa")
	e := newUpEnv(t)
	good := []byte("GOOD-BINARY")
	evil := []byte("EVIL-BINARY")
	goodMan := e.manifestFor("261101-20261110-bbb", good)
	evilMan := e.manifestFor("261101-20261110-bbb", evil) // attacker swaps the hash, keeps the old signature
	d := newDist(t, evilMan, e.sign(goodMan), evil)
	u := e.updater(t, d.URL, []ed25519.PublicKey{e.pub}, nil)
	if res, _ := u.CheckNow(t.Context()); res == update.Installed {
		t.Fatal("tampered manifest was installed")
	}
	if string(e.exeBytes(t)) != string(e.oldBytes) {
		t.Fatal("exe changed")
	}
}

func TestUpdateWithNoKeyCompiledInNeverInstalls(t *testing.T) {
	if update.ReleaseKey1 != "" || update.ReleaseKey2 != "" {
		t.Skip("built with keys")
	}
	withVersion(t, "261101-20260101-aaa")
	e := newUpEnv(t)
	newExe := []byte("NEW-BINARY-BYTES")
	man := e.manifestFor("261101-20261110-bbb", newExe)
	d := newDist(t, man, e.sign(man), newExe)
	u := e.updater(t, d.URL, nil, nil) // Keys nil: ReleaseKeys(), which is empty in a test build
	res, _ := u.CheckNow(t.Context())
	if res == update.Installed || string(e.exeBytes(t)) != string(e.oldBytes) || e.restartCount() != 0 {
		t.Fatal("with no release key compiled in, no update may ever be installed (fail closed)")
	}
}

func TestUpdateSignedButWrongArtifactBytesIsNotInstalled(t *testing.T) {
	withVersion(t, "261101-20260101-aaa")
	e := newUpEnv(t)
	promised := []byte("PROMISED-BINARY")
	man := e.manifestFor("261101-20261110-bbb", promised)
	d := newDist(t, man, e.sign(man), []byte("SOMETHING-ELSE!"))
	u := e.updater(t, d.URL, []ed25519.PublicKey{e.pub}, nil)
	if res, _ := u.CheckNow(t.Context()); res == update.Installed {
		t.Fatal("a file whose sha256/size differs from the signed manifest was installed")
	}
	if string(e.exeBytes(t)) != string(e.oldBytes) {
		t.Fatal("exe changed")
	}
}

func TestUpdateDeferredWhileASessionIsActive(t *testing.T) {
	withVersion(t, "261101-20260101-aaa")
	e := newUpEnv(t)
	newExe := []byte("NEW-BINARY-BYTES")
	man := e.manifestFor("261101-20261110-bbb", newExe)
	d := newDist(t, man, e.sign(man), newExe)
	busy := update.GateFunc(func() (func(), bool) { return nil, false })
	u := e.updater(t, d.URL, []ed25519.PublicKey{e.pub}, busy)
	res, _ := u.CheckNow(t.Context())
	if res != update.Deferred {
		t.Fatalf("with an active session the update must be Deferred, got %v", res)
	}
	if string(e.exeBytes(t)) != string(e.oldBytes) || e.restartCount() != 0 {
		t.Fatal("exe swapped during a session")
	}
	var released int32
	idle := update.GateFunc(func() (func(), bool) { return func() { atomic.AddInt32(&released, 1) }, true })
	u2 := e.updater(t, d.URL, []ed25519.PublicKey{e.pub}, idle)
	if res, err := u2.CheckNow(t.Context()); res != update.Installed || err != nil {
		t.Fatalf("idle gate: %v %v", res, err)
	}
	if atomic.LoadInt32(&released) < 1 {
		t.Errorf("the gate hold must be released after the swap, releases=%d", released)
	}
}

func TestUpdateAlreadyRunningArtifactIsUpToDate(t *testing.T) {
	withVersion(t, "261101-20261110-bbb")
	e := newUpEnv(t)
	cur := []byte("CURRENT-BINARY-BYTES")
	if err := os.WriteFile(e.exe, cur, 0o755); err != nil {
		t.Fatal(err)
	}
	man := e.manifestFor("261101-20261110-bbb", cur)
	d := newDist(t, man, e.sign(man), cur)
	u := e.updater(t, d.URL, []ed25519.PublicKey{e.pub}, nil)
	if res, _ := u.CheckNow(t.Context()); res != update.UpToDate {
		t.Fatalf("the manifest describes the running binary: UpToDate expected, got %v", res)
	}
	if e.restartCount() != 0 || atomic.LoadInt32(&d.fileFetches) != 0 {
		t.Fatal("nothing to download or restart when up to date")
	}
}

func TestUpdateNextDelayBounds(t *testing.T) {
	if update.DefaultInterval != 6*time.Hour || update.DefaultMaxJitter != 60*time.Minute || update.DefaultMaxStarts != 2 ||
		update.DefaultConfirmWindow != 10*time.Minute {
		t.Fatalf("design constants drifted: %v %v %v %v", update.DefaultInterval, update.DefaultMaxJitter, update.DefaultMaxStarts, update.DefaultConfirmWindow)
	}
}

// installTrial installs a signed update and returns what a restarted service would build next.
func installTrial(t *testing.T) (e *upEnv, d *distSrv, restart func() *update.Updater) {
	withVersion(t, "261101-20260101-aaa")
	e = newUpEnv(t)
	newExe := []byte("NEW-BINARY-BYTES")
	man := e.manifestFor("261101-20261110-bbb", newExe)
	d = newDist(t, man, e.sign(man), newExe)
	if res, err := e.updater(t, d.URL, []ed25519.PublicKey{e.pub}, nil).CheckNow(t.Context()); res != update.Installed {
		t.Fatalf("setup: %v %v", res, err)
	}
	return e, d, func() *update.Updater { return e.updater(t, d.URL, []ed25519.PublicKey{e.pub}, nil) }
}

func TestUpdateTrialRollsBackWhenNeverConfirmed(t *testing.T) {
	e, _, restart := installTrial(t)
	rolled := false
	for start := 1; start <= 4 && !rolled; start++ {
		res, err := restart().Boot()
		if err != nil {
			t.Fatalf("boot %d: %v", start, err)
		}
		switch res {
		case update.BootRolledBack:
			rolled = true
		case update.BootTrial:
		default:
			t.Fatalf("boot %d: an unconfirmed update must be on trial or rolled back, got %v", start, res)
		}
	}
	if !rolled {
		t.Fatal("a new binary that never reached welcome must be rolled back after at most 2 starts")
	}
	if got := e.exeBytes(t); string(got) != string(e.oldBytes) {
		t.Fatalf("rollback must put the previous exe back, got %q", got)
	}
}

func TestUpdateTrialConfirmedOnWelcomeIsKept(t *testing.T) {
	e, _, restart := installTrial(t)
	u := restart()
	if res, err := u.Boot(); err != nil || res != update.BootTrial || !u.OnTrial() {
		t.Fatalf("first start after the swap is a trial: %v %v trial=%v", res, err, u.OnTrial())
	}
	u.Confirm()
	if u.OnTrial() {
		t.Fatal("Confirm ends the trial")
	}
	for i := 0; i < 4; i++ {
		if res, err := restart().Boot(); err != nil || res != update.BootNormal {
			t.Fatalf("after Confirm every start is normal: %v %v", res, err)
		}
	}
	if got := e.exeBytes(t); string(got) != "NEW-BINARY-BYTES" {
		t.Fatalf("confirmed update must stay: %q", got)
	}
}
