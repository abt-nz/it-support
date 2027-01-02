// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"fmt"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/brand"
	"github.com/abt-nz/it-support/daemon/core/crashlog"
)

// TestMain pins the process locale to English so no test depends on the LANG of the machine that runs it.
func TestMain(m *testing.M) {
	UseLocale(LocaleEN)
	// A test of the helper's windows starts this binary as it starts the product's exe: before any flag of the tests.
	if len(os.Args) > 1 && strings.HasPrefix(os.Args[1], "--session-windows") {
		os.Exit(runAsWindowProcess(os.Args[1:]))
	}
	os.Exit(m.Run())
}

// fakeWindowProcess stands in for the window process in the tests of its start; set on Windows.
var fakeWindowProcess func(mode string, args []string) int

// runAsWindowProcess is this binary as the window process of a test: what main.go runs, or a stand-in.
func runAsWindowProcess(args []string) int {
	if mode, fake := strings.CutPrefix(args[0], "--session-windows-fake="); fake {
		if fakeWindowProcess == nil {
			return 5
		}
		return fakeWindowProcess(mode, args[1:])
	}
	for i := 1; i+1 < len(args); i++ {
		switch args[i] {
		case "--ui-lang":
			SetUILanguage(args[i+1])
		case "--crash-log":
			if err := crashlog.Join(args[i+1]); err != nil {
				fmt.Fprintln(os.Stderr, "session windows: crash log:", err)
			}
		}
	}
	in, out := os.Stdin, os.Stdout
	os.Stdout = os.Stderr
	if err := RunWindows(in, out); err != nil {
		return 4
	}
	return 0
}

// useLocale switches the process locale for one test.
func useLocale(t *testing.T, l Locale) {
	t.Helper()
	UseLocale(l)
	t.Cleanup(func() { UseLocale(LocaleEN) })
}

func TestConsentWaitDefault(t *testing.T) {
	for _, in := range []int{0, -1, -100} {
		if got := ConsentWait(in); got != 60*time.Second {
			t.Errorf("ConsentWait(%d) = %v, want 60s", in, got)
		}
	}
	if got := ConsentWait(25); got != 25*time.Second {
		t.Errorf("ConsentWait(25) = %v", got)
	}
	// the dialog label starts from the same effective timeout
	if txt := ConsentCountdownText(ConsentWait(0)); !strings.Contains(txt, "60") {
		t.Errorf("label for timeout_s<=0 = %q, want 60", txt)
	}
	if txt := ConsentCountdownText(0); !strings.HasPrefix(txt, "0 ") {
		t.Errorf("label at zero = %q", txt)
	}
	if txt := ConsentCountdownText(59*time.Second + 400*time.Millisecond); !strings.Contains(txt, "60") {
		t.Errorf("label rounds up: %q", txt)
	}
}

func TestRussianTextsNameTheOperator(t *testing.T) {
	ru := TextsFor(LocaleRU)
	if got := ru.IndicatorText("Анна", "manual"); got != "Подключён оператор Анна" {
		t.Errorf("manual indicator: %q", got)
	}
	if got := ru.IndicatorText("Анна", "ai"); got != "ИИ от имени Анна" {
		t.Errorf("ai indicator: %q", got)
	}
	if got := ru.ConsentHeadline("Анна", "manual"); got != "Оператор Анна запрашивает доступ к компьютеру" {
		t.Errorf("headline: %q", got)
	}
	if !strings.Contains(ru.ConsentHeadline("Анна", "ai"), "ИИ от имени Анна") {
		t.Error("ai headline")
	}
	if ru.IndicatorAbortBtn != "Прервать" || ru.ConsentAllowLabel != "Разрешить" || ru.ConsentDenyLabel != "Запретить" {
		t.Error("button labels")
	}
	if got := ru.ConsentPurposeLine(""); got != "Цель: не указана" {
		t.Errorf("empty purpose: %q", got)
	}
	if got := ru.ConsentCountdownText(59*time.Second + 400*time.Millisecond); got != "Осталось 60 с. Без ответа доступ будет запрещён." {
		t.Errorf("countdown: %q", got)
	}
	if got := ru.QuickConnectingText("Анна"); got != "Подключение к оператору Анна…" {
		t.Errorf("quick connecting: %q", got)
	}
	if got, want := ru.ConsentWindowTitle(), brand.DisplayName+" — запрос доступа"; got != want {
		t.Errorf("consent title %q, want %q", got, want)
	}
	if got, want := ru.QuickWindowTitle(), brand.DisplayName+" — быстрая помощь"; got != want {
		t.Errorf("quick title %q, want %q", got, want)
	}
}

