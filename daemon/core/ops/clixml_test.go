// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

import (
	"strings"
	"testing"
)

const (
	xmlOpen  = `<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04">`
	xmlClose = `</Objs>`
)

func convertCLIXML(chunks ...[]byte) string {
	var c clixmlText
	var out []byte
	for _, b := range chunks {
		out = append(out, c.convert(append([]byte(nil), b...), false)...)
	}
	out = append(out, c.convert(nil, true)...)
	return string(out)
}

func errElem(s string) string { return `<S S="Error">` + s + `</S>` }

func progressElem(body string) string {
	return `<Obj S="progress" RefId="0"><TN RefId="0"><T>System.Management.Automation.PSCustomObject</T><T>System.Object</T></TN>` +
		`<MS><I64 N="SourceId">1</I64><PR N="Record"><AV>` + body + `</AV><AI>0</AI><Nil /><PI>-1</PI><PC>-1</PC><T>Completed</T><SR>-1</SR><SD> </SD></PR></MS></Obj>`
}

// informationElem is the record that Write-Host leaves on stderr.
func informationElem(text string) string {
	return `<Obj S="information" RefId="0"><TN RefId="0"><T>System.Management.Automation.InformationRecord</T><T>System.Object</T></TN>` +
		`<ToString>` + text + `</ToString><Props><Obj N="MessageData" RefId="1"><TN RefId="1"><T>System.Management.Automation.HostInformationMessage</T><T>System.Object</T></TN>` +
		`<ToString>` + text + `</ToString><Props><S N="Message">` + text + `</S><B N="NoNewLine">false</B></Props></Obj>` +
		`<S N="Source">Write-Host</S><Obj N="Tags" RefId="2"><TN RefId="2"><T>System.Collections.ObjectModel.Collection</T><T>System.Object</T></TN>` +
		`<LST><S>PSHOST</S></LST></Obj></Props></Obj>`
}

func checkCLIXML(t *testing.T, name, in, want string) {
	t.Helper()
	for _, chunks := range chunkings([]byte(in)) {
		if got := convertCLIXML(chunks...); got != want {
			t.Errorf("%s (%d chunks, first of %d bytes):\n got %q\nwant %q", name, len(chunks), len(chunks[0]), got, want)
			return
		}
	}
}

func TestCLIXMLToText(t *testing.T) {
	nested := `<Obj S="progress" RefId="1"><MS><Obj N="a" RefId="2"><MS><Obj N="b" RefId="3"><S>hidden</S></Obj></MS></Obj><S N="c">hidden too</S></MS></Obj>`
	for _, c := range []struct{ name, in, want string }{
		{"error", "#< CLIXML\r\n" + xmlOpen + errElem(`Get-Item : no path_x000D__x000A_`) + errElem(`At line:1 char:1_x000D__x000A_`) + xmlClose,
			"Get-Item : no path\r\nAt line:1 char:1\r\n"},
		{"error text is not prefixed or ended", xmlOpen + errElem("one ") + errElem("two") + xmlClose, "one two"},
		{"header with LF", "#< CLIXML\n" + xmlOpen + errElem("x") + xmlClose, "x"},
		{"warning, verbose, debug", xmlOpen + `<S S="warning">careful</S><S S="verbose">looking</S><S S="debug">value</S>` + xmlClose,
			"WARNING: careful\nVERBOSE: looking\nDEBUG: value\n"},
		{"progress dropped", xmlOpen + progressElem("Preparing modules.") + errElem("e") + progressElem("x") + xmlClose, "e"},
		{"nested progress dropped", xmlOpen + nested + errElem("e") + xmlClose, "e"},
		{"information dropped", "#< CLIXML\r\n" + xmlOpen + informationElem("hi") + errElem("e") + informationElem("bye") + xmlClose, "e"},
		{"entities", xmlOpen + errElem(`&lt;a&gt; &amp; &quot;q&quot; &apos;s&apos; &amp;lt;`) + xmlClose, `<a> & "q" 's' &lt;`},
		{"escapes", xmlOpen + errElem(`a_x005F_x000D_ b_x005F_c _xD83D__xDE00_ _x0416__x0009_| a_b`) + xmlClose, "a_x000D_ b_c 😀 Ж\t| a_b"},
		{"warning escapes", xmlOpen + `<S S="warning">&lt;w&gt;_x0416_</S>` + xmlClose, "WARNING: <w>Ж\n"},
		{"raw text between elements", xmlOpen + errElem("a_x000A_") + "native says <this> # that\r\n" + errElem("b_x000A_") + xmlClose,
			"a\nnative says <this> # that\r\nb\n"},
		{"text around the block", "before\r\n" + xmlOpen + errElem("in") + xmlClose + "after <x/>\r\n", "before\r\nin" + "after <x/>\r\n"},
		{"two blocks", "#< CLIXML\r\n" + xmlOpen + errElem("a") + xmlClose + "mid|" + xmlOpen + errElem("b") + xmlClose, "amid|b"},
		{"empty block", "#< CLIXML\r\n" + xmlOpen + xmlClose, ""},
	} {
		checkCLIXML(t, c.name, c.in, c.want)
	}
}

