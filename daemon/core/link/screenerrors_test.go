// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"math"
	"reflect"
	"slices"
	"testing"
)

// The fixed lists of `screen_error` (PROTOCOL.md section A) are the relay's: server/tests/vectors/screen_errors_v1.json.
type screenErrorVector struct {
	ErrnoMax uint64              `json:"errno_max"`
	Steps    map[string][]string `json:"steps"`
}

func TestScreenErrorStepsEqualTheRelaysList(t *testing.T) {
	var v screenErrorVector
	readVector(t, "screen_errors_v1.json", &v)
	if len(v.Steps) == 0 {
		t.Fatal("the vector lists no code")
	}
	if !reflect.DeepEqual(ScreenErrorSteps, v.Steps) {
		t.Fatalf("Go lists %v, the relay lists %v", ScreenErrorSteps, v.Steps)
	}
	if v.ErrnoMax != math.MaxUint32 {
		t.Fatalf("errno_max = %d, the agent's errno is a uint32", v.ErrnoMax)
	}
}

func TestValidScreenErrorTakesOnlyListedPairs(t *testing.T) {
	var v screenErrorVector
	readVector(t, "screen_errors_v1.json", &v)
	for code, steps := range v.Steps {
		for _, step := range steps {
			if !ValidScreenError(code, step) {
				t.Errorf("%s/%s is listed and refused", code, step)
			}
		}
	}
	for _, p := range [][2]string{
		{"", ""}, {"capture", ""}, {"", "bitblt"}, {"capture", "jpeg"}, {"encode", "bitblt"}, {"monitors", "open"},
		{"network", "bitblt"}, {"capture", "BitBlt"}, {"Capture", "bitblt"}, {"capture", "bitblt "},
	} {
		if ValidScreenError(p[0], p[1]) {
			t.Errorf("%q/%q is not listed and accepted", p[0], p[1])
		}
	}
}

// Every build says it can report: the installed service, the quick EXE and the headless agent all take DefaultFeatures.
func TestScreenErrorsIsADefaultFeature(t *testing.T) {
	if FeatureScreenErrors != "screen_errors" {
		t.Fatalf("feature name %q", FeatureScreenErrors)
	}
	if !slices.Contains(DefaultFeatures, FeatureScreenErrors) {
		t.Fatalf("DefaultFeatures %v does not list %q", DefaultFeatures, FeatureScreenErrors)
	}
}
