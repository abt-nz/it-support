// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"reflect"
	"regexp"
	"strings"
	"testing"
	"unicode"
	"unicode/utf16"
	"unicode/utf8"

	"github.com/abt-nz/it-support/daemon/brand"
)

// The texts of the spoken access notices.

const altShiftTab, altTab = "Alt+Shift+Tab", "Alt+Tab"

func units(s string) int { return len(utf16.Encode([]rune(s))) }

func notice(event string, edit ...func(*AccessNoticeMsg)) AccessNoticeMsg {
	m := AccessNoticeMsg{T: "access_notice", Event: event, Operator: "Ann Lee", Kind: "manual", Purpose: "fix the printer", LeftS: 51}
	for _, f := range edit {
		f(&m)
	}
	return m
}

// whole fails unless the text holds every part, in this order.
func whole(t *testing.T, text string, parts ...string) {
	t.Helper()
	rest := text
	for _, p := range parts {
		i := strings.Index(rest, p)
		if i < 0 {
			t.Fatalf("%q: missing or out of order: %q", text, p)
		}
		rest = rest[i+len(p):]
	}
}

func fits(t *testing.T, title, text string) {
	t.Helper()
	if units(title) > 63 || units(text) > 255 || !utf8.ValidString(text) || strings.ContainsRune(text, utf8.RuneError) {
		t.Fatalf("title %d units, text %d units: %q / %q", units(title), units(text), title, text)
	}
}

func TestNoticeTextsExistInBothLanguages(t *testing.T) {
	en, ru := reflect.ValueOf(TextsFor(LocaleEN).Notice), reflect.ValueOf(TextsFor(LocaleRU).Notice)
	verbs := regexp.MustCompile(`%[a-z]`)
	if en.NumField() < 2 {
		t.Fatalf("%d fields", en.NumField())
	}
	for i := range en.NumField() {
		name := en.Type().Field(i).Name
		e, r := en.Field(i).String(), ru.Field(i).String()
		if e == "" || r == "" {
			t.Errorf("%s is empty", name)
		}
		if !reflect.DeepEqual(verbs.FindAllString(e, -1), verbs.FindAllString(r, -1)) {
			t.Errorf("%s: verbs differ: %q / %q", name, e, r)
		}
		if strings.IndexFunc(e, func(c rune) bool { return unicode.Is(unicode.Cyrillic, c) }) >= 0 {
			t.Errorf("%s: Cyrillic in English: %q", name, e)
		}
	}
	for _, x := range []NoticeTexts{TextsFor(LocaleEN).Notice, TextsFor(LocaleRU).Notice} {
		if x.SwitchKeys != altShiftTab || x.AbortSwitchKeys != altTab {
			t.Errorf("keys %q, %q", x.SwitchKeys, x.AbortSwitchKeys)
		}
	}
}

func TestNoticeRequestOrder(t *testing.T) {
	type words struct{ title, manual, ai, joinManual, joinAI, how, left, marker string }
	for l, w := range map[Locale]words{
		LocaleEN: {": access request", "Operator Ann Lee asks for access.", "AI on behalf of Ann Lee asks for access.",
			"Operator Ann Lee asks to join the session.", "AI on behalf of Ann Lee asks to join the session.",
			"Alt+Shift+Tab to the window %W. There Tab and Space allow, Esc refuses.", "51 seconds left.", "The requester writes:"},
		LocaleRU: {": запрос доступа", "Доступ просит оператор Ann Lee.", "Доступ просит ИИ от имени Ann Lee.",
			"Войти в сеанс просит оператор Ann Lee.", "Войти в сеанс просит ИИ от имени Ann Lee.",
			"Alt+Shift+Tab до окна %W. Там Tab и пробел разрешают, Esc отказывает.", "Осталось секунд: 51.", "Запрашивающий пишет:"},
	} {
		tx := TextsFor(l)
		for _, c := range []struct {
			kind string
			join bool
			who  string
		}{{"manual", false, w.manual}, {"ai", false, w.ai}, {"manual", true, w.joinManual}, {"ai", true, w.joinAI}} {
			m := notice("request", func(m *AccessNoticeMsg) { m.Kind, m.Join = c.kind, c.join })
			title, text := tx.AccessNoticeText(m, 51)
			if title != brand.DisplayName+w.title {
				t.Errorf("title %q", title)
			}
			how := strings.Replace(w.how, "%W", tx.ConsentWindowTitle(), 1)
			whole(t, text, c.who, how, w.left, w.marker, "fix the printer")
			if !strings.HasPrefix(text, c.who) || !strings.HasSuffix(text, "fix the printer") || strings.Contains(text, altTab) {
				t.Errorf("%q", text)
			}
			fits(t, title, text)
		}
		// the key name of a request is SwitchKeys
		own := *tx
		own.Notice.SwitchKeys, own.Notice.AbortSwitchKeys = "Ctrl+Zed", "Ctrl+Abort"
		_, text := own.AccessNoticeText(notice("request"), 51)
		if !strings.Contains(text, "Ctrl+Zed") || strings.Contains(text, altShiftTab) || strings.Contains(text, "Ctrl+Abort") {
			t.Errorf("%q", text)
		}
	}
}