func TestEnglishTextsNameTheOperator(t *testing.T) {
	en := TextsFor(LocaleEN)
	if got := en.IndicatorText("Anna", "manual"); got != "Operator Anna is connected" {
		t.Errorf("manual indicator: %q", got)
	}
	if got := en.IndicatorText("Anna", "ai"); got != "AI on behalf of Anna" {
		t.Errorf("ai indicator: %q", got)
	}
	if got := en.ConsentHeadline("Anna", "manual"); got != "Operator Anna requests access to this computer" {
		t.Errorf("headline: %q", got)
	}
	if got := en.ConsentJoinHeadline("Anna", "ai"); got != "AI on behalf of Anna requests to join the current session" {
		t.Errorf("join headline: %q", got)
	}
	if got := en.ConsentConnectedLine([]string{"Bob", "Eve"}); got != "Already connected: Bob, Eve" {
		t.Errorf("connected: %q", got)
	}
	if en.IndicatorAbortBtn != "Abort" || en.ConsentAllowLabel != "Allow" || en.ConsentDenyLabel != "Deny" {
		t.Error("button labels")
	}
	if got := en.ConsentPurposeLine(""); got != "Purpose: not given" {
		t.Errorf("empty purpose: %q", got)
	}
	if got := en.ConsentCountdownText(0); got != "0 s left. Without an answer access will be denied." {
		t.Errorf("countdown: %q", got)
	}
	if got, want := en.ConsentWindowTitle(), brand.DisplayName+" — access request"; got != want {
		t.Errorf("consent title %q, want %q", got, want)
	}
	// More operators than the indicator names are summarised in the same locale.
	ops := []IndicatorOperator{{Name: "A"}, {Name: "B"}, {Name: "C"}, {Name: "D"}, {Name: "E"}}
	lines := en.IndicatorLines(ops)
	if len(lines) != MaxIndicatorOperators+1 || lines[MaxIndicatorOperators] != "… and 2 more" {
		t.Errorf("summary line: %q", lines)
	}
	if got := TextsFor(LocaleRU).IndicatorLines(ops); got[MaxIndicatorOperators] != "… и ещё 2" {
		t.Errorf("ru summary line: %q", got)
	}
}

func TestSelectLocale(t *testing.T) {
	cases := []struct {
		override, system string
		want             Locale
	}{
		{"", "", LocaleEN},
		{"", "en-US", LocaleEN},
		{"", "de-DE", LocaleEN},
		{"", "ru-RU", LocaleRU},
		{"", "ru", LocaleRU},
		{"", "ru_RU.UTF-8", LocaleRU},
		{"", "RU-ru", LocaleRU},
		{"", "rum-X", LocaleEN}, // not "ru" and not "ru-*"
		{"en", "ru-RU", LocaleEN},
		{"ru", "en-US", LocaleRU},
		{"ru-RU", "en-US", LocaleRU},
		{" RU ", "", LocaleRU},
		{"fr", "ru-RU", LocaleEN}, // an override that names an unshipped language is English, not the system language
	}
	for _, c := range cases {
		if got := SelectLocale(c.override, c.system); got != c.want {
			t.Errorf("SelectLocale(%q, %q) = %q, want %q", c.override, c.system, got, c.want)
		}
	}
}

func TestCurrentFollowsTheLangEnvironmentVariable(t *testing.T) {
	t.Cleanup(func() { UseLocale(LocaleEN) })
	t.Setenv(brand.EnvName("LANG"), "ru")
	resetLocale()
	if got := Current().Locale; got != LocaleRU {
		t.Fatalf("with %sLANG=ru: %q", brand.EnvPrefix, got)
	}
	t.Setenv(brand.EnvName("LANG"), "en")
	resetLocale()
	if got := Current().Locale; got != LocaleEN {
		t.Fatalf("with %sLANG=en: %q", brand.EnvPrefix, got)
	}
	UseLocale(LocaleRU)
	if Current().ConsentAllowLabel != "Разрешить" {
		t.Fatal("UseLocale(ru)")
	}
	if got := ConsentPurposeLine(""); got != "Цель: не указана" {
		t.Fatalf("package-level helpers follow the process locale: %q", got)
	}
}

func TestEveryLocaleHasEveryText(t *testing.T) {
	for l, tx := range texts {
		v := reflect.ValueOf(*tx)
		for i := 0; i < v.NumField(); i++ {
			if v.Field(i).Kind() == reflect.String && v.Field(i).String() == "" {
				t.Errorf("locale %s: empty text %s", l, v.Type().Field(i).Name)
			}
		}
	}
}

func TestCursorToMonitorLocal(t *testing.T) {
	mons := []Monitor{
		{I: 0, X: 0, Y: 0, W: 1920, H: 1080, Primary: true},
		{I: 1, X: -1920, Y: 100, W: 1920, H: 1080},
	}
	if x, y, ok := CursorToMonitorLocal(mons, 1, -1900, 150); !ok || x != 20 || y != 50 {
		t.Errorf("secondary: %d,%d ok=%v", x, y, ok)
	}
	if x, y, ok := CursorToMonitorLocal(mons, 0, 10, 20); !ok || x != 10 || y != 20 {
		t.Errorf("primary: %d,%d ok=%v", x, y, ok)
	}
	if _, _, ok := CursorToMonitorLocal(mons, 0, -5, 20); ok {
		t.Error("pointer on the other monitor must not be reported")
	}
	if _, _, ok := CursorToMonitorLocal(mons, 7, 0, 0); ok {
		t.Error("unknown monitor")
	}
}
