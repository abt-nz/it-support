// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"encoding/json"
	"reflect"
	"slices"
	"testing"
)

// The words and reports of `input_refused` (PROTOCOL.md section A) are the relay's: server/tests/vectors/input_guard_v1.json.
type inputGuardCase struct {
	Name   string          `json:"name"`
	Report json.RawMessage `json:"report"`
}

type inputGuardVector struct {
	Feature  string           `json:"feature"`
	Windows  []string         `json:"windows"`
	By       []string         `json:"by"`
	CountMax int              `json:"count_max"`
	Valid    []inputGuardCase `json:"valid"`
	Invalid  []inputGuardCase `json:"invalid"`
}

// takes reports whether a report decodes and passes ValidInputRefused.
func takes(raw json.RawMessage) bool {
	var r struct {
		Window string `json:"window"`
		By     string `json:"by"`
		Count  int    `json:"count"`
	}
	return json.Unmarshal(raw, &r) == nil && ValidInputRefused(r.Window, r.By, r.Count)
}

func TestInputRefusedEqualsTheRelaysVectors(t *testing.T) {
	var v inputGuardVector
	readVector(t, "input_guard_v1.json", &v)
	if v.Feature != FeatureInputGuard || v.CountMax != RefusedCountMax {
		t.Fatalf("vector: feature %q count_max %d", v.Feature, v.CountMax)
	}
	if !reflect.DeepEqual(InputRefusedWindows, v.Windows) || !reflect.DeepEqual(InputRefusedBy, v.By) {
		t.Fatalf("Go lists %v %v, the relay lists %v %v", InputRefusedWindows, InputRefusedBy, v.Windows, v.By)
	}
	if len(v.Valid) == 0 || len(v.Invalid) == 0 {
		t.Fatal("the vector lists no report")
	}
	for _, c := range v.Valid {
		if !takes(c.Report) {
			t.Errorf("%s: refused", c.Name)
		}
	}
	for _, c := range v.Invalid {
		if takes(c.Report) {
			t.Errorf("%s: accepted", c.Name)
		}
	}
}

// Every build guards its windows: the installed service, the quick EXE and the headless agent all take DefaultFeatures.
func TestInputGuardIsADefaultFeature(t *testing.T) {
	if !slices.Contains(DefaultFeatures, FeatureInputGuard) {
		t.Fatalf("DefaultFeatures %v does not list %q", DefaultFeatures, FeatureInputGuard)
	}
}