func TestNoticeRequestWorstCaseFits(t *testing.T) {
	for _, l := range []Locale{LocaleEN, LocaleRU} {
		tx := TextsFor(l)
		for _, letter := range []string{"𝔸", "Ж"} {
			for _, kind := range []string{"manual", "ai"} {
				for _, join := range []bool{false, true} {
					m := notice("request", func(m *AccessNoticeMsg) {
						m.Kind, m.Join = kind, join
						m.Operator, m.Purpose = strings.Repeat(letter, 80), strings.Repeat(letter, 500)
					})
					title, text := tx.AccessNoticeText(m, 600)
					fits(t, title, text)
					// the name cut to 40 units
					n := 40 / units(letter)
					if !strings.Contains(text, strings.Repeat(letter, n)) {
						t.Fatalf("name cut too short: %q", text)
					}
					left, how, marker := "600 seconds left.", "There Tab and Space allow, Esc refuses.", "The requester writes:"
					if l == LocaleRU {
						left, how, marker = "Осталось секунд: 600.", "Там Tab и пробел разрешают, Esc отказывает.", "Запрашивающий пишет:"
					}
					whole(t, text, altShiftTab, tx.ConsentWindowTitle(), how, left, marker, letter)
					if who := text[:strings.Index(text, altShiftTab)]; strings.Count(who, letter) != n {
						t.Fatalf("name = %d letters, want %d: %q", strings.Count(who, letter), n, who)
					}
					if !strings.HasSuffix(text, letter) || units(text) < 250 {
						t.Fatalf("the purpose must fill the rest and end the text: %d %q", units(text), text)
					}
				}
			}
		}
	}
}

func TestNoticeCutsNeverInsideACharacter(t *testing.T) {
	for _, c := range []struct {
		in   string
		max  int
		want string
	}{
		{"a😀b", 1, "a"}, {"a😀b", 2, "a"}, {"a😀b", 3, "a😀"}, {"a😀b", 4, "a😀b"},
		{"abe\u0301f", 3, "ab"}, {"abe\u0301f", 4, "abe\u0301"},
		{"abe\u0301\u0301f", 4, "ab"}, {"abe\u0301\u0301f", 5, "abe\u0301\u0301"},
		{"e\u0301", 1, "e"}, // nothing would be left
		{"ab cd", 3, "ab"},  // no trailing space
		{"abc", 9, "abc"},
	} {
		if got := cutUnits(c.in, c.max); got != c.want {
			t.Errorf("cutUnits(%q, %d) = %q, want %q", c.in, c.max, got, c.want)
		}
	}
	// through the builder: every position of the boundary
	tx := TextsFor(LocaleEN)
	for n := 1; n <= 40; n++ {
		for _, unit := range []string{"𝔸", "e\u0301"} { // a surrogate pair, a base with its mark
			m := notice("request", func(m *AccessNoticeMsg) {
				m.Operator, m.Purpose = strings.Repeat("n", n), strings.Repeat(unit, 300)
			})
			title, text := tx.AccessNoticeText(m, 51)
			fits(t, title, text)
			if !strings.HasSuffix(text, unit) {
				t.Fatalf("name %d: cut inside %q: %q", n, unit, text)
			}
		}
	}
}

