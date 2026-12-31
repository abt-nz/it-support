// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"encoding/json"
	"math"
	"reflect"
	"slices"
	"testing"
)

// The words, limits and reports of `input_failed` (PROTOCOL.md section A) are the relay's:
// server/tests/vectors/input_failed_v1.json.
type inputFailedVector struct {
	Feature  string           `json:"feature"`
	Kinds    []string         `json:"kinds"`
	By       []string         `json:"by"`
	CountMax int              `json:"count_max"`
	ErrnoMax uint64           `json:"errno_max"`
	Valid    []inputGuardCase `json:"valid"`
	Invalid  []inputGuardCase `json:"invalid"`
}

func TestInputFailedEqualsTheRelaysVectors(t *testing.T) {
	var v inputFailedVector
	readVector(t, "input_failed_v1.json", &v)
	if v.Feature != FeatureInputFailed || v.CountMax != RefusedCountMax || v.ErrnoMax != math.MaxUint32 {
		t.Fatalf("vector: feature %q count_max %d errno_max %d", v.Feature, v.CountMax, v.ErrnoMax)
	}
	words := []string{InputFailedText, InputFailedKey, InputFailedButton, InputFailedWheel, InputFailedMove}
	if !reflect.DeepEqual(InputFailedKinds, v.Kinds) || !reflect.DeepEqual(words, v.Kinds) || !reflect.DeepEqual(InputRefusedBy, v.By) {
		t.Fatalf("Go lists %v %v %v, the relay lists %v %v", InputFailedKinds, words, InputRefusedBy, v.Kinds, v.By)
	}
	if len(v.Valid) == 0 || len(v.Invalid) == 0 {
		t.Fatal("the vector lists no report")
	}
	for _, c := range v.Valid {
		var want struct {
			Kind, By string
			Count    int
			Errno    uint32
		}
		if err := json.Unmarshal(c.Report, &want); err != nil {
			t.Fatalf("%s: %v", c.Name, err)
		}
		got, ok := ParseInputFailed(c.Report)
		if !ok || got != (InputFailed{Kind: want.Kind, By: want.By, Count: want.Count, Errno: want.Errno}) {
			t.Errorf("%s: %+v %v, want %+v", c.Name, got, ok, want)
		}
	}
	for _, c := range v.Invalid {
		if got, ok := ParseInputFailed(c.Report); ok {
			t.Errorf("%s: accepted as %+v", c.Name, got)
		}
	}
	for _, raw := range []string{"", "null", "[]", "{}", `"text"`, "{"} {
		if got, ok := ParseInputFailed([]byte(raw)); ok {
			t.Errorf("%q: accepted as %+v", raw, got)
		}
	}
}

// The installed service, the quick EXE and the headless agent all take DefaultFeatures.
func TestInputFailedIsADefaultFeature(t *testing.T) {
	if !slices.Contains(DefaultFeatures, FeatureInputFailed) {
		t.Fatalf("DefaultFeatures %v does not list %q", DefaultFeatures, FeatureInputFailed)
	}
}
