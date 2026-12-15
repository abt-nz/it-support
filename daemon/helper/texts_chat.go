// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"fmt"
)

// ChatTexts is every string of the support-request side of the window (PROTOCOL.md "The tray host window (chat only)"). The
// strings live here, not in the Windows-only UI files, so a test pins them on any host. Format strings:
// %s is a name, a reason or an operator.
type ChatTexts struct {
	ChatHeader      string // collapsed chat line
	UnreadMark      string // appended to the header while a reply is unread
	You             string // label of the user's own messages
	YouAre          string // "You: %s, %s" (full name, company)
	Change          string // opens the name form
	NameLabel       string
	CompanyLabel    string
	CompanyInvalid  string
	NameSave        string
	NameCancel      string
	NamePrompt      string
	NameInvalid     string
	NameSaveFailed  string
	Send            string
	Resend          string
	InputHint       string
	Unsupported     string
	Closed          string // request closed by support
	ClosedOther     string // request closed for another reason (idle, pc_removed)
	MenuChat        string
	MenuExit        string
	NotifyTitle     string // balloon title
	NotifyText      string // balloon body (never the message text)
	AIFrom          string // "AI on behalf of %s"
	BotFrom         string // "%s (support)": an answer relayed from the support bot
	StatusSending   string
	StatusDelivered string
	StatusRead      string
	StatusWaiting   string
	StatusFailed    string // "Not delivered: %s"
	Offline         string
	Empty           string

	reasons map[string]string
}

var chatEN = ChatTexts{
	ChatHeader: "Chat with support", UnreadMark: " (new message)", You: "You", YouAre: "You: %s, %s", Change: "Change",
	NameLabel: "Full name", CompanyLabel: "Company", NameSave: "Save", NameCancel: "Cancel",
	NamePrompt:     "Please enter your full name and company so that support knows who is writing.",
	NameInvalid:    "Enter 1 to 100 characters, no control characters.",
	NameSaveFailed: "Could not save the name. Try again.",
	CompanyInvalid: "Enter the company: 1 to 100 characters, no control characters.",
	Send:           "Send", Resend: "Resend", InputHint: "Write a message to support",
	Unsupported: "Chat with support is not available",
	Closed:      "Closed by support", ClosedOther: "Closed",
	MenuChat: "Chat with support", MenuExit: "Exit",
	NotifyTitle: "Support replied", NotifyText: "You have a new message from support.",
	AIFrom:        "AI on behalf of %s",
	BotFrom:       "%s (support)",
	StatusSending: "Sending…", StatusDelivered: "Delivered, awaiting reply", StatusRead: "Read by support",
	StatusWaiting: "Waiting for connection…", StatusFailed: "Not delivered: %s",
	Offline: "No connection to support. Messages are sent when it is back.",
	Empty:   "No messages yet.",
	reasons: map[string]string{
		"name_required": "enter your full name", "company_required": "enter your company", "outbox_full": "too many unsent messages", "unsupported": "chat is not available",
		"rate_limited": "too many messages, wait a minute", "text_too_long": "message is too long", "text_invalid": "this text is not allowed",
		"too_many_requests": "too many open requests", "unavailable": "support is not available", "journal_failed": "support server error",
		"store_failed": "support server error", "bad_request": "invalid message",
	},
}

var chatRU = ChatTexts{
	ChatHeader: "Чат с поддержкой", UnreadMark: " (новое сообщение)", You: "Вы", YouAre: "Вы: %s, %s", Change: "Изменить",
	NameLabel: "ФИО", CompanyLabel: "Компания", NameSave: "Сохранить", NameCancel: "Отмена",
	NamePrompt:     "Укажите ваше ФИО и компанию, чтобы поддержка знала, кто пишет.",
	NameInvalid:    "Введите от 1 до 100 символов, без управляющих символов.",
	NameSaveFailed: "Не удалось сохранить имя. Повторите попытку.",
	CompanyInvalid: "Укажите компанию: от 1 до 100 символов, без управляющих символов.",
	Send:           "Отправить", Resend: "Повторить", InputHint: "Напишите сообщение в поддержку",
	Unsupported: "Чат с поддержкой недоступен",
	Closed:      "Закрыто поддержкой", ClosedOther: "Закрыто",
	MenuChat: "Чат с поддержкой", MenuExit: "Выход",
	NotifyTitle: "Ответ поддержки", NotifyText: "У вас новое сообщение от поддержки.",
	AIFrom:        "ИИ от имени %s",
	BotFrom:       "%s (поддержка)",
	StatusSending: "Отправка…", StatusDelivered: "Доставлено, ожидает ответа", StatusRead: "Прочитано поддержкой",
	StatusWaiting: "Ожидание соединения…", StatusFailed: "Не доставлено: %s",
	Offline: "Нет связи с поддержкой. Сообщения уйдут, когда связь восстановится.",
	Empty:   "Сообщений пока нет.",
	reasons: map[string]string{
		"name_required": "укажите ФИО", "company_required": "укажите компанию", "outbox_full": "слишком много неотправленных сообщений", "unsupported": "чат недоступен",
		"rate_limited": "слишком много сообщений, подождите минуту", "text_too_long": "сообщение слишком длинное", "text_invalid": "такой текст не допускается",
		"too_many_requests": "слишком много открытых обращений", "unavailable": "поддержка недоступна", "journal_failed": "ошибка сервера поддержки",
		"store_failed": "ошибка сервера поддержки", "bad_request": "некорректное сообщение",
	},
}

// Reason is the user-facing text of an error code (an unknown code is shown as it is).
func (c ChatTexts) Reason(code string) string {
	if r, ok := c.reasons[code]; ok {
		return r
	}
	if code == "" {
		return "?"
	}
	return code
}

// Failed is the status line of a message that was not delivered.
func (c ChatTexts) Failed(code string) string { return fmt.Sprintf(c.StatusFailed, c.Reason(code)) }

// SenderLabel is the label over a support message: the operator's name, "AI on behalf of <operator>", or
// "<operator> (support)" for an answer relayed from the support bot (kind "bot").
func (c ChatTexts) SenderLabel(operator, kind string) string {
	if operator == "" {
		operator = "support"
	}
	switch kind {
	case "ai":
		return fmt.Sprintf(c.AIFrom, operator)
	case "bot":
		return fmt.Sprintf(c.BotFrom, operator)
	}
	return operator
}

// TrayTooltip is the tray icon's tooltip: the product name only (a session shows in the SYSTEM helper's own
// windows, never in the tray host). The variadic argument is accepted and ignored for older callers.
func (t *Texts) TrayTooltip(_ ...[]IndicatorOperator) string { return t.title("%s") }
