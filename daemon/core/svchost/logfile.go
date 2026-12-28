// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import (
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"time"
)

// FileLog is a small size-capped log file (daemon.log, one rotation to
// daemon.log.1) in the state directory. It never logs secrets: callers log
// events, not keys or command output, and not the login, name or company of a
// PC user.
type FileLog struct {
	mu   sync.Mutex
	path string
	max  int64
}

// NewFileLog opens <dir>/daemon.log.
func NewFileLog(dir string) *FileLog {
	return &FileLog{path: filepath.Join(dir, "daemon.log"), max: 5 << 20}
}

// Logf appends one line (and mirrors it to stderr, which is discarded for a service).
func (l *FileLog) Logf(format string, args ...any) {
	line := time.Now().UTC().Format(time.RFC3339) + " " + fmt.Sprintf(format, args...) + "\n"
	fmt.Fprint(os.Stderr, line)
	l.mu.Lock()
	defer l.mu.Unlock()
	if st, err := os.Stat(l.path); err == nil && st.Size() > l.max {
		_ = os.Rename(l.path, l.path+".1")
	}
	f, err := os.OpenFile(l.path, os.O_WRONLY|os.O_CREATE|os.O_APPEND, 0o600)
	if err != nil {
		return
	}
	_, _ = f.WriteString(line)
	_ = f.Close()
}
