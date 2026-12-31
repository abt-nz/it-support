// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"encoding/json"
	"os"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"
	"unicode/utf8"
)

// The indicator's action rows (PROTOCOL.md "AI actions"): the wording of every code in both languages, the rows of
// each state, and how a row that is too wide is shortened.

type actionTextVectors struct {
	Codes map[string]struct {
		File bool `json:"file"`
		Note bool `json:"note"`
	} `json:"codes"`
	HelperMessage json.RawMessage `json:"helper_message"`
}

func loadActionTexts(t *testing.T) actionTextVectors {
	t.Helper()
	b, err := os.ReadFile("../../server/tests/vectors/ai_actions_v1.json")
	if err != nil {
		t.Fatal(err)
	}
	var v actionTextVectors
	if err := json.Unmarshal(b, &v); err != nil {
		t.Fatal(err)
	}
	if len(v.Codes) == 0 || len(v.HelperMessage) == 0 {
		t.Fatal("vectors missing")
	}
	return v
}

// actionsAt is the time of every past action here; rowsZone shows that the rows use the zone they are given.
const actionsAt = 1767000000

var rowsZone = time.FixedZone("test", 3*3600+30*60)

func rowTime() string { return time.Unix(actionsAt, 0).In(rowsZone).Format("15:04") + "  " }

// actionsMsg is an indicator_actions as it comes over the pipe.
func actionsMsg(t *testing.T, fields map[string]any) IndicatorActionsMsg {
	t.Helper()
	fields["t"] = "indicator_actions"
	var msg IndicatorActionsMsg
	if err := json.Unmarshal(mustMarshal(t, fields), &msg); err != nil {
		t.Fatal(err)
	}
	return msg
}

