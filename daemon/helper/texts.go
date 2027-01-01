// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"

	"github.com/abt-nz/it-support/daemon/brand"
)

// DefaultConsentTimeout is how long the consent prompt waits when the
// request carries no positive timeout_s. runner.go waits exactly this long
// and the dialog label counts down from exactly this long, so the two never
// disagree.
const DefaultConsentTimeout = 60 * time.Second

// ConsentWait returns the effective consent wait for a request's
// timeout_s (<=0 means "not given" and falls back to the 60 s default).
func ConsentWait(timeoutS int) time.Duration {
	if timeoutS <= 0 {
		return DefaultConsentTimeout
	}
	return time.Duration(timeoutS) * time.Second
}

// Locale names a set of UI texts.
type Locale string

// The shipped locales. English is the default; Russian is chosen for a Windows UI language "ru*".
const (
	LocaleEN Locale = "en"
	LocaleRU Locale = "ru"
)

// Texts is everything the PC user reads, for one locale. The strings live here, not in the Windows-only UI
// files, so a test can pin them on any host. Window titles carry the product name (brand.DisplayName).
type Texts struct {
	Locale Locale

	// Consent prompt.
	ConsentTitle      string
	ConsentAllowLabel string
	ConsentDenyLabel  string
	// Indicator window.
	IndicatorTitle    string
	IndicatorAbortBtn string
	// Quick-support window.
	QuickTitle      string
	QuickCloseBtn   string
	QuickEndedText  string
	QuickBadTicket  string
	QuickNoRelay    string
	QuickFailedText string

	// Chat is the support-request window (tray host): chat pane, name form, tray menu, notifications.
	Chat ChatTexts

	// Notice is the tray host's access notifications.
	Notice NoticeTexts

	// Actions is the rows of the service's indicator that say what an AI agent does.
	Actions ActionTexts

	// Format strings: %s is the operator's name (or a list of names), %d a count.
	indicatorManual   string // the quick window's indicator line
	indicatorAI       string
	indicatorMore     string
	consentManual     string
	consentAI         string
	consentJoinManual string
	consentJoinAI     string
	connectedPrefix   string
	purposePrefix     string
	purposeNone       string
	countdown         string
	quickConnecting   string

	// The line of the installed service's indicator.
	serviceIndicatorManual string
	serviceIndicatorAI     string
}

var texts = map[Locale]*Texts{
	LocaleEN: {
		Locale:            LocaleEN,
		ConsentTitle:      "%s — access request",
		ConsentAllowLabel: "Allow",
		ConsentDenyLabel:  "Deny",
		IndicatorTitle:    "%s",
		IndicatorAbortBtn: "Abort",
		QuickTitle:        "%s — quick help",
		QuickCloseBtn:     "Close",
		QuickEndedText:    "Session ended",
		QuickBadTicket:    "The link is invalid or has already been used — ask the operator for a new one",
		QuickNoRelay:      "Could not connect to the support server. Ask the operator for a new link",
		QuickFailedText:   "Could not start the session. Close the window and ask the operator for a new link",
		indicatorManual:   "Operator %s is connected",
		indicatorAI:       "AI on behalf of %s",
		indicatorMore:     "… and %d more",

		serviceIndicatorManual: "Operator %s is connected to this computer",
		serviceIndicatorAI:     "AI on behalf of %s is connected to this computer",

		consentManual:     "Operator %s requests access to this computer",
		consentAI:         "AI on behalf of %s requests access to this computer",
		consentJoinManual: "Operator %s requests to join the current session",
		consentJoinAI:     "AI on behalf of %s requests to join the current session",
		connectedPrefix:   "Already connected: ",
		purposePrefix:     "Purpose: ",
		purposeNone:       "not given",
		countdown:         "%d s left. Without an answer access will be denied.",
		quickConnecting:   "Connecting to operator %s…",
		Chat:              chatEN,
		Notice:            noticeEN,
		Actions:           actionsEN,
	},
	LocaleRU: {
		Locale:            LocaleRU,
		ConsentTitle:      "%s — запрос доступа",
		ConsentAllowLabel: "Разрешить",
		ConsentDenyLabel:  "Запретить",
		IndicatorTitle:    "%s",
		IndicatorAbortBtn: "Прервать",
		QuickTitle:        "%s — быстрая помощь",
		QuickCloseBtn:     "Закрыть",
		QuickEndedText:    "Сеанс завершён",
		QuickBadTicket:    "Ссылка недействительна или уже использована — попросите у оператора новую",
		QuickNoRelay:      "Не удалось подключиться к серверу поддержки. Попросите у оператора новую ссылку",
		QuickFailedText:   "Не удалось начать сеанс. Закройте окно и попросите у оператора новую ссылку",
		indicatorManual:   "Подключён оператор %s",
		indicatorAI:       "ИИ от имени %s",
		indicatorMore:     "… и ещё %d",

		serviceIndicatorManual: "Оператор %s подключён к компьютеру",
		serviceIndicatorAI:     "ИИ от имени %s подключён к компьютеру",

		consentManual:     "Оператор %s запрашивает доступ к компьютеру",
		consentAI:         "ИИ от имени %s запрашивает доступ к компьютеру",
		consentJoinManual: "Оператор %s запрашивает подключение к текущему сеансу",
		consentJoinAI:     "ИИ от имени %s запрашивает подключение к текущему сеансу",
		connectedPrefix:   "Уже подключены: ",
		purposePrefix:     "Цель: ",
		purposeNone:       "не указана",
		countdown:         "Осталось %d с. Без ответа доступ будет запрещён.",
		quickConnecting:   "Подключение к оператору %s…",
		Chat:              chatRU,
		Notice:            noticeRU,
		Actions:           actionsRU,
	},
}

