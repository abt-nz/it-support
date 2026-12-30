// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// The relay's vectors of `picture_late` (PROTOCOL.md section A): server/tests/vectors/picture_late_v1.json.
type lateVectorFile struct {
	AgeMaxMS   int64  `json:"age_max_ms"`
	DroppedMax uint64 `json:"dropped_max"`
	Accepted   []struct {
		Name    string         `json:"name"`
		Message map[string]any `json:"message"`
	} `json:"accepted"`
}

func readLateVectors(t *testing.T) lateVectorFile {
	t.Helper()
	b, err := os.ReadFile(filepath.Join("..", "..", "..", "server", "tests", "vectors", "picture_late_v1.json"))
	if err != nil {
		t.Fatalf("parity vector picture_late_v1.json missing (relay track): %v", err)
	}
	var v lateVectorFile
	if err := json.Unmarshal(b, &v); err != nil {
		t.Fatalf("parse picture_late_v1.json: %v", err)
	}
	if len(v.Accepted) == 0 {
		t.Fatal("the vector file accepts no report")
	}
	return v
}

// What the agent sends for the age and the count of an accepted report is that report, key for key.
func TestLateVectorsEqualTheAgentsReports(t *testing.T) {
	v := readLateVectors(t)
	if v.AgeMaxMS != (24*time.Hour).Milliseconds() || v.DroppedMax != math.MaxUint32 {
		t.Fatalf("limits %d and %d", v.AgeMaxMS, v.DroppedMax)
	}
	for _, c := range v.Accepted {
		t.Run(c.Name, func(t *testing.T) {
			id, _ := c.Message["session_id"].(string)
			ageMS, ok1 := c.Message["age_ms"].(float64)
			dropped, ok2 := c.Message["dropped"].(float64)
			if !ok1 || !ok2 || id == "" {
				t.Fatalf("vector %v", c.Message)
			}
			if ageMS != 0 && ageMS <= float64(lateAfter.Milliseconds()) {
				t.Fatalf("age_ms %v is accepted by the relay and never sent by the agent", ageMS)
			}
			synctest.Test(t, func(t *testing.T) {
				up := newFakeUp()
				m := &Manager{up: up, logf: func(string, ...any) {}, now: time.Now}
				s := &sess{id: id}
				s.gate.dropped = uint64(dropped)
				var n lateNotice
				notice := func(age time.Duration) {
					m.noticeLate(s, &n, time.Now(), age)
					synctest.Wait()
				}
				if ageMS == 0 { // "not late any more" comes after a late period only
					notice(12 * time.Second)
					time.Sleep(lateClear + time.Second)
					notice(0)
				} else {
					notice(time.Duration(ageMS) * time.Millisecond)
				}
				up.mu.Lock()
				defer up.mu.Unlock()
				if len(up.msgs) == 0 {
					t.Fatal("nothing was sent")
				}
				if got := up.msgs[len(up.msgs)-1]; !reflect.DeepEqual(got, c.Message) {
					t.Fatalf("the agent sends %v, the relay's vector is %v", got, c.Message)
				}
			})
		})
	}
}

// Every build says it can report: the installed service, the quick EXE and the headless agent all take DefaultFeatures.
func TestLateVectorsFeatureIsADefaultFeature(t *testing.T) {
	if link.FeaturePictureLate != "picture_late" {
		t.Fatalf("feature name %q", link.FeaturePictureLate)
	}
	if !slices.Contains(link.DefaultFeatures, link.FeaturePictureLate) {
		t.Fatalf("DefaultFeatures %v does not list %q", link.DefaultFeatures, link.FeaturePictureLate)
	}
}

// The agent's numbers in the protocol are its constants.
func TestLateVectorsProtocolHasTheAgentsNumbers(t *testing.T) {
	b, err := os.ReadFile(filepath.Join("..", "..", "..", "PROTOCOL.md"))
	if err != nil {
		t.Fatal(err)
	}
	text := string(b)
	start := strings.Index(text, "D→R `picture_late")
	if start < 0 {
		t.Fatal("PROTOCOL.md has no D→R picture_late item")
	}
	item, _, ok := strings.Cut(text[start:], "Who ignores what")
	if !ok {
		t.Fatal("the item has no end")
	}
	after, every, clear := int(lateAfter/time.Second), int(lateEvery/time.Second), int(lateClear/time.Second)
	for _, want := range []string{
		fmt.Sprintf("above %d s it sends the message every %d s", after, every),
		fmt.Sprintf("`age_ms` %d or more", lateAfter.Milliseconds()+1),
		fmt.Sprintf("above %d s for %d s", after, clear),
	} {
		if !strings.Contains(item, want) {
			t.Errorf("PROTOCOL.md does not say %q", want)
		}
	}
}