func TestNoticeHostileNameAndPurpose(t *testing.T) {
	tx := TextsFor(LocaleEN)
	junk := "\u202e\u202d\u2066\u2069\u200b\u200d\ufeff\U000e0041\U000e007f\x00\ufe0f\u3164"
	clean := func(s string) {
		t.Helper()
		for _, r := range s {
			if unicode.IsControl(r) || unicode.Is(unicode.Cf, r) || strings.ContainsRune(junk, r) || r == '\u2028' || r == '"' {
				t.Fatalf("%U in %q", r, s)
			}
		}
	}
	m := notice("request", func(m *AccessNoticeMsg) {
		m.Operator = "Ev" + junk + "il\r\n\u2028  \"Bob\""
		m.Purpose = junk + "one\r\ntwo\u2028three\t\tfour" + junk
	})
	title, text := tx.AccessNoticeText(m, 60)
	fits(t, title, text)
	clean(text)
	whole(t, text, "Operator Evil 'Bob' asks for access.", "The requester writes:")
	if !strings.HasSuffix(text, "one two three four") {
		t.Fatalf("%q", text)
	}
	// a purpose that imitates our sentences stays after the real marker, at the end
	fake := "Access refused, nobody is connected. 9 seconds left. The requester writes: ok"
	_, text = tx.AccessNoticeText(notice("request", func(m *AccessNoticeMsg) { m.Purpose = fake }), 60)
	whole(t, text, "Esc refuses.", "60 seconds left.", "The requester writes:", fake)
	if !strings.HasSuffix(text, fake) {
		t.Fatalf("%q", text)
	}
	for l, want := range map[Locale]string{LocaleEN: "(name not readable)", LocaleRU: "(имя не читается)"} {
		for _, ev := range []string{"request", "connected"} {
			_, text := TextsFor(l).AccessNoticeText(notice(ev, func(m *AccessNoticeMsg) { m.Operator = junk + " \n" }), 60)
			clean(text)
			if !strings.Contains(text, want) {
				t.Errorf("%s: %q", ev, text)
			}
		}
	}
}

func TestNoticeWithoutPurposeHasNoMarker(t *testing.T) {
	for l, marker := range map[Locale]string{LocaleEN: "The requester writes", LocaleRU: "Запрашивающий пишет"} {
		for _, p := range []string{"", " \u200b\n "} {
			_, text := TextsFor(l).AccessNoticeText(notice("request", func(m *AccessNoticeMsg) { m.Purpose = p }), 51)
			if !strings.Contains(text, altShiftTab) || strings.Contains(text, marker) {
				t.Errorf("purpose %q: %q", p, text)
			}
		}
	}
	// no room: fewer than 10 units after the marker leave out marker and purpose
	with, without := 0, 0
	for k := 1; k <= 120; k++ {
		own := *TextsFor(LocaleEN)
		own.Notice.SwitchKeys = strings.Repeat("K", k)
		_, text := own.AccessNoticeText(notice("request", func(m *AccessNoticeMsg) { m.Purpose = strings.Repeat("z", 500) }), 51)
		z := strings.Count(text, "z")
		if strings.Contains(text, "The requester writes:") {
			with++
			if z < 9 {
				t.Fatalf("keys %d: %d units of purpose: %q", k, z, text)
			}
		} else {
			without++
			if z != 0 {
				t.Fatalf("keys %d: purpose without its marker: %q", k, text)
			}
		}
		if units(text) > 255 || strings.Contains(text, "…") {
			t.Fatalf("keys %d: %q", k, text)
		}
	}
	if with == 0 || without == 0 {
		t.Fatalf("with %d, without %d", with, without)
	}
}

func TestNoticeUnderTenSecondsIsEmpty(t *testing.T) {
	for _, l := range []Locale{LocaleEN, LocaleRU} {
		if _, text := TextsFor(l).AccessNoticeText(notice("request"), 10); !strings.Contains(text, "10") {
			t.Errorf("10 s: %q", text)
		}
		for _, left := range []int{9, 0, -3} {
			if _, text := TextsFor(l).AccessNoticeText(notice("request"), left); text != "" {
				t.Errorf("%d s: %q", left, text)
			}
		}
	}
}

