// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

// The tray chat model with the company field and the bot sender label (design: support requests as bot topics,
// section 12). Written from the design only.

import (
	"fmt"
	"strings"
	"testing"
)

func cmStr(s string) *string { return &s }

func cmCfg(chat string, name, company *string) TrayConfigMsg {
	return TrayConfigMsg{T: "tray_config", Chat: chat, Login: `PC\u`, PCName: "PC", FullName: name, Company: company}
}

func TestCompanyModelNeedNameWhenNameOrCompanyMissing(t *testing.T) {
	cases := []struct {
		name, company *string
		need          bool
	}{
		{nil, nil, true},
		{cmStr("Ann"), nil, true}, // an upgraded user: the form shows, the name filled in
		{nil, cmStr("Acme"), true},
		{cmStr("Ann"), cmStr("Acme"), false},
	}
	for i, c := range cases {
		m := newChatModel()
		m.SetConfig(cmCfg("available", c.name, c.company))
		v := m.View(TextsFor(LocaleEN))
		if v.NeedName != c.need {
			t.Errorf("case %d: NeedName = %v, want %v (%+v)", i, v.NeedName, c.need, v)
		}
		if c.name != nil && v.FullName != *c.name {
			t.Errorf("case %d: FullName %q", i, v.FullName)
		}
		wantCompany := ""
		if c.company != nil {
			wantCompany = *c.company
		}
		if v.Company != wantCompany {
			t.Errorf("case %d: Company %q, want %q", i, v.Company, wantCompany)
		}
	}
}

func TestCompanyModelSentRefusedWithoutCompany(t *testing.T) {
	m := newChatModel()
	m.SetConfig(cmCfg("available", cmStr("Ann"), nil))
	if m.Sent("c1", "hi") {
		t.Fatal("a message was accepted with a name but no company")
	}
	m.SetConfig(cmCfg("available", cmStr("Ann"), cmStr("Acme")))
	if !m.Sent("c1", "hi") {
		t.Fatal("a message with name and company was refused")
	}
}

func TestCompanyModelProfileResultFillsBoth(t *testing.T) {
	m := newChatModel()
	m.SetConfig(cmCfg("available", nil, nil))
	m.ProfileResult(ProfileResultMsg{T: "profile_result", OK: true, FullName: "Ann", Company: "Acme"})
	v := m.View(TextsFor(LocaleEN))
	if v.NeedName || v.FullName != "Ann" || v.Company != "Acme" {
		t.Fatalf("after profile_result ok: %+v", v)
	}
	// a refused profile shows the invalid text and keeps the form
	m2 := newChatModel()
	m2.SetConfig(cmCfg("available", nil, nil))
	m2.ProfileResult(ProfileResultMsg{T: "profile_result", OK: false, Error: ErrCodeInvalid})
	v = m2.View(TextsFor(LocaleEN))
	if !v.NeedName || v.NameError == "" {
		t.Fatalf("after profile_result invalid: %+v", v)
	}
}

func TestCompanyBotSenderLabelEnRu(t *testing.T) {
	en, ru := TextsFor(LocaleEN).Chat, TextsFor(LocaleRU).Chat
	if got := en.SenderLabel("Maria", "bot"); got != "Maria (support)" {
		t.Errorf("en bot label %q", got)
	}
	if got := ru.SenderLabel("Мария Петрова", "bot"); got != "Мария Петрова (поддержка)" {
		t.Errorf("ru bot label %q", got)
	}
	// ai and manual are unchanged
	if got := en.SenderLabel("Alice", "manual"); got != "Alice" {
		t.Errorf("manual %q", got)
	}
	if got := en.SenderLabel("Alice", "ai"); got != fmt.Sprintf(en.AIFrom, "Alice") || !strings.Contains(got, "Alice") || got == "Alice" {
		t.Errorf("ai %q", got)
	}
	if got := ru.SenderLabel("Алиса", "manual"); got != "Алиса" {
		t.Errorf("ru manual %q", got)
	}
}

func TestCompanyBotMessageRendersWithSupportSuffix(t *testing.T) {
	m := newChatModel()
	m.SetConfig(cmCfg("available", cmStr("Ann"), cmStr("Acme")))
	rid := "rq_" + strings.Repeat("a", 20)
	m.Thread(ChatThreadMsg{T: "chat_thread", RequestID: &rid, State: cmStr("open"), LastID: 2, Messages: raw([]map[string]any{
		{"id": 1, "from": "user", "text": "help", "status": "stored", "full_name": "Ann"},
		{"id": 2, "from": "support", "text": "reboot, please", "operator": "Мария Петрова", "kind": "bot", "shown": false},
	})})
	v := m.View(TextsFor(LocaleRU))
	if len(v.Lines) != 2 || v.Lines[1].Label != "Мария Петрова (поддержка)" || v.Lines[1].Mine {
		t.Fatalf("%+v", v.Lines)
	}
	if v := m.View(TextsFor(LocaleEN)); v.Lines[1].Label != "Мария Петрова (support)" {
		t.Fatalf("en %+v", v.Lines)
	}
	// a live chat_msg of the same kind
	m.Msg(ChatMsgMsg{T: "chat_msg", RequestID: rid, Msg: raw(map[string]any{"id": 3, "from": "support", "text": "done", "operator": "Олег", "kind": "bot"})})
	v = m.View(TextsFor(LocaleRU))
	if len(v.Lines) != 3 || v.Lines[2].Label != "Олег (поддержка)" {
		t.Fatalf("%+v", v.Lines)
	}
}

func TestCompanyTextsExistInBothLanguages(t *testing.T) {
	en, ru := TextsFor(LocaleEN).Chat, TextsFor(LocaleRU).Chat
	if en.CompanyLabel != "Company" || ru.CompanyLabel != "Компания" {
		t.Errorf("CompanyLabel %q / %q", en.CompanyLabel, ru.CompanyLabel)
	}
	if strings.TrimSpace(en.CompanyInvalid) == "" || strings.TrimSpace(ru.CompanyInvalid) == "" {
		t.Error("CompanyInvalid is empty")
	}
	if en.BotFrom != "%s (support)" || ru.BotFrom != "%s (поддержка)" {
		t.Errorf("BotFrom %q / %q", en.BotFrom, ru.BotFrom)
	}
	if ru.NamePrompt != "Укажите ваше ФИО и компанию, чтобы поддержка знала, кто пишет." {
		t.Errorf("ru NamePrompt %q", ru.NamePrompt)
	}
	if !strings.Contains(strings.ToLower(en.NamePrompt), "company") {
		t.Errorf("en NamePrompt does not mention the company: %q", en.NamePrompt)
	}
	if got := fmt.Sprintf(en.YouAre, "Ann", "Acme"); got != "You: Ann, Acme" {
		t.Errorf("en YouAre %q", got)
	}
	if got := fmt.Sprintf(ru.YouAre, "Ann", "Acme"); got != "Вы: Ann, Acme" {
		t.Errorf("ru YouAre %q", got)
	}
	if got := en.Reason("company_required"); got != "enter your company" {
		t.Errorf("en reason %q", got)
	}
	if got := ru.Reason("company_required"); got != "укажите компанию" {
		t.Errorf("ru reason %q", got)
	}
	// the failed-message status of a refused send uses the translated reason, not the code
	if st := en.Failed("company_required"); strings.Contains(st, "company_required") || !strings.Contains(st, "enter your company") {
		t.Errorf("failed status %q", st)
	}
}
