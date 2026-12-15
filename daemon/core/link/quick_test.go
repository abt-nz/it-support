// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/brand"
)

// Quick-support parts of the link: the in-memory store, the ticket enrollment and the terminal-error
// policy. (The whole run against a fake relay is in core/quick.)

func TestMemoryStoreKeepsEverythingInMemory(t *testing.T) {
	dir := t.TempDir()
	t.Chdir(dir)
	t.Setenv("HOME", dir)
	t.Setenv(brand.EnvName("STATE_DIR"), filepath.Join(dir, "state"))
	a, err := NewMemoryStore()
	if err != nil {
		t.Fatal(err)
	}
	b, _ := NewMemoryStore()
	ka, regen, err := a.loadOrCreateDeviceKey()
	if err != nil || regen {
		t.Fatalf("key: %v regen=%v", err, regen)
	}
	ka2, _, _ := a.loadOrCreateDeviceKey()
	kb, _, _ := b.loadOrCreateDeviceKey()
	if string(ka) != string(ka2) {
		t.Fatal("the key changes within one store")
	}
	if string(ka) == string(kb) {
		t.Fatal("two stores share a device key")
	}

	// machine id: random, stable, state round-trips
	s1, err := a.loadState()
	if err != nil || !strings.HasPrefix(s1.MachineID, "m_") || len(s1.MachineID) != 2+32 {
		t.Fatalf("state = %+v %v", s1, err)
	}
	s2, _ := a.loadState()
	if s1.MachineID != s2.MachineID {
		t.Fatal("machine id changes between loads")
	}
	s2.PCID, s2.WSURL = "pc_"+strings.Repeat("a", 26), "wss://h/t"
	if err := a.saveState(s2); err != nil {
		t.Fatal(err)
	}
	s3, _ := a.loadState()
	if s3.PCID != s2.PCID || !s3.enrolled() {
		t.Fatalf("state not kept: %+v", s3)
	}
	s3.PCID = "mutated" // a returned copy must not alias the store
	if s4, _ := a.loadState(); s4.PCID != s2.PCID {
		t.Fatal("loadState returns an alias of the stored state")
	}

	// install key semantics (never used by quick, but the interface holds)
	if changed, _ := a.putInstallKey("  "); changed {
		t.Fatal("blank key accepted")
	}
	if changed, _ := a.putInstallKey(" k1 "); !changed || a.installKey() != "k1" {
		t.Fatal("key not stored trimmed")
	}
	if changed, _ := a.putInstallKey("k1"); changed {
		t.Fatal("same key reported as changed")
	}

	entries, _ := os.ReadDir(dir)
	if len(entries) != 0 {
		t.Fatalf("MemoryStore wrote files: %v", entries)
	}
}

func quickRelay(t *testing.T, h http.HandlerFunc) (string, *atomic.Int32) {
	t.Helper()
	var n atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { n.Add(1); h(w, r) }))
	t.Cleanup(srv.Close)
	return srv.URL + "/support", &n
}

func quickReq() quickEnrollRequest {
	return quickEnrollRequest{QuickTicket: "qk_t", Hostname: "PC-1", OS: OSInfo{Name: "Windows 11", Build: "22631"},
		DaemonPubkey: "AAAA", DaemonVersion: "261101-test"}
}

