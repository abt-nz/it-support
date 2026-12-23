// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package main

import (
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"maps"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/svchost"
	"github.com/abt-nz/it-support/daemon/core/update"
)

func TestStateDirTextsNameThePlace(t *testing.T) {
	const dir = "/data/it-support"
	const aside = "it-support.untrusted-0123456789abcdef"
	const reason = "link.json is owned by S-1-5-21-1"
	moved := stateDirMovedText(dir, link.StateDirResult{MovedTo: []string{aside}, Reason: reason})
	for _, want := range []string{dir, aside, reason} {
		if !strings.Contains(moved, want) {
			t.Errorf("moved text %q lacks %q", moved, want)
		}
	}
	err := fmt.Errorf("%w: access is denied", link.ErrStateDir)
	failed := stateDirFailedText(dir, link.StateDirResult{}, err)
	for _, want := range []string{dir, "access is denied"} {
		if !strings.Contains(failed, want) {
			t.Errorf("failed text %q lacks %q", failed, want)
		}
	}
}

// swappedExe is an exe folder right after a self-update: the new binary in place, the previous one next to it.
func swappedExe(t *testing.T) string {
	t.Helper()
	exe := filepath.Join(t.TempDir(), "it-support.exe")
	writeFile(t, exe, "MZ new")
	writeFile(t, exe+".old", "MZ previous")
	return exe
}

func writeFile(t *testing.T, path, content string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
}

func TestOnTrial(t *testing.T) {
	trial := swappedExe(t)
	plain := filepath.Join(t.TempDir(), "it-support.exe")
	writeFile(t, plain, "MZ new")
	for _, tc := range []struct {
		name    string
		service bool
		exe     string
		key     string
		regErr  error
		want    bool
	}{
		{"self-update", true, trial, "", nil, true},
		{"blank key", true, trial, " \t", nil, true},
		{"manual run", false, trial, "", nil, false},
		{"unknown exe", true, "", "", nil, false},
		{"no previous binary", true, plain, "", nil, false},
		{"install key of an MSI", true, trial, "key", nil, false},
		{"registry not read", true, trial, "", errors.New("access is denied"), false},
	} {
		if got := onTrial(tc.service, tc.exe, tc.key, tc.regErr); got != tc.want {
			t.Errorf("%s: %v, want %v", tc.name, got, tc.want)
		}
	}
}

// Only the previous binary next to the exe makes a trial; what the state directory says does not.
func TestMarksInStateDirDoNotMakeATrial(t *testing.T) {
	exe := filepath.Join(t.TempDir(), "it-support.exe")
	writeFile(t, exe, "MZ new")
	state := t.TempDir()
	writeFile(t, filepath.Join(state, "update_state.json"), `{"pending":{"sha256":"aa","version":"v2","from_sha256":"bb"}}`)
	writeFile(t, filepath.Join(state, "it-support.exe.old"), "MZ previous")
	if onTrial(true, exe, "", nil) {
		t.Error("a trial without a previous binary")
	}
}

func TestTrialRolledBackText(t *testing.T) {
	const dir = "/data/it-support"
	const reason = "link.json is owned by S-1-5-21-1"
	err := fmt.Errorf("%w: %w: %s", link.ErrStateDir, link.ErrStateDirUntrusted, reason)
	text := trialRolledBackText(dir, "2026.12.23", err)
	for _, want := range []string{dir, "2026.12.23", reason, "vulnerable", "possibly compromised", "examined"} {
		if !strings.Contains(text, want) {
			t.Errorf("text %q lacks %q", text, want)
		}
	}
}

// The parts as rollBackTrial joins them: an untrusted directory on trial is left as it is, the previous binary comes
// back and the relay gets one report, whether it takes it or not.
func TestTrialWithUntrustedStateDir(t *testing.T) {
	for _, status := range []int{http.StatusNoContent, http.StatusInternalServerError} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			var reports atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				reports.Add(1)
				_, _ = io.Copy(io.Discard, r.Body)
				w.WriteHeader(status)
			}))
			defer srv.Close()
			exe := swappedExe(t)
			if !onTrial(true, exe, "", nil) {
				t.Fatal("no trial")
			}
			// A key sealed for the whole machine is the finding that exists on every platform.
			key := binary.LittleEndian.AppendUint32(nil, 1)
			key = append(key, 0xd0, 0x8c, 0x9d, 0xdf, 0x01, 0x15, 0xd1, 0x11, 0x8c, 0x7a, 0x00, 0xc0, 0x4f, 0xc2, 0x97, 0xeb)
			key = binary.LittleEndian.AppendUint32(key, 1)
			key = append(key, make([]byte, 16)...)
			key = binary.LittleEndian.AppendUint32(key, 0x4)
			state := t.TempDir()
			writeFile(t, filepath.Join(state, "device_ed25519.key"), string(key))
			writeFile(t, filepath.Join(state, "update_state.json"), `{"pending":{"sha256":"aa"}}`)
			before := stateFiles(t, state)

			cause := link.CheckStateDirOnTrial(state)
			if !errors.Is(cause, link.ErrStateDirUntrusted) {
				t.Fatalf("check: %v", cause)
			}
			var events []uint32
			r := &svchost.TrialRollback{
				Text:     trialRolledBackText(state, "v2", cause),
				Rollback: func() error { return update.RollbackTrial(exe) },
				Report: func(ctx context.Context) error {
					return link.SendUpdateReport(ctx, nil, srv.URL,
						link.UpdateReport{Hostname: "PC-1", Version: "v2", Reason: link.ReasonStateDirUntrusted}, true)
				},
				Event: func(id uint32, _ string) { events = append(events, id) },
			}
			if err := r.Run(context.Background()); !errors.Is(err, svchost.ErrRestart) {
				t.Fatalf("run: %v", err)
			}
			if after := stateFiles(t, state); !maps.Equal(before, after) {
				t.Errorf("state directory changed: %q -> %q", before, after)
			}
			if b, err := os.ReadFile(exe); err != nil || string(b) != "MZ previous" {
				t.Errorf("exe %q %v", b, err)
			}
			if reports.Load() != 1 || len(events) != 1 || events[0] != svchost.EventUpdateRolledBack {
				t.Errorf("reports %d, events %v", reports.Load(), events)
			}
			if onTrial(true, exe, "", nil) {
				t.Error("the previous version would start as a trial")
			}
		})
	}
}

// stateFiles is every file in dir with its content and time of change.
func stateFiles(t *testing.T, dir string) map[string]string {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	m := map[string]string{}
	for _, e := range entries {
		info, err := e.Info()
		if err != nil {
			t.Fatal(err)
		}
		b, err := os.ReadFile(filepath.Join(dir, e.Name()))
		if err != nil {
			t.Fatal(err)
		}
		m[e.Name()] = info.ModTime().String() + " " + string(b)
	}
	return m
}
