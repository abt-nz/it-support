// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package requests is the service side of the PC user <-> support request channel (PROTOCOL.md "Support
// requests (PC user <-> support)"): the routing between the tray hosts (one per logged-on Windows session)
// and the relay uplink, the per-user outbox, and the per-Windows-user profile (the full name).
//
// The package has no UI and no OS calls, so the whole logic runs in unit tests.
package requests

import (
	"encoding/json"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/abt-nz/it-support/daemon/core/winusers"
)

// Identity is who a tray host belongs to, resolved by the SERVICE from the Windows session of the tray pipe
// (never taken from the tray host or the user).
type Identity struct {
	SID   string // account SID, S-1-...
	Login string // DOMAIN\user as WTS reports it
	WTS   uint32 // Windows session id
}

// Limits of the contract.
const (
	MaxNameRunes    = 100
	MaxCompanyRunes = 100
	MaxTextRunes    = 4000
	MaxOutbox       = 20 // unsent messages per SID
	MaxCMIDLen      = 64
	MaxLoginRunes   = 256

	MaxFrame      = 64 << 10 // largest frame accepted from a tray host (user input)
	MaxErrorRunes = 200      // tray_state.error is capped at this
	ProfileRate   = 10       // profile_set per minute per SID
)

// Chat availability values of tray_config.chat.
const (
	ChatAvailable   = "available"
	ChatOffline     = "offline"
	ChatUnsupported = "unsupported"
)

// Error codes the service answers locally (chat_ack.error / profile_result.error); the relay's own codes
// (bad_request, rate_limited, ...) are passed through.
const (
	ErrNameRequired    = "name_required"
	ErrCompanyRequired = "company_required"
	ErrOutboxFull      = "outbox_full"
	ErrUnsupported     = "unsupported"
	ErrTextInvalid     = "text_invalid"
	ErrTextTooLong     = "text_too_long"
	ErrBadRequest      = "bad_request"
	ErrInvalid         = "invalid"
	ErrStoreFailed     = "store_failed"
	ErrRateLimited     = "rate_limited"
)

// ---- tray host pipe messages (PROTOCOL.md "Service <-> tray host pipe") ----

// TrayHello is T->S, the first frame.
type TrayHello struct {
	T          string  `json:"t"` // "tray_hello"
	PID        int     `json:"pid"`
	WTSSession uint32  `json:"wts_session"`
	FullName   *string `json:"full_name"` // the tray host's stored HKCU value, null when none (validated by the service)
	Company    *string `json:"company"`   // the stored HKCU Company value, null when none (an older tray host omits it)
}

// TrayConfig is S->T.
type TrayConfig struct {
	T        string  `json:"t"` // "tray_config"
	Chat     string  `json:"chat"`
	Login    string  `json:"login"`
	PCName   string  `json:"pc_name"`
	FullName *string `json:"full_name"` // null = no name stored
	Company  *string `json:"company"`   // null = no (valid) company stored
}

// TrayState is T->S (informational).
type TrayState struct {
	T     string `json:"t"` // "tray_state"
	Icon  bool   `json:"icon"`
	Error string `json:"error,omitempty"`
}

// TrayExit is T->S: the user chose Exit in the tray menu. The service does not respawn the tray host in
// that Windows session until the next logon there (or a service restart).
type TrayExit struct {
	T string `json:"t"` // "tray_exit"
}

// AccessNotice is S->T: what happened to access in the tray host's Windows session. The tray host says it with a
// notification while a screen reader is on; it can answer nothing.
type AccessNotice struct {
	T           string `json:"t"`                      // "access_notice"
	Event       string `json:"event"`                  // the Access* values below
	Join        bool   `json:"join,omitempty"`         // request, refused, timeout: of one more operator in a running session
	Operator    string `json:"operator,omitempty"`     // request, connected
	Kind        string `json:"kind,omitempty"`         // "manual" | "ai" of Operator
	Purpose     string `json:"purpose,omitempty"`      // request: the requester's words
	LeftS       int    `json:"left_s,omitempty"`       // request: whole seconds left to answer, when sent (rounded down)
	More        int    `json:"more,omitempty"`         // connected: how many others are connected
	RequestOpen bool   `json:"request_open,omitempty"` // connected: a request is open, so nothing may say how to abort
}

// AccessNotice.Event values.
const (
	AccessRequest   = "request"
	AccessRefused   = "refused"
	AccessTimeout   = "timeout"
	AccessClosed    = "closed" // the request is over, with no outcome of its own
	AccessConnected = "connected"
	AccessEnded     = "ended"
)

