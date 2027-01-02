// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package crashlog is the helper's crash trace, and that of the process that shows its windows. The helper runs with
// no stdio, so the message of a Go fatal error ("fatal error: too many callback functions", a runtime throw, an
// unrecovered panic in a non-main goroutine) used to vanish with the process, leaving only an exit code. The service
// passes `--crash-log <path>` to the helper; the helper points runtime/debug.SetCrashOutput at that file, and the
// service quotes its tail when the helper dies.
package crashlog

import (
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime/debug"
	"strings"
	"time"
)

const (
	// FileName is the crash log inside the state directory.
	FileName = "helper-crash.log"
	// MaxBytes bounds the file: a larger one is emptied when the helper starts.
	MaxBytes = 1 << 20
	// TailBytes is how much of the file the service quotes in its log.
	TailBytes = 2048
)

// Path is the crash log of the state directory dir; "" when dir is "" (a quick PC has no state dir).
func Path(dir string) string {
	if dir == "" {
		return ""
	}
	return filepath.Join(dir, FileName)
}

// Install opens path for append (emptying it first when it is over MaxBytes), writes a header line naming this
// process, and makes the file the Go runtime's crash output. All helpers of a PC share the file, so the header is
// how Describe tells whose trace is whose. The file stays open for the life of the process, on purpose.
func Install(path string) error {
	f, err := open(path, MaxBytes)
	if err != nil {
		return err
	}
	if _, err := f.WriteString(header(os.Getpid(), time.Now().UTC())); err != nil {
		_ = f.Close()
		return err
	}
	if err := debug.SetCrashOutput(f, debug.CrashOptions{}); err != nil {
		_ = f.Close()
		return err
	}
	return nil
}

// Join makes the file at path the Go runtime's crash output of this process without a header of its own: its trace
// lands behind the header of the helper that started it, and is quoted as that helper's.
func Join(path string) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_APPEND, 0o600)
	if err != nil {
		return err
	}
	if err := debug.SetCrashOutput(f, debug.CrashOptions{}); err != nil {
		_ = f.Close()
		return err
	}
	return nil
}

// Note appends text to the crash log at path as this process's own, so that Describe quotes it for its pid: as it is
// when the newest header is this process's, else behind a new header (another helper may have started since).
func Note(path, text string) error {
	f, err := open(path, MaxBytes)
	if err != nil {
		return err
	}
	defer f.Close()
	win, err := Tail(path, MaxBytes)
	if err != nil {
		return err
	}
	line, pid := text+"\n", os.Getpid()
	if i := strings.LastIndex(win, headerPrefix); i < 0 || !strings.HasPrefix(win[i:], fmt.Sprintf("%s%d ", headerPrefix, pid)) {
		line = header(pid, time.Now().UTC()) + line
	}
	_, err = f.WriteString(line)
	return err
}

const headerPrefix = "--- helper pid="

func header(pid int, start time.Time) string {
	return fmt.Sprintf("%s%d start=%s ---\n", headerPrefix, pid, start.Format(time.RFC3339))
}

// open is Install without the runtime hook: the append handle, emptied when over max. The truncation is a separate
// os.Truncate, not O_TRUNC|O_APPEND: on Windows O_APPEND drops write access and Go only keeps it for O_TRUNC by
// special-casing (syscall_windows.go, Open), so the explicit call does not depend on that.
func open(path string, max int64) (*os.File, error) {
	if st, err := os.Stat(path); err == nil && st.Size() > max {
		if err := os.Truncate(path, 0); err != nil {
			return nil, err
		}
	}
	return os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_APPEND, 0o600)
}

// Snapshot is the state of the crash log at one moment.
type Snapshot struct {
	Size int64
	Mod  time.Time
}

// Stat snapshots path; a missing file is the zero Snapshot.
func Stat(path string) Snapshot {
	st, err := os.Stat(path)
	if err != nil {
		return Snapshot{}
	}
	return Snapshot{Size: st.Size(), Mod: st.ModTime()}
}

// Describe is the text the service appends to the "helper exited" log line of a non-zero exit of helper pid: the
// path and the last TailBytes of what follows the NEWEST header in the file, when that header names pid and
// something was written after it. "" otherwise (no path, nothing changed since before, another helper's trace, no
// trace at all: a normal teardown or terminate() stays silent).
func Describe(path string, pid int, before Snapshot) string {
	if path == "" {
		return ""
	}
	if now := Stat(path); now == before || now.Size == 0 {
		return ""
	}
	win, err := Tail(path, MaxBytes)
	if err != nil {
		return ""
	}
	i := strings.LastIndex(win, headerPrefix)
	if i < 0 {
		return ""
	}
	line, rest, _ := strings.Cut(win[i:], "\n")
	if !strings.HasPrefix(line, fmt.Sprintf("%s%d ", headerPrefix, pid)) {
		return ""
	}
	rest = strings.TrimSpace(rest)
	if rest == "" {
		return ""
	}
	if len(rest) > TailBytes {
		rest = strings.ToValidUTF8(rest[len(rest)-TailBytes:], "\uFFFD")
	}
	return ", crash log " + path + " tail:\n" + rest
}

// Tail returns the last n bytes of the file (the cut may split a UTF-8 sequence: invalid bytes are replaced).
func Tail(path string, n int64) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	st, err := f.Stat()
	if err != nil {
		return "", err
	}
	off := st.Size() - n
	if off < 0 {
		off = 0
	}
	if _, err := f.Seek(off, io.SeekStart); err != nil {
		return "", err
	}
	b, err := io.ReadAll(io.LimitReader(f, n))
	if err != nil {
		return "", err
	}
	return strings.ToValidUTF8(strings.TrimRight(string(b), "\r\n"), "�"), nil
}