func TestPostQuickEnrollMapsAnswers(t *testing.T) {
	reply := func(status int, body string) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			if status == 429 {
				w.Header().Set("Retry-After", "7")
			}
			w.WriteHeader(status)
			_, _ = w.Write([]byte(body))
		}
	}
	okBody := `{"pc_id":"pc_` + strings.Repeat("b", 26) + `","project_num":1901,"ws_url":"ws://127.0.0.1:1/t","heartbeat_s":20,"quick":true}`
	cases := []struct {
		name   string
		status int
		body   string
		want   error
		isRate bool
	}{
		{"bad ticket", 403, `{"error":"bad_ticket"}`, ErrBadTicket, false},
		{"403 without body", 403, ``, ErrBadTicket, false},
		{"revoked", 403, `{"error":"revoked"}`, ErrRevoked, false},
		{"conflict", 409, `{"error":"pc_exists"}`, ErrPCExists, false},
		{"rate limited", 429, `{}`, nil, true},
		{"no quick flag", 200, strings.Replace(okBody, `,"quick":true`, ``, 1), ErrQuickUnsupported, false},
		{"quick false", 200, strings.Replace(okBody, `"quick":true`, `"quick":false`, 1), ErrQuickUnsupported, false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			base, _ := quickRelay(t, reply(c.status, c.body))
			_, err := postQuickEnroll(context.Background(), http.DefaultClient, base, quickReq(), true)
			if c.isRate {
				var rl *RateLimitedError
				if !errors.As(err, &rl) || rl.RetryAfter != 7*time.Second {
					t.Fatalf("err = %v", err)
				}
				return
			}
			if !errors.Is(err, c.want) {
				t.Fatalf("err = %v, want %v", err, c.want)
			}
		})
	}
	t.Run("ok", func(t *testing.T) {
		base, _ := quickRelay(t, reply(200, okBody))
		st, err := postQuickEnroll(context.Background(), http.DefaultClient, base, quickReq(), true)
		if err != nil || st.PCID != "pc_"+strings.Repeat("b", 26) || st.ProjectNum != "1901" || st.WSURL == "" {
			t.Fatalf("%+v %v", st, err)
		}
	})
	t.Run("bad pc_id", func(t *testing.T) {
		base, _ := quickRelay(t, reply(200, strings.Replace(okBody, "pc_"+strings.Repeat("b", 26), "evil", 1)))
		if _, err := postQuickEnroll(context.Background(), http.DefaultClient, base, quickReq(), true); err == nil {
			t.Fatal("a malformed pc_id was accepted")
		}
	})
	t.Run("plain ws to a real host refused", func(t *testing.T) {
		body := strings.Replace(okBody, "ws://127.0.0.1:1/t", "ws://203.0.113.9/t", 1)
		base, _ := quickRelay(t, reply(200, body))
		if _, err := postQuickEnroll(context.Background(), http.DefaultClient, base, quickReq(), false); err == nil {
			t.Fatal("ws:// to a non-loopback host accepted without AllowInsecure")
		}
	})
}

func TestPostQuickEnrollRefusesBeforeTheNetwork(t *testing.T) {
	base, hits := quickRelay(t, func(w http.ResponseWriter, r *http.Request) {})
	if _, err := postQuickEnroll(context.Background(), http.DefaultClient, base, quickEnrollRequest{}, true); !errors.Is(err, ErrBadTicket) {
		t.Fatalf("empty ticket: %v", err)
	}
	if _, err := postQuickEnroll(context.Background(), http.DefaultClient, "  ", quickReq(), true); !errors.Is(err, ErrNoEnrollURL) {
		t.Fatalf("empty base: %v", err)
	}
	if _, err := postQuickEnroll(context.Background(), http.DefaultClient, "http://203.0.113.9/support", quickReq(), false); err == nil {
		t.Fatal("plain http to a real host accepted")
	}
	if hits.Load() != 0 {
		t.Fatalf("%d requests reached the relay", hits.Load())
	}
}

func TestQuickEnrollBodyOnTheWire(t *testing.T) {
	var got map[string]any
	var path, ct string
	base, _ := quickRelay(t, func(w http.ResponseWriter, r *http.Request) {
		path, ct = r.URL.Path, r.Header.Get("Content-Type")
		_ = json.NewDecoder(r.Body).Decode(&got)
		w.WriteHeader(403)
	})
	_, _ = postQuickEnroll(context.Background(), http.DefaultClient, base, quickReq(), true)
	if path != "/support/enroll" || ct != "application/json" {
		t.Fatalf("%s %s", path, ct)
	}
	if got["quick_ticket"] != "qk_t" || got["hostname"] != "PC-1" || got["daemon_pubkey"] != "AAAA" || got["daemon_version"] != "261101-test" {
		t.Fatalf("body = %v", got)
	}
	if _, has := got["install_key"]; has {
		t.Fatal("install_key in a quick enroll body")
	}
	if _, has := got["machine_id"]; has {
		t.Fatal("machine_id in a quick enroll body")
	}
}