// ProfileSet is T->S.
type ProfileSet struct {
	T        string `json:"t"` // "profile_set"
	FullName string `json:"full_name"`
	Company  string `json:"company"`
}

// ProfileResult is S->T.
type ProfileResult struct {
	T        string `json:"t"` // "profile_result"
	OK       bool   `json:"ok"`
	FullName string `json:"full_name,omitempty"`
	Company  string `json:"company,omitempty"`
	Error    string `json:"error,omitempty"`
}

// ChatOpen is T->S.
type ChatOpen struct {
	T string `json:"t"` // "chat_open"
}

// ChatSend is T->S.
type ChatSend struct {
	T    string `json:"t"` // "chat_send"
	CMID string `json:"cmid"`
	Text string `json:"text"`
}

// ChatAck is S->T.
type ChatAck struct {
	T         string `json:"t"` // "chat_ack"
	CMID      string `json:"cmid"`
	OK        bool   `json:"ok"`
	Pending   bool   `json:"pending,omitempty"`
	RequestID string `json:"request_id,omitempty"`
	MsgID     int    `json:"msg_id,omitempty"`
	At        string `json:"at,omitempty"`
	Error     string `json:"error,omitempty"`
}

// ChatThread is S->T. Messages are passed through exactly as the relay sent them.
type ChatThread struct {
	T           string          `json:"t"` // "chat_thread"
	RequestID   *string         `json:"request_id"`
	State       *string         `json:"state"`
	CloseReason string          `json:"close_reason,omitempty"`
	Messages    json.RawMessage `json:"messages"`
	LastID      int             `json:"last_id"`
	SeenUpto    int             `json:"seen_upto"`
}

// ChatMsg is S->T (a support reply).
type ChatMsg struct {
	T         string          `json:"t"` // "chat_msg"
	RequestID string          `json:"request_id"`
	Msg       json.RawMessage `json:"msg"`
}

// ChatState is S->T.
type ChatState struct {
	T         string `json:"t"` // "chat_state"
	RequestID string `json:"request_id"`
	State     string `json:"state"`
	SeenUpto  int    `json:"seen_upto,omitempty"`
	Reason    string `json:"reason,omitempty"`
}

// ---- validation ----

// ValidName trims s and reports the stored form: 1..100 characters, no control characters.
func ValidName(s string) (string, bool) {
	s = strings.TrimSpace(s)
	n := utf8.RuneCountInString(s)
	if n < 1 || n > MaxNameRunes || !utf8.ValidString(s) {
		return "", false
	}
	for _, r := range s {
		if unicode.IsControl(r) {
			return "", false
		}
	}
	return s, true
}

// ValidCompany trims s and reports the stored form of the company: the same rule as ValidName (1..100
// characters, no control characters).
func ValidCompany(s string) (string, bool) {
	s = strings.TrimSpace(s)
	n := utf8.RuneCountInString(s)
	if n < 1 || n > MaxCompanyRunes || !utf8.ValidString(s) {
		return "", false
	}
	for _, r := range s {
		if unicode.IsControl(r) {
			return "", false
		}
	}
	return s, true
}

// CheckText applies the relay's text rules locally: 1..4000 characters, no NUL, no control characters other
// than \t \n \r, not blank. It returns "" when fine, else the error code.
func CheckText(s string) string {
	if !utf8.ValidString(s) || strings.TrimSpace(s) == "" {
		return ErrTextInvalid
	}
	if utf8.RuneCountInString(s) > MaxTextRunes {
		return ErrTextTooLong
	}
	for _, r := range s {
		if r == 0 || (unicode.IsControl(r) && r != '\t' && r != '\n' && r != '\r') {
			return ErrTextInvalid
		}
	}
	return ""
}

// ValidSID reports whether s looks like an account SID (the relay's rule: ^S-1-[0-9-]{3,180}$).
func ValidSID(s string) bool { return validSID(s) }

func validSID(s string) bool { return winusers.ValidSID(s) }

// ValidCMID reports whether s is a uuid (8-4-4-4-12 hex digits), the form the tray host gives each message.
func ValidCMID(s string) bool {
	if len(s) != 36 {
		return false
	}
	for i := 0; i < 36; i++ {
		c := s[i]
		switch i {
		case 8, 13, 18, 23:
			if c != '-' {
				return false
			}
		default:
			if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f' || c >= 'A' && c <= 'F') {
				return false
			}
		}
	}
	return true
}
