// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"errors"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"
)

// fakeStateDirOS scripts the platform part of the state directory. A missing script entry means success.
type fakeStateDirOS struct {
	present bool // something has the directory's name

	createErr error
	checkFn   func(n int) (string, error) // n counts from 1
	moveFn    func(n int) error

	creates, checks int
	moves           []string // the new names asked for
	pauses          []time.Duration
}

func (f *fakeStateDirOS) create(string) error {
	f.creates++
	if f.createErr != nil {
		return f.createErr
	}
	if f.present {
		return fs.ErrExist
	}
	f.present = true
	return nil
}

func (f *fakeStateDirOS) check(string) (string, error) {
	f.checks++
	if f.checkFn == nil {
		return "", nil
	}
	return f.checkFn(f.checks)
}

func (f *fakeStateDirOS) moveAside(_, newName string) error {
	f.moves = append(f.moves, newName)
	if f.moveFn != nil {
		if err := f.moveFn(len(f.moves)); err != nil {
			return err
		}
	}
	f.present = false
	return nil
}

func (f *fakeStateDirOS) pause(d time.Duration) { f.pauses = append(f.pauses, d) }

const fakeFinding = "entry has a foreign owner"

func fakeStateDirPath(t *testing.T) string { return filepath.Join(t.TempDir(), "it-support") }

func wantPauses(t *testing.T, f *fakeStateDirOS, n int) {
	t.Helper()
	if !slices.Equal(f.pauses, slices.Repeat([]time.Duration{time.Second}, n)) {
		t.Errorf("pauses %v, want %d of 1 s", f.pauses, n)
	}
}

func wantAsideName(t *testing.T, name string) {
	t.Helper()
	if !regexp.MustCompile(`^it-support\.untrusted-[0-9a-f]{16}$`).MatchString(name) {
		t.Errorf("new name %q, want it-support.untrusted-<16 hex> (a simple name)", name)
	}
}

func TestStateDirIsCreatedOnce(t *testing.T) {
	f := &fakeStateDirOS{}
	res, err := prepareStateDir(f, fakeStateDirPath(t), true)
	if err != nil || len(res.MovedTo) != 0 {
		t.Fatalf("%+v %v", res, err)
	}
	if f.creates != 1 || f.checks != 1 || len(f.moves) != 0 {
		t.Errorf("creates %d checks %d moves %v", f.creates, f.checks, f.moves)
	}
	wantPauses(t, f, 0)
}

func TestStateDirAcceptedIsNotMoved(t *testing.T) {
	f := &fakeStateDirOS{present: true}
	res, err := prepareStateDir(f, fakeStateDirPath(t), true)
	if err != nil || len(res.MovedTo) != 0 || len(f.moves) != 0 || f.checks != 1 {
		t.Fatalf("%+v %v checks %d moves %v", res, err, f.checks, f.moves)
	}
}

func TestStateDirFindingIsMovedAndReplaced(t *testing.T) {
	f := &fakeStateDirOS{present: true, checkFn: func(n int) (string, error) {
		if n == 1 {
			return fakeFinding, nil
		}
		return "", nil
	}}
	res, err := prepareStateDir(f, fakeStateDirPath(t), true)
	if err != nil {
		t.Fatal(err)
	}
	if len(f.moves) != 1 || f.checks != 2 || f.creates != 2 || !f.present {
		t.Fatalf("creates %d checks %d moves %v: want the new directory created and checked", f.creates, f.checks, f.moves)
	}
	wantAsideName(t, f.moves[0])
	if len(res.MovedTo) != 1 || filepath.Base(res.MovedTo[0]) != f.moves[0] {
		t.Errorf("MovedTo %v, want %q", res.MovedTo, f.moves[0])
	}
	if !strings.Contains(res.Reason, fakeFinding) {
		t.Errorf("Reason %q", res.Reason)
	}
	wantPauses(t, f, 0)
}

func TestStateDirLaterCallersNeverMove(t *testing.T) {
	f := &fakeStateDirOS{present: true, checkFn: func(int) (string, error) { return fakeFinding, nil }}
	res, err := prepareStateDir(f, fakeStateDirPath(t), false)
	if !errors.Is(err, ErrStateDir) {
		t.Fatalf("err %v, want ErrStateDir", err)
	}
	if len(f.moves) != 0 || len(res.MovedTo) != 0 {
		t.Errorf("moved: %v %v", f.moves, res.MovedTo)
	}
}

