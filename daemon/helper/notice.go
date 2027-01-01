// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"fmt"
	"strings"
	"unicode"
	"unicode/utf16"
	"unicode/utf8"

	"github.com/abt-nz/it-support/daemon/core/requests"
	"github.com/abt-nz/it-support/daemon/core/showntext"
)

// NoticeTexts is what the tray host's access notifications say (a screen reader speaks them).
type NoticeTexts struct {
	// The keys that lead to our windows: from a request to the prompt, and from the end-the-session sentence to
	// the indicator. They differ: the request's keys, spoken while a new prompt opens, would lead straight into it.
	SwitchKeys      string
	AbortSwitchKeys string

	RequestTitle string // %s: the product name
	SessionTitle string // %s: the product name

	AskManual  string // %s: the operator
	AskAI      string
	JoinManual string
	JoinAI     string
	How        string // %s: SwitchKeys, then the consent window's title
	Left       string // %d: seconds
	Purpose    string // the marker before the requester's words

	RefusedStart string
	RefusedJoin  string
	TimeoutStart string
	TimeoutJoin  string
	Closed       string

	ConnectedManual string // %s: the operator; no full stop, More may follow
	ConnectedAI     string
	More            string // %d: how many others
	Abort           string // %s: AbortSwitchKeys, then the indicator window's title
	Ended           string

	NoName string // a name with nothing readable in it
}

var noticeEN = NoticeTexts{
	SwitchKeys:      "Alt+Shift+Tab",
	AbortSwitchKeys: "Alt+Tab",

	RequestTitle: "%s: access request",
	SessionTitle: "%s: session",

	AskManual:  "Operator %s asks for access.",
	AskAI:      "AI on behalf of %s asks for access.",
	JoinManual: "Operator %s asks to join the session.",
	JoinAI:     "AI on behalf of %s asks to join the session.",
	How:        "%s to the window %s. There Tab and Space allow, Esc refuses.",
	Left:       "%d seconds left.",
	Purpose:    "The requester writes:",

	RefusedStart: "Access refused, nobody is connected.",
	RefusedJoin:  "Access refused, the new operator is not connected.",
	TimeoutStart: "Time ran out, nobody is connected.",
	TimeoutJoin:  "Time ran out, the new operator is not connected.",
	Closed:       "The access request is closed.",

	ConnectedManual: "Operator %s is connected to this computer",
	ConnectedAI:     "AI on behalf of %s is connected to this computer",
	More:            ", and %d more",
	Abort:           "To end the session: %s to the window %s, there Tab and Space.",
	Ended:           "The session has ended.",

	NoName: "(name not readable)",
}

var noticeRU = NoticeTexts{
	SwitchKeys:      "Alt+Shift+Tab",
	AbortSwitchKeys: "Alt+Tab",

	RequestTitle: "%s: запрос доступа",
	SessionTitle: "%s: сеанс",

	AskManual:  "Доступ просит оператор %s.",
	AskAI:      "Доступ просит ИИ от имени %s.",
	JoinManual: "Войти в сеанс просит оператор %s.",
	JoinAI:     "Войти в сеанс просит ИИ от имени %s.",
	How:        "%s до окна %s. Там Tab и пробел разрешают, Esc отказывает.",
	Left:       "Осталось секунд: %d.",
	Purpose:    "Запрашивающий пишет:",

	RefusedStart: "Доступ запрещён, никто не подключён.",
	RefusedJoin:  "Доступ запрещён, новый оператор не подключён.",
	TimeoutStart: "Время вышло, никто не подключён.",
	TimeoutJoin:  "Время вышло, новый оператор не подключён.",
	Closed:       "Запрос доступа закрыт.",

	ConnectedManual: "Оператор %s подключён к компьютеру",
	ConnectedAI:     "ИИ от имени %s подключён к компьютеру",
	More:            ", и ещё %d",
	Abort:           "Завершить сеанс: %s до окна %s, там Tab и пробел.",
	Ended:           "Сеанс завершён.",

	NoName: "(имя не читается)",
}

// Limits of a notification, in UTF-16 units (Windows cuts inside a character), and of a request.
const (
	noticeTitleMax = 63
	noticeTextMax  = 255
	noticeNameMax  = 40
	minNoticeLeftS = 10 // seconds: a request with less time left is not announced
	minPurposeRoom = 10
)

// AccessNoticeText is the notification of an access_notice; leftS is the time left to answer a request. An empty
// text means there is nothing to show.
func (t *Texts) AccessNoticeText(m AccessNoticeMsg, leftS int) (title, text string) {
	n := &t.Notice
	name := func() string {
		if s := cutUnits(noticeWords(m.Operator), noticeNameMax); s != "" {
			return s
		}
		return n.NoName
	}
	pick := func(join bool, start, joined string) string {
		if join {
			return joined
		}
		return start
	}
	heading := n.RequestTitle
	switch m.Event {
	case requests.AccessRequest:
		if leftS < minNoticeLeftS {
			return "", ""
		}
		manual, ai := n.AskManual, n.AskAI
		if m.Join {
			manual, ai = n.JoinManual, n.JoinAI
		}
		text = operatorLine(name(), m.Kind, manual, ai) + " " +
			fmt.Sprintf(n.How, n.SwitchKeys, t.ConsentWindowTitle()) + " " + fmt.Sprintf(n.Left, leftS)
		// The requester's words come last, so that nothing of ours can be taken for theirs.
		room := noticeTextMax - unitsLen(text+" "+n.Purpose+" ")
		if room >= minPurposeRoom {
			if p := cutUnits(noticeWords(m.Purpose), room); p != "" {
				text += " " + n.Purpose + " " + p
			}
		}
	case requests.AccessRefused:
		text = pick(m.Join, n.RefusedStart, n.RefusedJoin)
	case requests.AccessTimeout:
		text = pick(m.Join, n.TimeoutStart, n.TimeoutJoin)
	case requests.AccessClosed:
		text = n.Closed
	case requests.AccessConnected:
		heading = n.SessionTitle
		text = operatorLine(name(), m.Kind, n.ConnectedManual, n.ConnectedAI)
		if m.More > 0 {
			text += fmt.Sprintf(n.More, m.More)
		}
		text += "."
		if !m.RequestOpen {
			text += " " + fmt.Sprintf(n.Abort, n.AbortSwitchKeys, t.IndicatorWindowTitle())
		}
	case requests.AccessEnded:
		heading = n.SessionTitle
		text = n.Ended
	default:
		return "", ""
	}
	return cutUnits(t.title(heading), noticeTitleMax), cutUnits(text, noticeTextMax)
}

// noticeWords is a name or purpose as it may be spoken: one line of readable characters.
func noticeWords(s string) string { return showntext.Clean(s) }

func unitsLen(s string) (n int) {
	for _, r := range s {
		n += utf16.RuneLen(r)
	}
	return n
}

// cutUnits is the start of s in at most max UTF-16 units, never cut inside a character.
func cutUnits(s string, max int) string {
	used := 0
	for i, r := range s {
		used += utf16.RuneLen(r)
		if used <= max {
			continue
		}
		cut := i
		if unicode.Is(unicode.M, r) { // the character this mark belongs to goes too, unless nothing would be left
			for j := i; j > 0; {
				prev, size := utf8.DecodeLastRuneInString(s[:j])
				j -= size
				if !unicode.Is(unicode.M, prev) {
					if j > 0 {
						cut = j
					}
					break
				}
			}
		}
		return strings.TrimRight(s[:cut], " ")
	}
	return strings.TrimRight(s, " ")
}
