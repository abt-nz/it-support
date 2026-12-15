// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"
)

// The indicator names every connected operator (up to 3), one line each; the join prompt names who is already connected.

func TestIndicatorTextLinesPerOperator(t *testing.T) {
	useLocale(t, LocaleRU)
	ops := []IndicatorOperator{{Name: "Анна", Kind: "manual"}, {Name: "Борис", Kind: "ai"}, {Name: "Вера", Kind: "manual"}}
	want := []string{"Подключён оператор Анна", "ИИ от имени Борис", "Подключён оператор Вера"}
	if got := IndicatorLines(ops); !reflect.DeepEqual(got, want) {
		t.Fatalf("IndicatorLines = %q, want %q", got, want)
	}
	if got := IndicatorBody(ops); got != strings.Join(want, "\n") {
		t.Fatalf("IndicatorBody = %q", got)
	}
	for n := 1; n <= MaxIndicatorOperators; n++ {
		lines := IndicatorLines(ops[:n])
		if len(lines) != n || !reflect.DeepEqual(lines, want[:n]) {
			t.Fatalf("%d operators: %q", n, lines)
		}
	}
}

func TestIndicatorLinesKeepConnectionOrder(t *testing.T) {
	ops := []IndicatorOperator{{Name: "Вера", Kind: "manual"}, {Name: "Анна", Kind: "manual"}}
	got := IndicatorLines(ops)
	if !strings.Contains(got[0], "Вера") || !strings.Contains(got[1], "Анна") {
		t.Fatalf("order changed: %q", got)
	}
}

func TestIndicatorNeverHidesAnOperatorSilently(t *testing.T) {
	if MaxIndicatorOperators != 3 {
		t.Fatalf("MaxIndicatorOperators = %d, the product allows 3 at once", MaxIndicatorOperators)
	}
	ops := []IndicatorOperator{{Name: "A", Kind: "manual"}, {Name: "B", Kind: "manual"}, {Name: "C", Kind: "manual"}, {Name: "D", Kind: "ai"}, {Name: "E", Kind: "ai"}}
	lines := IndicatorLines(ops)
	if len(lines) != MaxIndicatorOperators+1 {
		t.Fatalf("5 operators: %q", lines)
	}
	if !strings.Contains(lines[3], "2") {
		t.Fatalf("the summary line does not count the hidden ones: %q", lines[3])
	}
	if IndicatorLines(nil) != nil && len(IndicatorLines(nil)) != 0 {
		t.Fatal("no operators, no lines")
	}
}

func TestIndicatorHeightGrowsWithNamedOperators(t *testing.T) {
	h1, h2, h3 := IndicatorHeight(1), IndicatorHeight(2), IndicatorHeight(3)
	if !(h1 < h2 && h2 < h3) {
		t.Fatalf("heights %d %d %d must grow with each operator", h1, h2, h3)
	}
	if IndicatorHeight(0) != h1 || IndicatorHeight(-4) != h1 {
		t.Fatal("at least one line")
	}
	if IndicatorHeight(99) != IndicatorHeight(MaxIndicatorOperators+1) {
		t.Fatal("height is capped at the summary line")
	}
	if h2-h1 != h3-h2 {
		t.Fatalf("one line per operator is not linear: %d %d %d", h1, h2, h3)
	}
}

func TestIndicatorShowMsgListUsesOperatorsAndFallsBackToTheSingleName(t *testing.T) {
	var multi IndicatorShowMsg
	raw := `{"t":"indicator_show","operator":"Анна","kind":"manual","operators":[{"name":"Анна","kind":"manual"},{"name":"Борис","kind":"ai"}]}`
	if err := json.Unmarshal([]byte(raw), &multi); err != nil {
		t.Fatal(err)
	}
	if got := multi.List(); !reflect.DeepEqual(got, []IndicatorOperator{{Name: "Анна", Kind: "manual"}, {Name: "Борис", Kind: "ai"}}) {
		t.Fatalf("List = %v", got)
	}
	var old IndicatorShowMsg // a service that predates several operators
	if err := json.Unmarshal([]byte(`{"t":"indicator_show","operator":"Анна","kind":"ai"}`), &old); err != nil {
		t.Fatal(err)
	}
	if got := old.List(); !reflect.DeepEqual(got, []IndicatorOperator{{Name: "Анна", Kind: "ai"}}) {
		t.Fatalf("old-service List = %v", got)
	}
}

func TestJoinConsentPromptTexts(t *testing.T) {
	useLocale(t, LocaleRU)
	if got := ConsentJoinHeadline("Борис", "manual"); got != "Оператор Борис запрашивает подключение к текущему сеансу" {
		t.Errorf("join headline: %q", got)
	}
	if got := ConsentJoinHeadline("Борис", "ai"); got != "ИИ от имени Борис запрашивает подключение к текущему сеансу" {
		t.Errorf("ai join headline: %q", got)
	}
	if ConsentJoinHeadline("Борис", "manual") == ConsentHeadline("Борис", "manual") {
		t.Error("a joiner's prompt must say it joins a running session")
	}
	if got := ConsentConnectedLine([]string{"Анна", "Вера"}); got != "Уже подключены: Анна, Вера" {
		t.Errorf("connected line: %q", got)
	}
}

func TestConsentRequestCarriesJoinAndConnected(t *testing.T) {
	var req ConsentRequestMsg
	raw := `{"t":"consent_request","operator":"Борис","mode":"ask","kind":"manual","purpose":"x","timeout_s":30,"join":true,"connected":["Анна","Вера"]}`
	if err := json.Unmarshal([]byte(raw), &req); err != nil {
		t.Fatal(err)
	}
	if !req.Join || !reflect.DeepEqual(req.Connected, []string{"Анна", "Вера"}) || req.TimeoutS != 30 {
		t.Fatalf("req = %+v", req)
	}
	var first ConsentRequestMsg // the session's first prompt: neither field
	if err := json.Unmarshal([]byte(`{"t":"consent_request","operator":"Анна","mode":"ask","kind":"manual","purpose":"x","timeout_s":30}`), &first); err != nil {
		t.Fatal(err)
	}
	if first.Join || first.Connected != nil {
		t.Fatalf("first prompt = %+v", first)
	}
}