func TestStateDirUnreadableIsKept(t *testing.T) {
	f := &fakeStateDirOS{present: true, checkFn: func(int) (string, error) { return "", errors.New("sharing violation") }}
	res, err := prepareStateDir(f, fakeStateDirPath(t), true)
	if !errors.Is(err, ErrStateDir) {
		t.Fatalf("err %v, want ErrStateDir", err)
	}
	if f.checks != 5 || len(f.moves) != 0 || len(res.MovedTo) != 0 {
		t.Errorf("checks %d moves %v, want 5 and none", f.checks, f.moves)
	}
	wantPauses(t, f, 4)
}

func TestStateDirPassingErrorIsRetried(t *testing.T) {
	f := &fakeStateDirOS{present: true, checkFn: func(n int) (string, error) {
		if n < 3 {
			return "", errors.New("sharing violation")
		}
		return "", nil
	}}
	if _, err := prepareStateDir(f, fakeStateDirPath(t), true); err != nil {
		t.Fatal(err)
	}
	if f.checks != 3 || len(f.moves) != 0 {
		t.Errorf("checks %d moves %v", f.checks, f.moves)
	}
	wantPauses(t, f, 2)
}

func TestStateDirCreateFailureStops(t *testing.T) {
	f := &fakeStateDirOS{createErr: errors.New("disk full")}
	_, err := prepareStateDir(f, fakeStateDirPath(t), true)
	if !errors.Is(err, ErrStateDir) {
		t.Fatalf("err %v, want ErrStateDir", err)
	}
	if f.creates != 1 || f.checks != 0 || len(f.moves) != 0 {
		t.Errorf("creates %d checks %d moves %v", f.creates, f.checks, f.moves)
	}
}

func TestStateDirMoveIsRetried(t *testing.T) {
	var f *fakeStateDirOS
	f = &fakeStateDirOS{present: true,
		checkFn: func(int) (string, error) {
			if len(f.moves) < 3 {
				return fakeFinding, nil
			}
			return "", nil
		},
		moveFn: func(n int) error {
			if n < 3 {
				return errors.New("in use")
			}
			return nil
		}}
	res, err := prepareStateDir(f, fakeStateDirPath(t), true)
	if err != nil {
		t.Fatal(err)
	}
	if len(f.moves) != 3 || f.checks != 4 {
		t.Errorf("moves %d checks %d: want 3 moves, each after a new check, and a check of the new directory", len(f.moves), f.checks)
	}
	if len(res.MovedTo) != 1 || filepath.Base(res.MovedTo[0]) != f.moves[2] {
		t.Errorf("MovedTo %v, want only the move that worked (%v)", res.MovedTo, f.moves)
	}
	wantPauses(t, f, 2)
}

func TestStateDirMoveFailureStops(t *testing.T) {
	f := &fakeStateDirOS{present: true,
		checkFn: func(int) (string, error) { return fakeFinding, nil },
		moveFn:  func(int) error { return errors.New("in use") }}
	res, err := prepareStateDir(f, fakeStateDirPath(t), true)
	if !errors.Is(err, ErrStateDir) {
		t.Fatalf("err %v, want ErrStateDir", err)
	}
	if len(f.moves) != 5 || f.checks != 5 || len(res.MovedTo) != 0 {
		t.Errorf("moves %d checks %d MovedTo %v", len(f.moves), f.checks, res.MovedTo)
	}
	wantPauses(t, f, 4)
}

func TestStateDirRecreatedDuringMove(t *testing.T) {
	f := &fakeStateDirOS{present: true, checkFn: func(int) (string, error) { return fakeFinding, nil }}
	res, err := prepareStateDir(f, fakeStateDirPath(t), true)
	if !errors.Is(err, ErrStateDir) {
		t.Fatalf("err %v, want ErrStateDir", err)
	}
	if len(f.moves) == 0 || len(f.moves) > 5 || f.checks > 5 || len(res.MovedTo) != len(f.moves) {
		t.Errorf("moves %d checks %d MovedTo %v: want a bounded number of tries, every move reported", len(f.moves), f.checks, res.MovedTo)
	}
}