// TextsFor returns the texts of a locale; an unknown locale gets English.
func TextsFor(l Locale) *Texts {
	if t, ok := texts[l]; ok {
		return t
	}
	return texts[LocaleEN]
}

// SelectLocale chooses the locale: an explicit override (<brand env prefix>LANG, e.g. "ru", "en", "ru-RU") wins;
// otherwise the Windows user UI language (e.g. "ru-RU", "ru_RU.UTF-8"). Any language starting with "ru" is
// Russian, everything else English.
func SelectLocale(override, systemLang string) Locale {
	lang := strings.ToLower(strings.TrimSpace(override))
	if lang == "" {
		lang = strings.ToLower(strings.TrimSpace(systemLang))
	}
	if lang == "ru" || strings.HasPrefix(lang, "ru-") || strings.HasPrefix(lang, "ru_") {
		return LocaleRU
	}
	return LocaleEN
}

var (
	curMu sync.Mutex
	cur   *Texts
	// uiLangHint is the UI language the service resolved for the logged-on user and passed on the helper's command
	// line (--ui-lang); empty = ask the OS from inside this process (quick mode, which runs as the user).
	uiLangHint string
)

// SetUILanguage records the UI language of the PC user as resolved by the service (e.g. "ru-RU"). A service-launched
// helper runs under a duplicate of the SERVICE's token, so its own OS lookup would return the SYSTEM account's
// language, not the user's; the service therefore resolves the console user's language and passes it here.
// <brand env prefix>LANG still wins over it. Call it before the first Current().
func SetUILanguage(tag string) {
	curMu.Lock()
	uiLangHint = strings.TrimSpace(tag)
	cur = nil
	curMu.Unlock()
}

// Current is the texts in use by this process: chosen once from <brand env prefix>LANG, then the UI language the
// service passed (SetUILanguage), then the OS UI language of this process's own account.
func Current() *Texts {
	curMu.Lock()
	defer curMu.Unlock()
	if cur == nil {
		lang := uiLangHint
		if lang == "" {
			lang = systemUILanguage()
		}
		cur = TextsFor(SelectLocale(brand.Getenv("LANG"), lang))
	}
	return cur
}

// UseLocale forces the process-wide locale (tests; a build with a fixed language).
func UseLocale(l Locale) {
	curMu.Lock()
	cur = TextsFor(l)
	curMu.Unlock()
}

func (t *Texts) title(format string) string { return fmt.Sprintf(format, brand.DisplayName) }

// ConsentWindowTitle is the title of the consent prompt.
func (t *Texts) ConsentWindowTitle() string { return t.title(t.ConsentTitle) }

// IndicatorWindowTitle is the title of the indicator window.
func (t *Texts) IndicatorWindowTitle() string { return t.title(t.IndicatorTitle) }

// QuickWindowTitle is the title of the quick-support window.
func (t *Texts) QuickWindowTitle() string { return t.title(t.QuickTitle) }

// IndicatorText is the always-visible line naming one connected operator.
func (t *Texts) IndicatorText(operator, kind string) string {
	return operatorLine(operator, kind, t.indicatorManual, t.indicatorAI)
}

func operatorLine(operator, kind, manual, ai string) string {
	if kind == "ai" {
		return fmt.Sprintf(ai, operator)
	}
	return fmt.Sprintf(manual, operator)
}

// IndicatorLines is the indicator text, one line per connected operator, in connection order. More than
// MaxIndicatorOperators (never sent by a conforming service) are summarised, so nobody is hidden silently.
func (t *Texts) IndicatorLines(ops []IndicatorOperator) []string {
	return t.indicatorLines(ops, t.indicatorManual, t.indicatorAI)
}

// ServiceIndicatorLines is IndicatorLines in the words of the installed service's indicator.
func (t *Texts) ServiceIndicatorLines(ops []IndicatorOperator) []string {
	return t.indicatorLines(ops, t.serviceIndicatorManual, t.serviceIndicatorAI)
}

