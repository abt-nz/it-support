// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"testing"

	"github.com/abt-nz/it-support/daemon/brand"
)

// The service resolves the console user's UI language and passes it to the helper (--ui-lang): it decides the texts,
// the helper's own OS lookup (the SYSTEM account's language in service mode) is only the fallback, and
// <prefix>LANG still overrides both.
func TestUILanguageHintFromTheService(t *testing.T) {
	t.Cleanup(func() { SetUILanguage(""); UseLocale(LocaleEN) })
	t.Setenv(brand.EnvName("LANG"), "")

	SetUILanguage("ru-RU")
	if got := Current(); got != TextsFor(LocaleRU) {
		t.Fatal("ru-RU hint did not select Russian")
	}
	SetUILanguage("en-US")
	if got := Current(); got != TextsFor(LocaleEN) {
		t.Fatal("en-US hint did not select English")
	}
	SetUILanguage("de-DE")
	if got := Current(); got != TextsFor(LocaleEN) {
		t.Fatal("de-DE hint did not select English")
	}

	t.Setenv(brand.EnvName("LANG"), "ru")
	SetUILanguage("en-US")
	if got := Current(); got != TextsFor(LocaleRU) {
		t.Fatal("the LANG override must win over the hint")
	}
	t.Setenv(brand.EnvName("LANG"), "en")
	SetUILanguage("ru-RU")
	if got := Current(); got != TextsFor(LocaleEN) {
		t.Fatal("the LANG override must win over the hint")
	}
}

func TestNoHintFallsBackToTheProcessLanguage(t *testing.T) {
	t.Cleanup(func() { SetUILanguage(""); UseLocale(LocaleEN) })
	t.Setenv(brand.EnvName("LANG"), "")
	t.Setenv("LC_ALL", "ru_RU.UTF-8") // the headless build's systemUILanguage reads the locale variables
	SetUILanguage("")
	if systemUILanguage() == "ru_RU.UTF-8" && Current() != TextsFor(LocaleRU) {
		t.Fatal("without a hint the process language decides")
	}
}
