// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package winfs

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

// The relay has the same rule: both read one table of cases (server/tests/vectors).
func TestLocalPath(t *testing.T) {
	b, err := os.ReadFile(filepath.Join("..", "..", "..", "server", "tests", "vectors", "local_paths_v1.json"))
	if err != nil {
		t.Fatal(err)
	}
	var table struct{ Local, Refused []string }
	if err := json.Unmarshal(b, &table); err != nil {
		t.Fatal(err)
	}
	if len(table.Local) == 0 || len(table.Refused) == 0 {
		t.Fatalf("empty table: %d local, %d refused", len(table.Local), len(table.Refused))
	}
	for _, p := range table.Local {
		if !LocalPath(p) {
			t.Errorf("LocalPath(%q) = false, want true", p)
		}
	}
	for _, p := range table.Refused {
		if LocalPath(p) {
			t.Errorf("LocalPath(%q) = true, want false", p)
		}
	}
}
