// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package contracttest

import (
	"fmt"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"testing"
	"time"
)

// The feature "indicator_place" end to end: the real relay reads it in the real agent's hello, support_indicator_place
// reaches the helper and comes back moved, the indicator gets the action's row, the second move inside the limit is
// refused with the seconds to wait, and the journal has both requests with their results.
func TestE2EIndicatorPlace(t *testing.T) {
	e := startRelay(t)
	log := filepath.Join(t.TempDir(), "helper.log")
	d := startDaemon(t, e, e.installKey(), "CONFHELPER_LOG="+log)
	pc := e.waitOnline(d)
	open := e.mcpOK("support_session_open", jm{"pc": pc["pc_id"], "purpose": "indicator place", "mode": "no_prompt", "kind": "ai"})
	sid := open["session_id"]
	waitFor(t, 10*time.Second, "indicator_show with ai_actions", func() bool {
		return slices.ContainsFunc(helperLog(t, log, "indicator_show"), func(m map[string]any) bool { return m["ai_actions"] == true })
	})

	res := e.mcpOK("support_indicator_place", jm{"session_id": sid, "corner": "top_left"})
	if res["ok"] != true || res["corner"] != "top_left" || res["moved"] != true {
		t.Fatalf("the first move: %v", res)
	}
	asked := helperLog(t, log, "indicator_place")
	if len(asked) != 1 {
		t.Fatalf("indicator_place to the helper: %v", asked)
	}
	req, _ := asked[0]["req"].(string)
	expires, _ := asked[0]["expires"].(float64)
	if _, ok := asked[0]["wait_s"]; ok || req == "" || asked[0]["corner"] != "top_left" || expires <= 0 {
		t.Errorf("the first request to the helper: %v", asked[0])
	}
	waitFor(t, 10*time.Second, "the row move_indicator", func() bool {
		for _, m := range helperLog(t, log, "indicator_actions") {
			past, _ := m["past"].([]any)
			for _, p := range past {
				if row, _ := p.(map[string]any); row["code"] == "move_indicator" {
					return true
				}
			}
		}
		return false
	})

	isErr, data := e.mcp("support_indicator_place", jm{"session_id": sid, "corner": "bottom_left"}, op1)
	text := fmt.Sprint(data)
	asked = helperLog(t, log, "indicator_place")
	if len(asked) != 2 {
		t.Fatalf("indicator_place to the helper: %v; answer: %s", asked, text)
	}
	waitS, _ := asked[1]["wait_s"].(float64)
	if asked[1]["req"] == req || waitS < 1 || waitS > 30 {
		t.Errorf("the second request to the helper: %v", asked[1])
	}
	// the last "in N s" of the text: the reason's own words name the limit of 30 s before it
	secs := regexp.MustCompile(`\bin (\d+) s\b`).FindAllStringSubmatch(text, -1)
	if !isErr || !regexp.MustCompile(`\btoo_soon: `).MatchString(text) || len(secs) == 0 || secs[len(secs)-1][1] != strconv.Itoa(int(waitS)) {
		t.Fatalf("the second move (wait_s %v): isError=%v %s", waitS, isErr, text)
	}

	want := []string{
		"corner=top_left",
		"corner=top_left result=moved",
		"corner=bottom_left",
		fmt.Sprintf("corner=bottom_left result=refused reason=too_soon wait_s=%d", int(waitS)),
	}
	var lines, who []string
	for _, p := range journalEvents(t, e.journal()) {
		if p[3] == "INDICATOR_PLACE" {
			lines, who = append(lines, p[4]), append(who, p[2])
		}
	}
	if !slices.Equal(lines, want) {
		t.Errorf("journal: %q, want %q", lines, want)
	}
	if len(who) == 0 || who[0] == "" || len(slices.Compact(who)) != 1 {
		t.Errorf("the operator of the journal lines: %q", who)
	}
}