func mustMarshal(t *testing.T, v any) []byte {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func pastAction(code string, extra map[string]any) map[string]any {
	a := map[string]any{"code": code, "at": actionsAt, "count": 1}
	for k, v := range extra {
		a[k] = v
	}
	return a
}

// rowTexts is the text of the rows that are not empty, fitted to width.
func rowTexts(t *testing.T, l Locale, msg IndicatorActionsMsg, width int) []string {
	t.Helper()
	rows := TextsFor(l).ActionRows(msg, rowsZone)
	if len(rows) > 4 {
		t.Fatalf("%d rows", len(rows))
	}
	var out []string
	for _, r := range rows {
		if s := r.fit(width, modelMeasure); s != "" {
			out = append(out, s)
		}
	}
	return out
}

// noCut is a width no row reaches.
const noCut = 1 << 20

func oneRow(t *testing.T, l Locale, code string, extra map[string]any) string {
	t.Helper()
	got := rowTexts(t, l, actionsMsg(t, map[string]any{"past": []any{pastAction(code, extra)}}), noCut)
	if len(got) != 1 {
		t.Fatalf("%v %s: rows %q", l, code, got)
	}
	return strings.TrimPrefix(got[0], rowTime())
}

var wordings = map[string][2]string{
	"run_command":     {"Runs a PowerShell command as system", "Выполняет команду PowerShell как система"},
	"stop_command":    {"Stops a command", "Останавливает команду"},
	"screenshot":      {"Takes a picture of the screen", "Делает снимок экрана"},
	"find_text":       {"Looks for text on the screen", "Ищет текст на экране"},
	"read_text":       {"Reads the text on the screen", "Читает текст на экране"},
	"list_windows":    {"Looks at the list of open windows", "Смотрит список открытых окон"},
	"find_control":    {"Looks for a control in a window", "Ищет элемент в окне"},
	"use_control":     {"Uses a control in a window", "Использует элемент в окне"},
	"click":           {"Clicks the mouse", "Щёлкает мышью"},
	"type_text":       {"Types text", "Вводит текст"},
	"press_keys":      {"Presses keys", "Нажимает клавиши"},
	"scroll":          {"Scrolls the screen", "Прокручивает экран"},
	"list_files":      {"Looks at the files in a folder", "Смотрит файлы в папке"},
	"send_file":       {"Sends the file “report.docx” to this computer", "Отправляет файл «report.docx» на компьютер"},
	"get_file":        {"Copies the file “report.docx” from this computer", "Копирует файл «report.docx» с компьютера"},
	"read_clipboard":  {"Reads the clipboard", "Читает буфер обмена"},
	"write_clipboard": {"Puts text on the clipboard", "Помещает текст в буфер обмена"},
	"move_indicator":  {"Moves this window", "Перемещает это окно"},
}

func TestEveryCodeHasBothWordings(t *testing.T) {
	v := loadActionTexts(t)
	for code, c := range v.Codes {
		want, ok := wordings[code]
		if !ok {
			t.Fatalf("no expected wording for %s", code)
		}
		extra := map[string]any{}
		if code == "run_command" {
			extra = map[string]any{"shell": "powershell", "run_as": "system"}
		}
		if c.File {
			extra["file"] = "report.docx"
		}
		for i, l := range []Locale{LocaleEN, LocaleRU} {
			got := oneRow(t, l, code, extra)
			if got != want[i] || strings.Contains(got, "%") {
				t.Errorf("%v %s: %q, want %q", l, code, got, want[i])
			}
		}
		if want[0] == want[1] {
			t.Errorf("%s: the same words in both languages", code)
		}
	}
}

func TestNoWordingWithoutACode(t *testing.T) {
	v := loadActionTexts(t)
	keys := func(m map[string]string) []string {
		var out []string
		for k := range m {
			if _, ok := v.Codes[k]; !ok {
				t.Errorf("a wording for %q, which is no code", k)
			}
			out = append(out, k)
		}
		slices.Sort(out)
		return out
	}
	if !reflect.DeepEqual(keys(actionsEN.codes), keys(actionsRU.codes)) ||
		!reflect.DeepEqual(keys(actionsEN.withFile), keys(actionsRU.withFile)) {
		t.Error("English and Russian name different codes")
	}
}

func TestWordsOfACommandAndOfAFileWithoutName(t *testing.T) {
	for _, c := range []struct {
		code, shell, runAs, en, ru string
	}{
		{"run_command", "cmd", "user", "Runs a cmd command as the user", "Выполняет команду cmd как пользователь"},
		{"run_command", "powershell", "user", "Runs a PowerShell command as the user", "Выполняет команду PowerShell как пользователь"},
		{"run_command", "bash", "system", "Runs a command as system", "Выполняет команду как система"},
		{"run_command", "powershell", "root", "Runs a PowerShell command", "Выполняет команду PowerShell"},
		{"send_file", "", "", "Sends a file to this computer", "Отправляет файл на компьютер"},
		{"get_file", "", "", "Copies a file from this computer", "Копирует файл с компьютера"},
		{"made_up_later", "", "", "Performs an action", "Выполняет действие"},
	} {
		extra := map[string]any{}
		if c.shell != "" {
			extra["shell"], extra["run_as"] = c.shell, c.runAs
		}
		for i, l := range []Locale{LocaleEN, LocaleRU} {
			if got, want := oneRow(t, l, c.code, extra), []string{c.en, c.ru}[i]; got != want {
				t.Errorf("%v %+v: %q, want %q", l, c, got, want)
			}
		}
	}
}

func TestActionRowsOfEachState(t *testing.T) {
	at := rowTime()
	running := map[string]any{"count": 1, "shell": "powershell", "run_as": "system", "note": "Installs the driver"}
	past := []any{pastAction("click", map[string]any{"count": 3}), pastAction("type_text", nil), pastAction("scroll", nil)}
	for name, c := range map[string]struct {
		msg    map[string]any
		en, ru []string
	}{
		"nothing yet": {
			map[string]any{"past": []any{}},
			[]string{"No actions yet"}, []string{"Действий пока нет"},
		},
		"past only": {
			map[string]any{"past": past},
			[]string{at + "Clicks the mouse ×3", at + "Types text", at + "Scrolls the screen"},
			[]string{at + "Щёлкает мышью ×3", at + "Вводит текст", at + "Прокручивает экран"},
		},
		"a command with its note": {
			map[string]any{"running": running, "past": past[:2]},
			[]string{"Runs a PowerShell command as system", "AI's note: “Installs the driver”", at + "Clicks the mouse ×3", at + "Types text"},
			[]string{"Выполняет команду PowerShell как система", "Примечание ИИ: «Installs the driver»", at + "Щёлкает мышью ×3", at + "Вводит текст"},
		},
		"a command without a note": {
			map[string]any{"running": map[string]any{"count": 1, "shell": "cmd", "run_as": "user"}, "past": past[1:]},
			[]string{"Runs a cmd command as the user", at + "Types text", at + "Scrolls the screen"},
			[]string{"Выполняет команду cmd как пользователь", at + "Вводит текст", at + "Прокручивает экран"},
		},
		"several commands": {
			map[string]any{"running": map[string]any{"count": 2}, "past": []any{}},
			[]string{"Runs 2 commands"}, []string{"Выполняет команды: 2"},
		},
		"named": {
			map[string]any{
				"running": map[string]any{"count": 1, "who": []any{"Alice"}, "shell": "powershell", "run_as": "user", "note": "Checks disks", "note_who": "Alice"},
				"past":    []any{pastAction("send_file", map[string]any{"who": "Bob", "file": "setup.exe", "count": 2})},
			},
			[]string{"AI (Alice): Runs a PowerShell command as the user", "AI's note (Alice): “Checks disks”",
				at + "AI (Bob): Sends the file “setup.exe” to this computer ×2"},
			[]string{"ИИ (Alice): Выполняет команду PowerShell как пользователь", "Примечание ИИ (Alice): «Checks disks»",
				at + "ИИ (Bob): Отправляет файл «setup.exe» на компьютер ×2"},
		},
	} {
		msg := actionsMsg(t, c.msg)
		for i, l := range []Locale{LocaleEN, LocaleRU} {
			if got, want := rowTexts(t, l, msg, noCut), [][]string{c.en, c.ru}[i]; !reflect.DeepEqual(got, want) {
				t.Errorf("%s %v:\n got %q\nwant %q", name, l, got, want)
			}
		}
	}
}

func TestActionRowsOfTheSharedMessage(t *testing.T) {
	var msg IndicatorActionsMsg
	if err := json.Unmarshal(loadActionTexts(t).HelperMessage, &msg); err != nil {
		t.Fatal(err)
	}
	got := rowTexts(t, LocaleEN, msg, noCut)
	if len(got) != 4 {
		t.Fatalf("rows %q", got)
	}
	for i, words := range [][]string{
		{"AI (", "Alice", "Bob", "): Runs 2 commands"},
		{"AI's note (Alice): “Installs the printer driver”"},
		{"AI (Alice): Sends the file “setup.exe” to this computer ×2"},
		{"AI (Bob): Runs a PowerShell command as system"},
	} {
		for _, w := range words {
			if !strings.Contains(got[i], w) {
				t.Errorf("row %d: %q lacks %q", i, got[i], w)
			}
		}
	}
}

func TestARowThatFitsIsWhole(t *testing.T) {
	msg := actionsMsg(t, map[string]any{"past": []any{pastAction("click", nil)}})
	want := rowTime() + "Clicks the mouse"
	if got := rowTexts(t, LocaleEN, msg, modelMeasure(want)); !reflect.DeepEqual(got, []string{want}) {
		t.Fatalf("got %q", got)
	}
}

// The operator's name goes first, then the file name; the count and the note's closing quote stay, and the program's
// own words as long as there is room for them (TestTheWordsOfAFileRowOutlastTheNames).
func TestARowTooWideIsShortened(t *testing.T) {
	name := strings.Repeat("N", 80)
	file := "quarterly-report-for-th…rtment-2026.xlsx"
	fits := func(msg IndicatorActionsMsg, l Locale, width int) string {
		t.Helper()
		got := rowTexts(t, l, msg, width)
		if len(got) != 1 || modelMeasure(got[0]) > width || !utf8.ValidString(got[0]) {
			t.Fatalf("%v at %d: %q", l, width, got)
		}
		return got[0]
	}
	clicks := actionsMsg(t, map[string]any{"past": []any{pastAction("click", map[string]any{"who": name, "count": 999})}})
	got := fits(clicks, LocaleEN, 7*50)
	if !strings.Contains(got, "NNNNNN") || !strings.Contains(got, "…): Clicks the mouse ×999") {
		t.Errorf("name: %q", got)
	}
	sent := actionsMsg(t, map[string]any{"past": []any{pastAction("send_file", map[string]any{"who": name, "file": file, "count": 12})}})
	got = fits(sent, LocaleEN, 7*76)
	if !strings.Contains(got, "NNNNNN…") || !strings.Contains(got, "Sends the file “") || !strings.Contains(got, ".xlsx” to this computer ×12") {
		t.Errorf("name and file: %q", got)
	}
	for _, l := range []Locale{LocaleEN, LocaleRU} {
		// at the window's width the end of the words is cut, never the count
		if got := fits(sent, l, modelText); !strings.HasSuffix(got, " ×12") || !strings.Contains(got, "…") {
			t.Errorf("%v: %q", l, got)
		}
		note := strings.Repeat("y", 80)
		for _, who := range []string{"", name} {
			running := map[string]any{"count": 1, "note": note}
			if who != "" {
				running["who"], running["note_who"] = []any{who}, who
			}
			msg := actionsMsg(t, map[string]any{"running": running, "past": []any{}})
			rows := rowTexts(t, l, msg, modelText)
			if len(rows) != 2 {
				t.Fatalf("%v: rows %q", l, rows)
			}
			for _, r := range rows {
				if modelMeasure(r) > modelText {
					t.Errorf("%v: too wide: %q", l, r)
				}
			}
			head, end := "AI's note", "”"
			if l == LocaleRU {
				head, end = "Примечание ИИ", "»"
			}
			if !strings.HasPrefix(rows[1], head) || !strings.HasSuffix(rows[1], end) || !strings.Contains(rows[1], "…") {
				t.Errorf("%v note: %q", l, rows[1])
			}
		}
	}
}

// A name that "…" would make longer stays: a short stem with a long extension.
func TestAFileNameNeverGrows(t *testing.T) {
	sent := actionsMsg(t, map[string]any{"past": []any{pastAction("send_file",
		map[string]any{"who": strings.Repeat("N", 80), "file": "a.geojson"})}})
	want := rowTime() + "AI (NN…): Sends the file “a.geojson” to this computer"
	if got := rowTexts(t, LocaleEN, sent, modelMeasure(want)); !reflect.DeepEqual(got, []string{want}) {
		t.Errorf("got %q, want %q", got, want)
	}
}

// A row that fits is whole, also when its shortened names would be wider than the whole ones.
func TestARowThatFitsKeepsItsNamesBesideAWideEllipsis(t *testing.T) {
	wide := func(s string) int { return modelMeasure(s) + 3*modelRune*strings.Count(s, "…") }
	msg := actionsMsg(t, map[string]any{"past": []any{pastAction("send_file",
		map[string]any{"who": "NNNNNNNN", "file": "report-2026.xlsx"})}})
	row := TextsFor(LocaleEN).ActionRows(msg, rowsZone)[0]
	want := rowTime() + "AI (NNNNNNNN): Sends the file “report-2026.xlsx” to this computer"
	if got := row.fit(wide(want), wide); got != want {
		t.Errorf("got %q, want %q", got, want)
	}
}

// The program's own words of a row with a file and a name are cut only when they do not fit beside the least of both.
func TestTheWordsOfAFileRowOutlastTheNames(t *testing.T) {
	name := strings.Repeat("N", 80)
	sent := actionsMsg(t, map[string]any{"past": []any{pastAction("send_file",
		map[string]any{"who": name, "file": "quarterly-report-for-th…rtment-2026.xlsx", "count": 12})}})
	for _, c := range []struct {
		l                Locale
		who, words, tail string
	}{
		{LocaleEN, "AI (%s): ", "Sends the file “", "” to this computer ×12"},
		{LocaleRU, "ИИ (%s): ", "Отправляет файл «", "» на компьютер ×12"},
	} {
		row := func(name, file string) string {
			return rowTime() + strings.Replace(c.who, "%s", name, 1) + c.words + file + c.tail
		}
		fitted := func(width int) string {
			t.Helper()
			got := rowTexts(t, c.l, sent, width)
			if len(got) != 1 || modelMeasure(got[0]) > width {
				t.Fatalf("%v at %d: %q", c.l, width, got)
			}
			return got[0]
		}
		least := row("NN…", "q….xlsx")
		for _, want := range []string{
			row("NNNNNN…", "quar…26.xlsx"), // 12 characters of the file name
			row("NNNNNN…", "quar…6.xlsx"),  // then the file name goes on
			row("NNNNNN…", "q….xlsx"),
			row("NNNNN…", "q….xlsx"), // then the operator's name
			least,
		} {
			if got := fitted(modelMeasure(want)); got != want {
				t.Errorf("%v: %q, want %q", c.l, got, want)
			}
		}
		// then the end of the words, with the names as short as before
		words := []rune(strings.TrimSuffix(least, " ×12"))
		want := string(words[:len(words)-2]) + "… ×12"
		if got := fitted(modelMeasure(least) - 1); got != want {
			t.Errorf("%v, no room: %q, want %q", c.l, got, want)
		}
	}

	// seen on Windows: the longer names came back and left "н…" of the last words
	anna := actionsMsg(t, map[string]any{"past": []any{pastAction("send_file",
		map[string]any{"who": "Анна Кузнецова", "file": "quarterly-report-for-th…rtment-2026.xlsx", "count": 12})}})
	seen := rowTime() + "ИИ (Анна К…): Отправляет файл «quar…26.xlsx» н… ×12"
	want := rowTime() + "ИИ (Ан…): Отправляет файл «q….xlsx» на компьют… ×12"
	if got := rowTexts(t, LocaleRU, anna, modelMeasure(seen)); !reflect.DeepEqual(got, []string{want}) {
		t.Errorf("got %q, want %q", got, want)
	}
}
