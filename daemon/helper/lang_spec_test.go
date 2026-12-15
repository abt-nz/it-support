// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"strings"
	"testing"

	"github.com/abt-nz/it-support/daemon/brand"
)

func TestLocaleSelectionSpec(t *testing.T) {
	cases := []struct {
		override, sys string
		want          Locale
	}{
		{"", "", LocaleEN},
		{"", "en-US", LocaleEN},
		{"", "de-DE", LocaleEN},
		{"", "ru-RU", LocaleRU},
		{"", "ru_RU.UTF-8", LocaleRU},
		{"en", "ru-RU", LocaleEN},
		{"ru", "en-US", LocaleRU},
		{"RU-ru", "", LocaleRU},
	}
	for _, c := range cases {
		if got := SelectLocale(c.override, c.sys); got != c.want {
			t.Errorf("SelectLocale(%q,%q)=%q want %q", c.override, c.sys, got, c.want)
		}
	}
}

func TestTextsLanguageAndBrandTitle(t *testing.T) {
	en := TextsFor(LocaleEN).ConsentWindowTitle()
	ru := TextsFor(LocaleRU).ConsentHeadline("Ivan", "support")
	if !strings.Contains(en, brand.DisplayName) {
		t.Errorf("title %q lacks brand name", en)
	}
	enH := TextsFor(LocaleEN).ConsentHeadline("Ivan", "support")
	if strings.ContainsAny(enH, "абвгдежзийклмнопрстуфхцчшщыэюя") {
		t.Errorf("English text has Cyrillic: %q", enH)
	}
	if !strings.ContainsAny(strings.ToLower(ru), "абвгдежзийклмнопрстуфхцчшщыэюя") {
		t.Errorf("Russian text has no Cyrillic: %q", ru)
	}
}

func TestLangEnvOverrideUsesPrefix(t *testing.T) {
	old := brand.EnvPrefix
	brand.EnvPrefix = "ACME_SUPPORT_"
	defer func() { brand.EnvPrefix = old }()
	t.Setenv("ACME_SUPPORT_LANG", "ru")
	t.Setenv("IT_SUPPORT_LANG", "en")
	if got := SelectLocale(brand.Getenv("LANG"), "en-US"); got != LocaleRU {
		t.Fatalf("got %q", got)
	}
}
