// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package winusers is the daemon's view of the users logged on to a multi-user Windows PC (RDS): one entry per
// Windows session with a user, the pick of the support session's target among them (PROTOCOL.md "Target user
// (multi-user PCs)"), and the reporter that tells the relay about every change.
//
// It is a leaf package (no daemon imports): core/requests imports core/link, which imports this one.
package winusers

import (
	"errors"
	"sort"
	"strings"
)

// States of a listed Windows session.
const (
	StateActive       = "active"
	StateDisconnected = "disconnected"
)

// Refusal codes and reasons of Pick (session_start error / reason).
const (
	CodeNotActive = "user_not_active"
	CodeAmbiguous = "target_ambiguous"
	CodeRequired  = "target_required"
	// CodeSomeonePresent refuses a `logon:true` start while an active, unlocked user is on the console: a logon
	// screen is for a PC where nobody is at it (the relay's list may have been stale).
	CodeSomeonePresent = "someone_present"

	ReasonNotLoggedOn  = "not_logged_on"
	ReasonDisconnected = "disconnected"
)

const (
	// MaxUsers caps the list sent to the relay.
	MaxUsers = 200
	// MaxLoginRunes caps User.Login.
	MaxLoginRunes = 256
)

// User is one logged-on Windows session (the wire type WinUser; the JSON keys are exact).
type User struct {
	WinSession uint32 `json:"win_session"`
	SID        string `json:"sid"`
	Login      string `json:"login"` // DOMAIN\name; bare name when there is no domain
	State      string `json:"state"` // StateActive | StateDisconnected
	Console    bool   `json:"console"`
	// Locked: the session shows the lock screen (WTSSessionInfoEx). Omitted when false (an old relay ignores the
	// key; PROTOCOL.md "Logon screen").
	Locked bool `json:"locked,omitempty"`
}

// Target is the user a session is for (session_start / session_join "target"). Either part may be missing
// (SID "" / WinSession 0 = unknown).
type Target struct {
	SID        string `json:"sid,omitempty"`
	WinSession uint32 `json:"win_session,omitempty"`
}

// Empty reports a target that names nobody (both parts unknown).
func (t Target) Empty() bool { return t.SID == "" && t.WinSession == 0 }

// Refusal is why Pick found no user.
type Refusal struct {
	Code   string // CodeNotActive | CodeAmbiguous | CodeRequired
	Reason string // ReasonNotLoggedOn | ReasonDisconnected for CodeNotActive, "" otherwise
}

// Pick chooses the target's Windows session among users (PROTOCOL.md pick rules a, b, d, e, f).
//
// Rule f never pins a disconnected session, in either mode: it has no display, so a helper there never streams
// (`no_screen_stream`) and nobody there can answer a prompt. A caller that may open the Windows logon screen
// instead (a `logon:true` start) falls back to ConsolePick on the ReasonDisconnected refusal. mode is kept for the
// callers' signature only: it no longer changes the pick.
func Pick(users []User, t Target, mode string) (User, *Refusal) {
	notLoggedOn := &Refusal{Code: CodeNotActive, Reason: ReasonNotLoggedOn}
	var cands []User
	if t.WinSession != 0 {
		for _, u := range users {
			if u.WinSession == t.WinSession && (t.SID == "" || strings.EqualFold(u.SID, t.SID)) {
				cands = []User{u}
				break
			}
		}
		if cands == nil && t.SID == "" {
			return User{}, notLoggedOn
		}
	}
	if cands == nil && t.SID != "" {
		for _, u := range users {
			if strings.EqualFold(u.SID, t.SID) {
				cands = append(cands, u)
			}
		}
	}
	if len(cands) == 0 {
		return User{}, notLoggedOn
	}
	var active []User
	for _, u := range cands {
		if u.State == StateActive {
			active = append(active, u)
		}
	}
	switch {
	case len(active) == 1:
		return active[0], nil
	case len(active) > 1:
		return User{}, &Refusal{Code: CodeAmbiguous}
	}
	return User{}, &Refusal{Code: CodeNotActive, Reason: ReasonDisconnected}
}

// IsDisconnected reports the refusal of rule f: the candidates were all disconnected.
func (r *Refusal) IsDisconnected() bool {
	return r != nil && r.Code == CodeNotActive && r.Reason == ReasonDisconnected
}

