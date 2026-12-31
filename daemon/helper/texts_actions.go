// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"fmt"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/abt-nz/it-support/daemon/core/showntext"
)

// The rows of the service's indicator that say what an AI agent does. The relay names an action by a code with a few
// fields (PROTOCOL.md); the words are the PC's own. The only text of others in a row is the agent's note, quoted and
// marked as its own, a file name, quoted, and the operator's name.

const (
	actionRowCount = 4   // rows the window keeps
	actionCountMax = 999 // the highest count a row says
)

// ActionTexts is every string of the action rows, for one locale.
type ActionTexts struct {
	codes    map[string]string // what each code is called; run_command takes the shell and the account
	withFile map[string]string // the codes that name a file: the same with the quoted name (%s)
	shells   map[string]string // the part of run_command for a shell
	accounts map[string]string // the part of run_command for an account
	unknown  string            // a code this version does not know
	commands string            // several commands at once (%d)
	who      string            // the start of a row that says whose AI it is (%s)
	note     string            // the agent's note (%s), the closing quote last
	noteWho  string            // the same with the name (%s, %s)
	none     string            // no action yet
}

var actionsEN = ActionTexts{
	codes: map[string]string{
		"run_command":     "Runs a %scommand%s",
		"stop_command":    "Stops a command",
		"screenshot":      "Takes a picture of the screen",
		"find_text":       "Looks for text on the screen",
		"read_text":       "Reads the text on the screen",
		"list_windows":    "Looks at the list of open windows",
		"find_control":    "Looks for a control in a window",
		"use_control":     "Uses a control in a window",
		"click":           "Clicks the mouse",
		"type_text":       "Types text",
		"press_keys":      "Presses keys",
		"scroll":          "Scrolls the screen",
		"list_files":      "Looks at the files in a folder",
		"send_file":       "Sends a file to this computer",
		"get_file":        "Copies a file from this computer",
		"read_clipboard":  "Reads the clipboard",
		"write_clipboard": "Puts text on the clipboard",
		"move_indicator":  "Moves this window",
	},
	withFile: map[string]string{
		"send_file": "Sends the file “%s” to this computer",
		"get_file":  "Copies the file “%s” from this computer",
	},
	shells:   map[string]string{"powershell": "PowerShell ", "cmd": "cmd "},
	accounts: map[string]string{"system": " as system", "user": " as the user"},
	unknown:  "Performs an action",
	commands: "Runs %d commands",
	who:      "AI (%s): ",
	note:     "AI's note: “%s”",
	noteWho:  "AI's note (%s): “%s”",
	none:     "No actions yet",
}

var actionsRU = ActionTexts{
	codes: map[string]string{
		"run_command":     "Выполняет команду%s%s",
		"stop_command":    "Останавливает команду",
		"screenshot":      "Делает снимок экрана",
		"find_text":       "Ищет текст на экране",
		"read_text":       "Читает текст на экране",
		"list_windows":    "Смотрит список открытых окон",
		"find_control":    "Ищет элемент в окне",
		"use_control":     "Использует элемент в окне",
		"click":           "Щёлкает мышью",
		"type_text":       "Вводит текст",
		"press_keys":      "Нажимает клавиши",
		"scroll":          "Прокручивает экран",
		"list_files":      "Смотрит файлы в папке",
		"send_file":       "Отправляет файл на компьютер",
		"get_file":        "Копирует файл с компьютера",
		"read_clipboard":  "Читает буфер обмена",
		"write_clipboard": "Помещает текст в буфер обмена",
		"move_indicator":  "Перемещает это окно",
	},
	withFile: map[string]string{
		"send_file": "Отправляет файл «%s» на компьютер",
		"get_file":  "Копирует файл «%s» с компьютера",
	},
	shells:   map[string]string{"powershell": " PowerShell", "cmd": " cmd"},
	accounts: map[string]string{"system": " как система", "user": " как пользователь"},
	unknown:  "Выполняет действие",
	commands: "Выполняет команды: %d",
	who:      "ИИ (%s): ",
	note:     "Примечание ИИ: «%s»",
	noteWho:  "Примечание ИИ (%s): «%s»",
	none:     "Действий пока нет",
}

// words is what the action code is called, with the shell and account of a command and the name of a file.
func (a *ActionTexts) words(code, shell, runAs, file string) string {
	if f, ok := a.withFile[code]; ok && file != "" {
		return fmt.Sprintf(f, file)
	}
	w, ok := a.codes[code]
	switch {
	case !ok:
		return a.unknown
	case code == "run_command":
		return fmt.Sprintf(w, a.shells[shell], a.accounts[runAs]) // an unknown one leaves its part out
	}
	return w
}

