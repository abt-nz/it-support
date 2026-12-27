// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package ops

import (
	"context"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/google/uuid"
)

// The rule of local paths is the Windows agent's alone: elsewhere unix paths are listed and read, whatever their names.
func TestReadOfUnixPaths(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "con")
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	p := filepath.Join(dir, "NUL.txt")
	if err := os.WriteFile(p, []byte("hello"), 0o600); err != nil {
		t.Fatal(err)
	}
	entries, _, err := List(dir)
	if err != nil || len(entries) != 1 || entries[0].Name != "NUL.txt" || entries[0].Size != 5 {
		t.Fatal(entries, err)
	}
	clean, n, s, err := PrepareGet(p, 0)
	if err != nil || clean != p || n != 5 || s != sum([]byte("hello")) {
		t.Fatal(clean, n, s, err)
	}
	var got []byte
	err = StreamGet(context.Background(), clean, n, uuid.NewString(), func(frame []byte) error {
		c, err := link.DecodeChunk(frame)
		got = append(got, c.Data...)
		return err
	})
	if err != nil || string(got) != "hello" {
		t.Fatal(string(got), err)
	}
}

// A listing as it goes to the relay: the names as the agent reads them, with < > & U+2028 U+2029 escaped and U+FFFD, unescaped,
// for bytes that are not UTF-8; a literal backslash that looks like an escape stays a backslash.
func TestListOfOddNames(t *testing.T) {
	dir := filepath.Join(t.TempDir(), `C:\uD8 folder`)
	if err := os.Mkdir(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	names := map[string]string{ // on disk -> as the agent reads it
		"report \U0001F4C4.txt": "report \U0001F4C4.txt",
		"a<b>&c.txt":            "a<b>&c.txt",
		`C:\udata`:              `C:\udata`,
		"line\u2028\u2029end":   "line\u2028\u2029end",
		"bad\xffname":           "bad\ufffdname",
	}
	for name := range names {
		if err := os.WriteFile(filepath.Join(dir, name), []byte("x"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	entries, truncated, err := List(dir)
	if err != nil || truncated || len(entries) != len(names) {
		t.Fatal(entries, truncated, err)
	}
	wire, err := json.Marshal(entries)
	if err != nil {
		t.Fatal(err)
	}
	for _, escaped := range []string{`a\u003cb\u003e\u0026c.txt`, `C:\\udata`, `line\u2028\u2029end`, "bad\ufffdname"} {
		if !strings.Contains(string(wire), escaped) {
			t.Errorf("%s is missing from %s", escaped, wire)
		}
	}
	var read []Entry
	if err := json.Unmarshal(wire, &read); err != nil {
		t.Fatal(err)
	}
	got := map[string]bool{}
	for _, e := range read {
		got[e.Name] = true
	}
	for _, want := range names {
		if !got[want] {
			t.Errorf("name %q is missing from %v", want, read)
		}
	}
}
