// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"context"
	"strings"
	"testing"
)

// ExecRequest.Self (quick mode) is not a wire value: Normalize leaves it alone and accepts every run_as
// the wire accepts; on the headless build the command runs as the process itself.
func TestExecSelfIsKeptByNormalize(t *testing.T) {
	for _, ra := range []string{"", "user", "system"} {
		r := ExecRequest{Command: "x", RunAs: ra, Self: true}
		if err := r.Normalize(); err != nil || !r.Self {
			t.Fatalf("run_as=%q: %v self=%v", ra, err, r.Self)
		}
	}
	r := ExecRequest{Command: "x", RunAs: "admin", Self: true}
	if err := r.Normalize(); Code(err) != "bad_request" {
		t.Fatalf("Self must not legitimise an unknown run_as: %v", err)
	}
}

func TestExecSelfRuns(t *testing.T) {
	res, err := Exec(context.Background(), ExecRequest{Command: "echo self-run", Self: true, TimeoutS: 10})
	if err != nil || res.ExitCode == nil || *res.ExitCode != 0 || !strings.Contains(res.Stdout, "self-run") {
		t.Fatalf("%+v %v", res, err)
	}
}
