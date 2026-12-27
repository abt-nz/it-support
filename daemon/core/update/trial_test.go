// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package update

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestPreviousBinary(t *testing.T) {
	for _, tc := range []struct {
		name string
		make func(old string) error
		want bool
	}{
		{"none", func(string) error { return nil }, false},
		{"file", func(old string) error { return os.WriteFile(old, oldBinary, 0o755) }, true},
		{"empty file", func(old string) error { return os.WriteFile(old, nil, 0o755) }, false},
		{"directory", func(old string) error { return os.MkdirAll(filepath.Join(old, "x"), 0o755) }, false},
		{"symlink", func(old string) error {
			target := old + "-target"
			if err := os.WriteFile(target, oldBinary, 0o755); err != nil {
				return err
			}
			return os.Symlink(target, old)
		}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			exe := filepath.Join(t.TempDir(), "it-support.exe")
			if err := tc.make(oldPath(exe)); err != nil {
				t.Fatal(err)
			}
			if got := PreviousBinary(exe); got != tc.want {
				t.Errorf("%v, want %v", got, tc.want)
			}
		})
	}
}

func TestRollbackTrialOncePerSwap(t *testing.T) {
	f := newFixture(t)
	installForTrial(t, f)
	if !PreviousBinary(f.exe) {
		t.Fatal("no previous binary after the swap")
	}
	if err := RollbackTrial(f.exe); err != nil {
		t.Fatal(err)
	}
	assertExe(t, f, oldBinary)
	if PreviousBinary(f.exe) {
		t.Error("still reads as a trial")
	}
	if err := RollbackTrial(f.exe); err == nil {
		t.Error("second rollback succeeded")
	}
	assertExe(t, f, oldBinary)
}

func TestPreviousBinaryGoesAtOnceAfterConfirm(t *testing.T) {
	f := newFixture(t)
	installForTrial(t, f)
	u := f.updater(t)
	if res, err := u.Boot(); res != BootTrial || err != nil {
		t.Fatalf("boot: %v %v", res, err)
	}
	if !PreviousBinary(f.exe) {
		t.Fatal("the previous binary went during the trial")
	}
	u.Confirm()
	if PreviousBinary(f.exe) || exists(oldPath(f.exe)) {
		t.Error(".old is still there right after Confirm")
	}
}

func TestPreviousBinaryGoesAtOnceAfterNormalBoot(t *testing.T) {
	f := newFixture(t)
	if err := os.WriteFile(oldPath(f.exe), newBinary, 0o755); err != nil {
		t.Fatal(err)
	}
	if res, err := f.updater(t).Boot(); res != BootNormal || err != nil {
		t.Fatalf("boot: %v %v", res, err)
	}
	if PreviousBinary(f.exe) || exists(oldPath(f.exe)) {
		t.Error(".old is still there right after Boot")
	}
}

// wantOneDayPause: the version that was put back installs the same update again after badRetryAfter and not before.
func wantOneDayPause(t *testing.T, f *fixture) {
	t.Helper()
	u := f.updater(t)
	if res, err := u.Boot(); res != BootNormal || err != nil {
		t.Fatalf("boot of the previous version: %v %v", res, err)
	}
	if u.st.Pending != nil || u.st.BadSHA != shaHex(newBinary) {
		t.Fatalf("state %+v, want no trial and the update marked", u.st)
	}
	u = f.updater(t) // the mark is on disk
	for _, wait := range []time.Duration{0, badRetryAfter - time.Minute} {
		f.advance(wait)
		if res, err := u.CheckNow(context.Background()); res != Skipped || err != nil {
			t.Fatalf("after %s: %v %v", wait, res, err)
		}
		assertExe(t, f, oldBinary)
	}
	f.advance(2 * time.Minute)
	if res, err := u.CheckNow(context.Background()); res != Installed || err != nil {
		t.Fatalf("after %s: %v %v", badRetryAfter, res, err)
	}
}

func TestPreviousVersionStateAfterTrialRollback(t *testing.T) {
	f := newFixture(t)
	installForTrial(t, f)
	state := filepath.Join(f.dir, stateFileName)
	before := readFile(t, state)
	if err := RollbackTrial(f.exe); err != nil {
		t.Fatal(err)
	}
	if after := readFile(t, state); !bytes.Equal(before, after) {
		t.Fatalf("the rollback wrote the state: %s -> %s", before, after)
	}
	wantOneDayPause(t, f)
}

func TestStateOfVersion010Loads(t *testing.T) {
	f := newFixture(t)
	f.d.publish(t, f.priv, "v2", newBinary, "")
	record := readFile(t, filepath.Join("testdata", "update_state_v010.json"))
	if err := os.WriteFile(filepath.Join(f.dir, stateFileName), record, 0o600); err != nil {
		t.Fatal(err)
	}
	p := f.updater(t).st.Pending
	if p == nil || p.SHA256 != shaHex(newBinary) || p.FromSHA != shaHex(oldBinary) || p.Version != "v2" || p.SwappedAt.IsZero() {
		t.Fatalf("pending %+v", p)
	}
	wantOneDayPause(t, f)
}

func TestOtherExeIsNotMarkedBad(t *testing.T) {
	f := newFixture(t)
	installForTrial(t, f)
	if err := os.WriteFile(f.exe, []byte("MZ msi reinstall"), 0o755); err != nil {
		t.Fatal(err)
	}
	u := f.updater(t)
	if res, err := u.Boot(); res != BootNormal || err != nil {
		t.Fatalf("boot: %v %v", res, err)
	}
	if u.st.Pending != nil || u.st.BadSHA != "" {
		t.Errorf("state %+v, want neither a trial nor a mark", u.st)
	}
}