// The install-key path is unchanged: 403 is bad_key, quick:true is not required, no quick fields are sent.
func TestInstallKeyEnrollUnchanged(t *testing.T) {
	var got map[string]any
	okBody := `{"pc_id":"pc_` + strings.Repeat("b", 26) + `","project_num":"1901","ws_url":"ws://127.0.0.1:1/t","heartbeat_s":20}`
	status := 403
	base, _ := quickRelay(t, func(w http.ResponseWriter, r *http.Request) {
		_ = json.NewDecoder(r.Body).Decode(&got)
		w.WriteHeader(status)
		if status == 200 {
			_, _ = w.Write([]byte(okBody))
		} else {
			_, _ = w.Write([]byte(`{"error":"bad_key"}`))
		}
	})
	req := enrollRequest{InstallKey: "ik", MachineID: "m_1", Hostname: "PC", DaemonPubkey: "AAAA", DaemonVersion: "v"}
	if _, err := postEnroll(context.Background(), http.DefaultClient, base, req, true); !errors.Is(err, ErrBadKey) {
		t.Fatalf("403 = %v, want ErrBadKey", err)
	}
	if got["install_key"] != "ik" || got["machine_id"] != "m_1" {
		t.Fatalf("body = %v", got)
	}
	if _, has := got["quick_ticket"]; has {
		t.Fatal("quick_ticket in an install-key enroll")
	}
	status = 200
	if st, err := postEnroll(context.Background(), http.DefaultClient, base, req, true); err != nil || st.PCID == "" {
		t.Fatalf("200 without quick:true must be accepted on the install-key path: %v", err)
	}
	if _, err := postEnroll(context.Background(), http.DefaultClient, base, enrollRequest{}, true); !errors.Is(err, ErrNoInstallKey) {
		t.Fatalf("empty install key: %v", err)
	}
}

func TestValidateEnrollURL(t *testing.T) {
	ok := []string{"https://support.example.com/support", "http://127.0.0.1:8080/support", "http://localhost/support"}
	bad := []string{"", "http://support.example.com/support", "ws://127.0.0.1/x", "ftp://h/x", "/support", "https://"}
	for _, u := range ok {
		if err := ValidateEnrollURL(u, false); err != nil {
			t.Errorf("%q refused: %v", u, err)
		}
	}
	for _, u := range bad {
		if err := ValidateEnrollURL(u, false); err == nil {
			t.Errorf("%q accepted", u)
		}
	}
	if err := ValidateEnrollURL("http://support.example.com/support", true); err != nil {
		t.Errorf("allowInsecure: %v", err)
	}
}

func TestQuickTerminal(t *testing.T) {
	terminal := []error{ErrBadTicket, ErrBadKey, ErrRevoked, ErrPCExists, ErrNoEnrollURL, ErrQuickUnsupported, ErrQuickEnded,
		newReject("revoked"), newReject("auth"), newReject("bad_hello"), newReject("bad_proto"), newReject("unknown_pc"), newReject("replaced"),
		errors.Join(errors.New("wrapped"), ErrBadTicket)}
	for _, e := range terminal {
		if !quickTerminal(e) {
			t.Errorf("%v is not terminal", e)
		}
	}
	transient := []error{nil, errors.New("link: read: EOF"), &RateLimitedError{RetryAfter: time.Second}, newReject("busy"), newReject("capacity"),
		context.DeadlineExceeded}
	for _, e := range transient {
		if quickTerminal(e) {
			t.Errorf("%v is terminal, a quick run must retry it", e)
		}
	}
}