func TestCLIXMLLeavesOtherTextAlone(t *testing.T) {
	for _, in := range []string{
		"a < b\n# comment\n<root attr='1'/>\n",
		"#<not the header\n",
		"<Obj>not clixml</Obj>\n",
		`<Objs a="1"><S S="Error">x_x000D_&lt;</S></Objs>` + "\n",
		"tail <",
		"tail #",
		"<Objs",
		"&lt; _x000D_ outside XML\n",
	} {
		checkCLIXML(t, "plain", in, in)
	}
}

// A child PowerShell's own block inside the parent's must not end the parent's.
func TestCLIXMLChildBlockInsideABlock(t *testing.T) {
	in := xmlOpen + errElem("one|") + "#< CLIXML\r\n" + xmlOpen + errElem("two|") + xmlClose + errElem("three|") + xmlClose + "tail"
	for _, chunks := range chunkings([]byte(in)) {
		got := convertCLIXML(chunks...)
		for _, want := range []string{"one|", "two|", "three|", "tail"} {
			if !strings.Contains(got, want) {
				t.Fatalf("%q lost in %q", want, got)
			}
		}
		if strings.Contains(got, "<S ") || strings.Contains(got, "Objs") {
			t.Fatalf("XML left in %q", got)
		}
	}
}

func TestCLIXMLCutOffIsEmittedAtTheEnd(t *testing.T) {
	if got := convertCLIXML([]byte(xmlOpen + `<S S="Error">partial text`)); !strings.Contains(got, "partial text") {
		t.Errorf("cut-off element lost: %q", got)
	}
	got := convertCLIXML([]byte(xmlOpen + errElem("done|") + `<S S="Err`))
	if !strings.HasPrefix(got, "done|") || !strings.Contains(got, `<S S="Err`) {
		t.Errorf("cut-off tag lost: %q", got)
	}
	if in := `<Objs Version="1.1.0.1" xm`; convertCLIXML([]byte(in)) != in {
		t.Errorf("cut-off start tag: %q", convertCLIXML([]byte(in)))
	}
}

func TestCLIXMLHeldElementIsBounded(t *testing.T) {
	if clixmlMaxHeld != 64<<10 {
		t.Fatalf("clixmlMaxHeld = %d", clixmlMaxHeld)
	}
	feed := func(c *clixmlText, s string) (out []byte) {
		for len(s) > 0 {
			n := min(len(s), 1000)
			out = append(out, c.convert([]byte(s[:n]), false)...)
			s = s[n:]
		}
		return out
	}
	// under the limit the element is still converted
	var c clixmlText
	long := strings.Repeat("Z", 60<<10)
	out := feed(&c, xmlOpen+errElem(long+"_x000A_")+xmlClose)
	out = append(out, c.convert(nil, true)...)
	if string(out) != long+"\n" {
		t.Fatalf("a %d-byte element: %d bytes out, starting %.80q", len(long), len(out), out)
	}
	// over it the element comes out raw instead of being held on
	c = clixmlText{}
	long = strings.Repeat("Z", 200<<10)
	out = feed(&c, xmlOpen+`<S S="Error">`+long)
	if held := len(long) - strings.Count(string(out), "Z"); held > clixmlMaxHeld {
		t.Fatalf("%d bytes still held (limit %d)", held, clixmlMaxHeld)
	}
	out = append(out, c.convert(nil, true)...)
	if n := strings.Count(string(out), "Z"); n != len(long) {
		t.Fatalf("%d of %d bytes came out", n, len(long))
	}
}

func TestCLMStderrCLIXMLDecodedFromOEM(t *testing.T) {
	injectOEM(t, cp866)
	in := append([]byte("#< CLIXML\r\n"+xmlOpen+progressElem("p")+`<S S="Error">`), toCP866("Не найден путь")...)
	in = append(in, "_x000D__x000A_</S>"+xmlClose...)
	for _, chunks := range chunkings(in) {
		p := newCLMPipe(t)
		p.enterCLM()
		for _, c := range chunks {
			p.write(p.e, c)
		}
		p.flush()
		if p.errb.String() != "Не найден путь\r\n" {
			t.Fatalf("%d chunks, first of %d bytes: %q", len(chunks), len(chunks[0]), p.errb.String())
		}
	}
}

func TestUnescapeCLIXML(t *testing.T) {
	for in, want := range map[string]string{
		"":                "",
		"plain":           "plain",
		"a_x000D__x000A_": "a\r\n",
		"_x005F_":         "_",
		"_x005F_x000D_":   "_x000D_",
		"_xD83D__xDE00_":  "😀",
		"_x0416_":         "Ж",
		"a_b_c":           "a_b_c",
		"_x12_":           "_x12_",
		"_xZZZZ_":         "_xZZZZ_",
		"end_x000D":       "end_x000D",
		"_":               "_",
	} {
		if got := unescapeCLIXML(in); got != want {
			t.Errorf("unescapeCLIXML(%q) = %q, want %q", in, got, want)
		}
	}
}