func (t *Texts) indicatorLines(ops []IndicatorOperator, manual, ai string) []string {
	var lines []string
	for i, o := range ops {
		if i == MaxIndicatorOperators {
			lines = append(lines, fmt.Sprintf(t.indicatorMore, len(ops)-MaxIndicatorOperators))
			break
		}
		lines = append(lines, operatorLine(o.Name, o.Kind, manual, ai))
	}
	return lines
}

// ConsentHeadline is the first line of the consent prompt.
func (t *Texts) ConsentHeadline(operator, kind string) string {
	if kind == "ai" {
		return fmt.Sprintf(t.consentAI, operator)
	}
	return fmt.Sprintf(t.consentManual, operator)
}

// ConsentJoinHeadline is the first line of the prompt of an operator who joins a session that is already running.
func (t *Texts) ConsentJoinHeadline(operator, kind string) string {
	if kind == "ai" {
		return fmt.Sprintf(t.consentJoinAI, operator)
	}
	return fmt.Sprintf(t.consentJoinManual, operator)
}

// ConsentConnectedLine names who is connected already (join prompt only).
func (t *Texts) ConsentConnectedLine(connected []string) string {
	return t.connectedPrefix + strings.Join(connected, ", ")
}

// ConsentPurposeLine is the purpose line of the consent prompt.
func (t *Texts) ConsentPurposeLine(purpose string) string {
	if purpose == "" {
		purpose = t.purposeNone
	}
	return t.purposePrefix + purpose
}

// ConsentCountdownText is the countdown label for the remaining time.
func (t *Texts) ConsentCountdownText(remaining time.Duration) string {
	secs := int((remaining + time.Second - 1) / time.Second) // round up: 0 only when time is really out
	if secs < 0 {
		secs = 0
	}
	return fmt.Sprintf(t.countdown, secs)
}

// QuickConnectingText is shown from launch until an operator is connected.
func (t *Texts) QuickConnectingText(operator string) string {
	return fmt.Sprintf(t.quickConnecting, operator)
}

// The package-level functions below use the process locale (Current).

// IndicatorText is the always-visible line naming one connected operator.
func IndicatorText(operator, kind string) string { return Current().IndicatorText(operator, kind) }

// MaxIndicatorOperators is how many operators the indicator names (the service allows 3 at once).
const MaxIndicatorOperators = 3

// IndicatorLines is the indicator text, one line per connected operator, in connection order.
func IndicatorLines(ops []IndicatorOperator) []string { return Current().IndicatorLines(ops) }

// ServiceIndicatorLines is the text of the installed service's indicator, one line per connected operator.
func ServiceIndicatorLines(ops []IndicatorOperator) []string {
	return Current().ServiceIndicatorLines(ops)
}

// IndicatorBody is IndicatorLines as the label text.
func IndicatorBody(ops []IndicatorOperator) string { return strings.Join(IndicatorLines(ops), "\n") }

// ConsentHeadline is the first line of the consent prompt.
func ConsentHeadline(operator, kind string) string { return Current().ConsentHeadline(operator, kind) }

// ConsentJoinHeadline is the first line of the prompt of an operator who joins a running session.
func ConsentJoinHeadline(operator, kind string) string {
	return Current().ConsentJoinHeadline(operator, kind)
}

// ConsentConnectedLine names who is connected already (join prompt only).
func ConsentConnectedLine(connected []string) string {
	return Current().ConsentConnectedLine(connected)
}

// ConsentPurposeLine is the purpose line of the consent prompt.
func ConsentPurposeLine(purpose string) string { return Current().ConsentPurposeLine(purpose) }

// ConsentCountdownText is the countdown label for the remaining time.
func ConsentCountdownText(remaining time.Duration) string {
	return Current().ConsentCountdownText(remaining)
}

// QuickConnectingText is shown from launch until an operator is connected.
func QuickConnectingText(operator string) string { return Current().QuickConnectingText(operator) }

// Indicator window size: the width is fixed. The height here is the rule of the quick window, one text line per
// extra operator; the service's indicator is as high as its content.
const (
	IndicatorWidth      = 360
	IndicatorBaseHeight = 90
	indicatorLineHeight = 20
)

// IndicatorHeight is the window height for n named operators (at least one line, at most MaxIndicatorOperators + 1 summary line).
func IndicatorHeight(n int) int {
	if n < 1 {
		n = 1
	}
	if n > MaxIndicatorOperators+1 {
		n = MaxIndicatorOperators + 1
	}
	return IndicatorBaseHeight + (n-1)*indicatorLineHeight
}

// errQuickWindowClosed is what ShowIndicator returns when the quick window is already gone (the session
// must not run without its indicator).
var errQuickWindowClosed = errors.New("helper: quick window closed")

// resetLocale forgets the chosen locale so the next Current() decides again from the environment (tests).
func resetLocale() {
	curMu.Lock()
	cur = nil
	curMu.Unlock()
}