// ConsolePick is the pick of a `logon:true` start (PROTOCOL.md "Logon screen"): the console Windows session, never
// a disconnected one. An active user there (a locked screen, or a user who has just signed in) is the pick; with no
// entry for it nobody is signed in and the pick is the bare session (SID "": a pin at the logon screen). An entry
// that is not active (a disconnected user's session cannot be the console) is refused as disconnected: the
// console id and the list disagree, a transition the caller waits out.
func ConsolePick(users []User, console uint32) (User, *Refusal) {
	for _, u := range users {
		if u.WinSession != console {
			continue
		}
		if u.State != StateActive {
			return User{}, &Refusal{Code: CodeNotActive, Reason: ReasonDisconnected}
		}
		return u, nil
	}
	return User{WinSession: console, Console: true}, nil
}

// StartConsolePick is ConsolePick for the START of a `logon:true` session: the same pick, but an active user who is
// NOT locked on the console refuses with CodeSomeonePresent (nobody may be watched without being asked: the
// relay's list said nobody was there, the live list says otherwise). A locked user stays the pick. Following
// (followPlace / followReconcile) keeps ConsolePick and accepts any console user.
func StartConsolePick(users []User, console uint32) (User, *Refusal) {
	u, r := ConsolePick(users, console)
	if r != nil {
		return u, r
	}
	if u.SID != "" && u.State == StateActive && !u.Locked {
		return User{}, &Refusal{Code: CodeSomeonePresent}
	}
	return u, nil
}

// PickDefault chooses the Windows session of an untargeted start from the LIVE list (the relay decides from a
// list that may be stale, and an old relay never sends a target): more than one distinct ACTIVE user SID ->
// CodeRequired (nothing may land in a bystander's session); exactly one -> that user's session (def when it is one
// of that user's active ones, else the only one, else CodeAmbiguous); none -> found=false and the caller keeps
// its default (the console session, which may be a login screen).
func PickDefault(users []User, def uint32, defOK bool) (u User, found bool, r *Refusal) {
	var sid string
	var mine []User
	for _, e := range users {
		if e.State != StateActive {
			continue
		}
		if len(mine) > 0 && !strings.EqualFold(e.SID, sid) {
			return User{}, false, &Refusal{Code: CodeRequired}
		}
		sid = e.SID
		mine = append(mine, e)
	}
	switch {
	case len(mine) == 0:
		return User{}, false, nil
	case len(mine) == 1:
		return mine[0], true, nil
	}
	if defOK {
		for _, e := range mine {
			if e.WinSession == def {
				return e, true, nil
			}
		}
	}
	return User{}, false, &Refusal{Code: CodeAmbiguous}
}

// ErrWrongUser is returned when the user of a Windows session is not the one the support session is pinned to.
var ErrWrongUser = errors.New("wrong_user: the Windows session belongs to another user than the session's target")

// CheckPin compares the user SID found in a Windows session (tokenSID, "" = nobody is logged on) with the SID the
// support session is pinned to (pinnedSID, "" = pinned to a session where nobody was logged on, the login
// screen). Anything but equal (case-insensitive) is ErrWrongUser: the helper, an exec as the user and a respawn
// must never land in another user's session. Call it only for a pinned session.
func CheckPin(pinnedSID, tokenSID string) error {
	if strings.EqualFold(pinnedSID, tokenSID) {
		return nil
	}
	return ErrWrongUser
}

// Canonical returns a non-nil copy of users sorted by WinSession and capped at MaxUsers.
func Canonical(users []User) []User {
	out := make([]User, len(users))
	copy(out, users)
	sort.SliceStable(out, func(i, j int) bool { return out[i].WinSession < out[j].WinSession })
	if len(out) > MaxUsers {
		out = out[:MaxUsers]
	}
	return out
}

// Equal reports whether a and b are the same list in the same order (compare Canonical lists).
func Equal(a, b []User) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

// ValidSID reports whether s looks like an account SID (the relay's rule: ^S-1-[0-9-]{3,180}$).
func ValidSID(s string) bool {
	if !strings.HasPrefix(s, "S-1-") || len(s) < 7 || len(s) > 184 {
		return false
	}
	for _, c := range s[4:] {
		if (c < '0' || c > '9') && c != '-' {
			return false
		}
	}
	return true
}