// prefix starts a row that says whose AI it is; "" without a name.
func (a *ActionTexts) prefix(name string) string {
	if name == "" {
		return ""
	}
	return fmt.Sprintf(a.who, name)
}

// rowRole is what a row is, which decides how it is drawn.
type rowRole int

const (
	rowRunning rowRole = iota + 1
	rowNote            // the agent's own words about the running command
	rowPast
	rowHint // no action yet
)

// actionRow is one row. A row that is too wide is shortened by fit, which needs its parts.
type actionRow struct {
	role       rowRole
	text       string // the whole row
	name, file string // the parts of text that are shortened first; "" when it has none
	keep       string // the end of text that is never cut: the count, or the closing quote of the note
	// render is text without keep, with these in the places of name and file.
	render func(name, file string) string
}

func newActionRow(role rowRole, name, file, keep string, render func(name, file string) string) actionRow {
	return actionRow{role: role, text: render(name, file) + keep, name: name, file: file, keep: keep, render: render}
}

// What is left of a name when the program's own words would be cut otherwise.
const (
	rowNameLeast = 2 // characters of an operator's name
	rowFileLeast = 7 // characters of a file name, which keeps its extension
)

// fit is the text of row in at most width, as measure sees it. The names are shortened as fitRow does; where that
// would still cut the program's own words, the file name and then the operator's name get shorter than fitRow makes
// them. If the words of a file row do not fit even so, both names stay that short and the end of the words is cut. A
// row without a file is then what fitRow makes of it, as is a note, where fitRow cuts the agent's words.
func (row actionRow) fit(width int, measure func(string) int) string {
	if measure(row.text) <= width {
		return row.text // "…" can be wider than the letters it replaces
	}
	name, file := row.name, showntext.Middle(row.file, rowFileMin)
	cutName := func(n int) {
		if rs := []rune(row.name); len(rs) > n+1 {
			name = string(rs[:n]) + "…"
		}
	}
	cutName(rowNameMin)
	text := row.render(name, file) + row.keep
	if row.role == rowNote || measure(text) <= width {
		return fitRow(row, width, measure)
	}
	for n := rowFileMin - 1; n >= rowFileLeast && measure(text) > width; n-- {
		// beside a long extension Middle can give a longer name than before
		if f := showntext.Middle(row.file, n); measure(f) < measure(file) {
			file = f
			text = row.render(name, file) + row.keep
		}
	}
	for n := rowNameMin - 1; n >= rowNameLeast && measure(text) > width; n-- {
		cutName(n)
		text = row.render(name, file) + row.keep
	}
	switch {
	case measure(text) <= width:
		return text
	case row.file == "":
		return fitRow(row, width, measure)
	}
	// without a name and a file, fitRow only cuts the end
	return fitRow(actionRow{text: text, keep: row.keep}, width, measure)
}

// ActionRows is msg as at most actionRowCount rows, the top one first: the running commands, the agent's note and two
// past actions; or, with no command running, the newest action and the two before it. loc is the zone of the times.
func (t *Texts) ActionRows(msg IndicatorActionsMsg, loc *time.Location) []actionRow {
	a := &t.Actions
	var rows []actionRow
	past := msg.Past[:min(len(msg.Past), actionRowCount-1)]
	if r := msg.Running; r != nil {
		rows = append(rows, newActionRow(rowRunning, strings.Join(r.Who, ", "), "", "", func(name, _ string) string {
			if r.Count > 1 {
				return a.prefix(name) + fmt.Sprintf(a.commands, min(r.Count, actionCountMax))
			}
			return a.prefix(name) + a.words("run_command", r.Shell, r.RunAs, "")
		}))
		if r.Note != "" {
			quote, _ := utf8.DecodeLastRuneInString(a.note)
			rows = append(rows, newActionRow(rowNote, r.NoteWho, "", string(quote), func(name, _ string) string {
				s := fmt.Sprintf(a.note, r.Note)
				if name != "" {
					s = fmt.Sprintf(a.noteWho, name, r.Note)
				}
				return strings.TrimSuffix(s, string(quote))
			}))
		}
		past = past[:min(len(past), actionRowCount-2)]
	}
	for _, p := range past {
		count := ""
		if p.Count > 1 {
			count = fmt.Sprintf(" ×%d", min(p.Count, actionCountMax))
		}
		at := time.Unix(p.At, 0).In(loc).Format("15:04") + "  "
		rows = append(rows, newActionRow(rowPast, p.Who, p.File, count, func(name, file string) string {
			return at + a.prefix(name) + a.words(p.Code, p.Shell, p.RunAs, file)
		}))
	}
	if len(rows) == 0 {
		rows = append(rows, newActionRow(rowHint, "", "", "", func(string, string) string { return a.none }))
	}
	return rows
}