func TestStateDirNamesDiffer(t *testing.T) {
	f := &fakeStateDirOS{present: true, checkFn: func(n int) (string, error) {
		if n <= 2 {
			return fakeFinding, nil
		}
		return "", nil
	}}
	if _, err := prepareStateDir(f, fakeStateDirPath(t), true); err != nil {
		t.Fatal(err)
	}
	if len(f.moves) != 2 || f.moves[0] == f.moves[1] {
		t.Fatalf("names %v", f.moves)
	}
	for _, n := range f.moves {
		wantAsideName(t, n)
	}
}

func TestStateDirFindingWithoutMoveIsUntrusted(t *testing.T) {
	f := &fakeStateDirOS{present: true, checkFn: func(int) (string, error) { return fakeFinding, nil }}
	_, err := prepareStateDir(f, fakeStateDirPath(t), false)
	if !errors.Is(err, ErrStateDir) || !errors.Is(err, ErrStateDirUntrusted) {
		t.Fatalf("err %v, want ErrStateDir and ErrStateDirUntrusted", err)
	}
	if !strings.Contains(err.Error(), fakeFinding) {
		t.Errorf("err %q lacks the finding", err)
	}
	if len(f.moves) != 0 {
		t.Errorf("moved: %v", f.moves)
	}
}

func TestStateDirUnreadableIsNotCalledUntrusted(t *testing.T) {
	for _, move := range []bool{false, true} {
		f := &fakeStateDirOS{present: true, checkFn: func(int) (string, error) { return "", errors.New("sharing violation") }}
		_, err := prepareStateDir(f, fakeStateDirPath(t), move)
		if !errors.Is(err, ErrStateDir) || errors.Is(err, ErrStateDirUntrusted) {
			t.Errorf("move %v: err %v, want ErrStateDir only", move, err)
		}
		if len(f.moves) != 0 {
			t.Errorf("move %v: moved %v", move, f.moves)
		}
	}
}

// dirFiles is every name in dir with the content of the files.
func dirFiles(t *testing.T, dir string) map[string]string {
	t.Helper()
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	m := map[string]string{}
	for _, e := range entries {
		if e.IsDir() {
			m[e.Name()] = "(directory)"
			continue
		}
		b, err := os.ReadFile(filepath.Join(dir, e.Name()))
		if err != nil {
			t.Fatal(err)
		}
		m[e.Name()] = string(b)
	}
	return m
}

func TestTrialCheckRefusesMachineScopeKeys(t *testing.T) {
	for _, name := range []string{deviceKeyFile, installKeyFile} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			if err := os.WriteFile(filepath.Join(dir, name), dpapiHeader(0x4), 0o600); err != nil {
				t.Fatal(err)
			}
			before := dirFiles(t, dir)
			err := CheckStateDirOnTrial(dir)
			if !errors.Is(err, ErrStateDir) || !errors.Is(err, ErrStateDirUntrusted) {
				t.Fatalf("err %v, want ErrStateDir and ErrStateDirUntrusted", err)
			}
			if after := dirFiles(t, dir); !maps.Equal(before, after) {
				t.Errorf("directory changed: %q -> %q", before, after)
			}
			if aside, _ := filepath.Glob(dir + ".untrusted-*"); len(aside) != 0 {
				t.Errorf("renamed: %v", aside)
			}
		})
	}
}

func TestTrialCheckAcceptsMissingKeys(t *testing.T) {
	dir := t.TempDir()
	if err := CheckStateDirOnTrial(dir); err != nil {
		t.Fatalf("no keys: %v", err)
	}
	if got := dirFiles(t, dir); len(got) != 0 {
		t.Errorf("the check wrote %q", got)
	}
	for _, name := range []string{deviceKeyFile, installKeyFile} {
		if err := os.WriteFile(filepath.Join(dir, name), dpapiHeader(0), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	if err := CheckStateDirOnTrial(dir); err != nil {
		t.Fatalf("keys of account scope: %v", err)
	}
}

func TestTrialCheckUnreadableKeyIsNotCalledUntrusted(t *testing.T) {
	dir := t.TempDir()
	if err := os.Mkdir(filepath.Join(dir, deviceKeyFile), 0o700); err != nil { // a read of it fails
		t.Fatal(err)
	}
	err := CheckStateDirOnTrial(dir)
	if !errors.Is(err, ErrStateDir) || errors.Is(err, ErrStateDirUntrusted) {
		t.Fatalf("err %v, want ErrStateDir only", err)
	}
}
