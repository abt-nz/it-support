// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

// Every string of the support-request window exists in English and Russian (PROTOCOL.md "The tray host window (chat only)":
// texts by the user's Windows UI language, English and Russian at least).

import (
	"reflect"
	"regexp"
	"strings"
	"testing"
	"unicode"

	"github.com/abt-nz/it-support/daemon/brand"
)

func ctHasCyrillic(s string) bool {
	for _, r := range s {
		if unicode.Is(unicode.Cyrillic, r) {
			return true
		}
	}
	return false
}

func ctHasLatinLetter(s string) bool {
	for _, r := range s {
		if unicode.Is(unicode.Latin, r) {
			return true
		}
	}
	return false
}

var ctVerb = regexp.MustCompile(`%[sd]`)

func TestCT_EveryChatStringExistsInEnglishAndRussian(t *testing.T) {
	en, ru := TextsFor(LocaleEN).Chat, TextsFor(LocaleRU).Chat
	ve, vr := reflect.ValueOf(en), reflect.ValueOf(ru)
	typ := ve.Type()
	n := 0
	for i := 0; i < typ.NumField(); i++ {
		f := typ.Field(i)
		if !f.IsExported() || f.Type.Kind() != reflect.String {
			continue
		}
		n++
		e, r := ve.Field(i).String(), vr.Field(i).String()
		if strings.TrimSpace(e) == "" {
			t.Errorf("%s: empty in English", f.Name)
		}
		if strings.TrimSpace(r) == "" {
			t.Errorf("%s: empty in Russian", f.Name)
			continue
		}
		if ctHasCyrillic(e) {
			t.Errorf("%s: English text has Cyrillic: %q", f.Name, e)
		}
		if ctHasLatinLetter(ctVerb.ReplaceAllString(e, "")) && (!ctHasCyrillic(r) || r == e) {
			t.Errorf("%s: Russian text is not translated: %q", f.Name, r)
		}
		if len(ctVerb.FindAllString(e, -1)) != len(ctVerb.FindAllString(r, -1)) {
			t.Errorf("%s: format verbs differ: %q vs %q", f.Name, e, r)
		}
		if strings.Contains(e, "<") || strings.Contains(r, "<") {
			t.Errorf("%s: markup in a plain-text string", f.Name)
		}
	}
	if n < 20 {
		t.Fatalf("only %d chat strings found", n)
	}
}

func TestCT_ContractStringsAreWordedAsInTheContract(t *testing.T) {
	en := TextsFor(LocaleEN).Chat
	for field, want := range map[string]string{
		"ChatHeader":      "Chat with support",
		"MenuChat":        "Chat with support",
		"MenuExit":        "Exit",
		"NameLabel":       "Full name",
		"NameSave":        "Save",
		"Send":            "Send",
		"Unsupported":     "Chat with support is not available",
		"Closed":          "Closed by support",
		"StatusSending":   "Sending…",
		"StatusDelivered": "Delivered, awaiting reply",
		"StatusRead":      "Read by support",
		"StatusWaiting":   "Waiting for connection…",
		"You":             "You",
	} {
		if got := reflect.ValueOf(en).FieldByName(field).String(); got != want {
			t.Errorf("%s = %q, want %q", field, got, want)
		}
	}
	if got := en.Failed("outbox_full"); !strings.HasPrefix(got, "Not delivered: ") {
		t.Errorf("Failed = %q", got)
	}
	if got := en.SenderLabel("Eve", "ai"); got != "AI on behalf of Eve" {
		t.Errorf("AI label %q", got)
	}
	if got := en.SenderLabel("Eve", "manual"); got != "Eve" {
		t.Errorf("operator label %q", got)
	}
	if got := en.YouAre; !strings.Contains(got, "You") || !strings.Contains(got, "%s") {
		t.Errorf("YouAre %q", got)
	}
}

func TestCT_ErrorReasonsAreTranslatedForEveryCode(t *testing.T) {
	codes := []string{"name_required", "outbox_full", "unsupported", "text_invalid", "text_too_long", "rate_limited",
		"too_many_requests", "journal_failed", "store_failed", "unavailable", "bad_request"}
	en, ru := TextsFor(LocaleEN).Chat, TextsFor(LocaleRU).Chat
	for _, c := range codes {
		e, r := en.Reason(c), ru.Reason(c)
		if e == c || e == "" || ctHasCyrillic(e) {
			t.Errorf("EN reason of %s: %q", c, e)
		}
		if r == c || r == "" || !ctHasCyrillic(r) {
			t.Errorf("RU reason of %s: %q", c, r)
		}
		if !strings.Contains(en.Failed(c), e) || !strings.Contains(ru.Failed(c), r) {
			t.Errorf("Failed(%s) lacks the reason", c)
		}
	}
	if got := en.Reason("some_new_code"); got != "some_new_code" {
		t.Errorf("an unknown code is shown as it is, got %q", got)
	}
}

func TestCT_AILabelAndTooltipInBothLanguages(t *testing.T) {
	for _, l := range []Locale{LocaleEN, LocaleRU} {
		tx := TextsFor(l)
		ai := tx.Chat.SenderLabel("Eve", "ai")
		if !strings.Contains(ai, "Eve") || ai == "Eve" {
			t.Errorf("%v: AI label %q", l, ai)
		}
		if l == LocaleRU && !ctHasCyrillic(ai) {
			t.Errorf("RU AI label %q", ai)
		}
		bare := tx.TrayTooltip(nil)
		if !strings.Contains(bare, brand.DisplayName) {
			t.Errorf("%v: tooltip without a session %q must name the product", l, bare)
		}
		// round 2: the tray host has no session role; the tooltip is the product name only, session or not
		with := tx.TrayTooltip([]IndicatorOperator{{Name: "Ann", Kind: "manual"}, {Name: "Eve", Kind: "ai"}})
		if with != bare || strings.Contains(with, "Ann") {
			t.Errorf("%v: tooltip %q must stay the product name", l, with)
		}
	}
}

func TestCT_RussianSelectedByUILanguageForTheChatToo(t *testing.T) {
	if got := TextsFor(SelectLocale("", "ru-RU")); got.Chat.Send == TextsFor(LocaleEN).Chat.Send {
		t.Fatalf("a Russian UI language got English chat texts: %q", got.Chat.Send)
	}
	if got := TextsFor(SelectLocale("", "en-US")); got.Chat.Send != TextsFor(LocaleEN).Chat.Send {
		t.Fatalf("an English UI language got %q", got.Chat.Send)
	}
}