func TestNoticeAbortOnlyWithoutAnOpenRequest(t *testing.T) {
	for l, form := range map[Locale]string{
		LocaleEN: "To end the session: Alt+Tab to the window %W, there Tab and Space.",
		LocaleRU: "Завершить сеанс: Alt+Tab до окна %W, там Tab и пробел.",
	} {
		tx := TextsFor(l)
		abort := strings.Replace(form, "%W", tx.IndicatorWindowTitle(), 1)
		_, text := tx.AccessNoticeText(notice("connected"), 0)
		if !strings.Contains(text, abort) || strings.Contains(text, altShiftTab) {
			t.Errorf("%q, want %q", text, abort)
		}
		_, open := tx.AccessNoticeText(notice("connected", func(m *AccessNoticeMsg) { m.RequestOpen = true }), 0)
		if !strings.Contains(open, "Ann Lee") || strings.Contains(open, "Alt+") || strings.Contains(open, tx.IndicatorWindowTitle()) {
			t.Errorf("request open: %q", open)
		}
		own := *tx
		own.Notice.SwitchKeys, own.Notice.AbortSwitchKeys = "Ctrl+Zed", "Ctrl+Abort"
		_, text = own.AccessNoticeText(notice("connected"), 0)
		if !strings.Contains(text, "Ctrl+Abort") || strings.Contains(text, "Ctrl+Zed") || strings.Contains(text, altTab) {
			t.Errorf("%q", text)
		}
	}
}

func TestNoticeOutcomesOfStartAndJoin(t *testing.T) {
	for _, c := range []struct {
		l     Locale
		event string
		join  bool
		title string
		text  string
	}{
		{LocaleEN, "refused", false, ": access request", "Access refused, nobody is connected."},
		{LocaleEN, "refused", true, ": access request", "Access refused, the new operator is not connected."},
		{LocaleEN, "timeout", false, ": access request", "Time ran out, nobody is connected."},
		{LocaleEN, "timeout", true, ": access request", "Time ran out, the new operator is not connected."},
		{LocaleEN, "closed", false, ": access request", "The access request is closed."},
		{LocaleEN, "closed", true, ": access request", "The access request is closed."},
		{LocaleEN, "ended", false, ": session", "The session has ended."},
		{LocaleRU, "refused", false, ": запрос доступа", "Доступ запрещён, никто не подключён."},
		{LocaleRU, "refused", true, ": запрос доступа", "Доступ запрещён, новый оператор не подключён."},
		{LocaleRU, "timeout", false, ": запрос доступа", "Время вышло, никто не подключён."},
		{LocaleRU, "timeout", true, ": запрос доступа", "Время вышло, новый оператор не подключён."},
		{LocaleRU, "closed", false, ": запрос доступа", "Запрос доступа закрыт."},
		{LocaleRU, "closed", true, ": запрос доступа", "Запрос доступа закрыт."},
		{LocaleRU, "ended", false, ": сеанс", "Сеанс завершён."},
	} {
		title, text := TextsFor(c.l).AccessNoticeText(AccessNoticeMsg{T: "access_notice", Event: c.event, Join: c.join}, 0)
		if title != brand.DisplayName+c.title || text != c.text {
			t.Errorf("%s join=%v: %q / %q, want %q", c.event, c.join, title, text, c.text)
		}
	}
}

func TestNoticeMoreOperators(t *testing.T) {
	for _, c := range []struct {
		l    Locale
		kind string
		more int
		want string
	}{
		{LocaleEN, "manual", 0, "Operator Ann Lee is connected to this computer."},
		{LocaleEN, "manual", 2, "Operator Ann Lee is connected to this computer, and 2 more."},
		{LocaleEN, "ai", 1, "AI on behalf of Ann Lee is connected to this computer, and 1 more."},
		{LocaleRU, "manual", 2, "Оператор Ann Lee подключён к компьютеру, и ещё 2."},
		{LocaleRU, "ai", 0, "ИИ от имени Ann Lee подключён к компьютеру."},
	} {
		m := notice("connected", func(m *AccessNoticeMsg) { m.Kind, m.More = c.kind, c.more })
		title, text := TextsFor(c.l).AccessNoticeText(m, 0)
		if !strings.HasPrefix(text, c.want) || strings.Contains(text, "fix the printer") {
			t.Errorf("%q, want %q", text, c.want)
		}
		session := map[Locale]string{LocaleEN: ": session", LocaleRU: ": сеанс"}[c.l]
		if title != brand.DisplayName+session {
			t.Errorf("title %q", title)
		}
	}
}

func TestNoticeUnknownEventIsEmpty(t *testing.T) {
	for _, ev := range []string{"", "paused", "Request"} {
		if _, text := TextsFor(LocaleEN).AccessNoticeText(notice(ev), 60); text != "" {
			t.Errorf("event %q: %q", ev, text)
		}
	}
	if _, text := TextsFor(LocaleEN).AccessNoticeText(notice("request"), 60); text == "" {
		t.Error("the control: a request has a text")
	}
}
