// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"errors"
	"testing"
)

func TestCheckSessionUser(t *testing.T) {
	const a, b = "S-1-5-21-1-2-3-1001", "S-1-5-21-1-2-3-1002"
	failed := errors.New("query failed")
	for _, tc := range []struct {
		name          string
		pinned        uint32
		target, found string
		queryErr      error
		want          string // error code, "" = the upload may go on
	}{
		{name: "not pinned, nobody signed in"},
		{name: "not pinned, somebody signed in", found: a},
		{name: "not pinned, the target is not compared", target: a, found: b},
		{name: "pinned, the same user", pinned: 2, target: a, found: a},
		{name: "pinned, the same user in other case", pinned: 2, target: a, found: "s-1-5-21-1-2-3-1001"},
		{name: "pinned to nobody, still nobody", pinned: 2},
		{name: "pinned, another user", pinned: 2, target: a, found: b, want: "no_user"},
		{name: "pinned, the user signed out", pinned: 2, target: a, want: "no_user"},
		{name: "pinned to nobody, somebody signed in", pinned: 2, found: a, want: "no_user"},
		{name: "not pinned, cannot be told", queryErr: failed, want: "no_user"},
		{name: "pinned to nobody, cannot be told", pinned: 2, queryErr: failed, want: "no_user"},
		{name: "pinned, cannot be told", pinned: 2, target: a, found: a, queryErr: failed, want: "no_user"},
	} {
		if got := Code(checkSessionUser(tc.pinned, tc.target, tc.found, tc.queryErr)); got != tc.want {
			t.Errorf("%s: %q, want %q", tc.name, got, tc.want)
		}
	}
}
