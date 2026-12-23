// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package ops

// Outside Constrained Language Mode: CLIXML on stderr becomes plain text,
// nothing is decoded from the OEM code page and stdout is not touched.

import (
	"context"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const xmlHeader = "#< CLIXML\r\n"

func warningElem(s string) string { return `<S S="warning">` + s + `</S>` }

// writeReused writes b the way io.Copy does: from a buffer that is overwritten
// after the call, so a writer that keeps a slice of it shows.
func (p *clmPipe) writeReused(w io.Writer, b []byte) {
	p.t.Helper()
	buf := append([]byte(nil), b...)
	p.write(w, buf)
	for i := range buf {
		buf[i] = '!'
	}
}

// checkFullStderr feeds in to stderr of a command that never printed the mark,
// under every chunking.
func checkFullStderr(t *testing.T, name, in, want string) {
	t.Helper()
	for _, chunks := range chunkings([]byte(in)) {
		p := newCLMPipe(t)
		for _, c := range chunks {
			p.writeReused(p.e, c)
		}
		p.flush()
		if got := p.errb.String(); got != want || p.out.Len() != 0 {
			t.Errorf("%s (%d chunks, first of %d bytes):\n got %q\nwant %q\nstdout %q", name, len(chunks), len(chunks[0]), got, want, p.out.String())
			return
		}
	}
}

// pieces cuts s into pieces of n bytes.
func pieces(s string, n int) (all []string) {
	for len(s) > n {
		all, s = append(all, s[:n]), s[n:]
	}
	return append(all, s)
}

func TestFullModeStderrCLIXMLBecomesText(t *testing.T) {
	injectOEM(t, cp866) // any decoding would show
	continued := errElem(`Write-Error 'boom' -ErrorAction Continue : boom_x000D__x000A_`) +
		errElem(`    + CategoryInfo          : NotSpecified: (:) [Write-Error], WriteErrorException_x000D__x000A_`) +
		errElem(` _x000D__x000A_`)
	for _, c := range []struct{ name, in, want string }{
		{"warning", xmlHeader + xmlOpen + warningElem("careful") + xmlClose, "WARNING: careful\n"},
		{"verbose and debug", xmlHeader + xmlOpen + `<S S="verbose">looking</S><S S="debug">value</S>` + xmlClose,
			"VERBOSE: looking\nDEBUG: value\n"},
		{"Write-Host record", xmlHeader + xmlOpen + informationElem("hi") + xmlClose, ""},
		{"record between warnings", xmlHeader + xmlOpen + warningElem("a") + informationElem("hi") + warningElem("b") + xmlClose,
			"WARNING: a\nWARNING: b\n"},
		{"progress", xmlHeader + xmlOpen + progressElem("Preparing modules.") + errElem("e") + xmlClose, "e"},
		{"continued error", xmlHeader + xmlOpen + continued + xmlClose,
			"Write-Error 'boom' -ErrorAction Continue : boom\r\n" +
				"    + CategoryInfo          : NotSpecified: (:) [Write-Error], WriteErrorException\r\n" +
				" \r\n"},
		{"non-ASCII UTF-8 in elements", xmlHeader + xmlOpen + warningElem("Внимание ü 😀") + errElem("Ошибка_x000A_") + xmlClose,
			"WARNING: Внимание ü 😀\nОшибка\n"},
		{"invalid bytes in an element", xmlHeader + xmlOpen + errElem("\x80\x81\xff Ж\xc3_x000A_") + xmlClose,
			"\x80\x81\xff Ж\xc3\n"},
		{"child block inside the parent's",
			xmlHeader + xmlOpen + errElem("one|") + xmlHeader + xmlOpen + errElem("two|") + xmlClose + errElem("three|") + xmlClose + "tail",
			"one|two|three|tail"},
		{"child block after native text",
			"native line\r\n" + xmlHeader + xmlOpen + warningElem("child") + xmlClose + "end\r\n",
			"native line\r\nWARNING: child\nend\r\n"},
		{"native text around and between elements",
			"native <a> # b\r\n" + xmlHeader + xmlOpen + errElem("e_x000A_") +
				"mid <x> &lt; _x000D_ \x80\xff Жё\r\n" + errElem("f_x000A_") + xmlClose + "after #<not\x00 <",
			"native <a> # b\r\ne\nmid <x> &lt; _x000D_ \x80\xff Жё\r\nf\nafter #<not\x00 <"},
	} {
		checkFullStderr(t, c.name, c.in, c.want)
	}
}

func TestFullModeOtherTextPassesUnchanged(t *testing.T) {
	injectOEM(t, cp866)
	for _, in := range []string{
		"a < b\n# comment\n<root attr='1'/>\n",
		"a <",
		"<",
		"#",
		"x #< CLIXM",
		"tail <Objs",
		"x <Obj",
		`x <Objs Version="1.1.0.1" xm`,
		"<Obj>not clixml</Obj>\n",
		`<Objs a="1"><S S="Error">x_x000D_&lt;</S></Objs>` + "\n",
		"#<\x80\xff<\xfe\x00\xc3",
		"\x80\x81\xff Привет &lt; _x000D_\r\n",
	} {
		checkFullStderr(t, "plain", in, in)
	}
}

// PowerShell closes its block only when it ends, so what a native program
// writes meanwhile is inside it. Its own XML is not a record of a stream.
func TestFullModeNativeXMLInsideAnOpenBlock(t *testing.T) {
	const native = "<Object>keep</Object>\r\n<Obj>mine</Obj>\r\n<Obj id=\"1\">too</Obj>\r\n"
	checkFullStderr(t, "native XML", xmlHeader+xmlOpen+errElem("a|")+native+errElem("|b")+xmlClose, "a|"+native+"|b")
}

func TestFullModeStdoutIsByteForByte(t *testing.T) {
	injectOEM(t, cp866)
	in := "text <\r\n" + xmlHeader + xmlOpen + errElem("a_x000D_") + informationElem("hi") + xmlClose + "\x80\x81\xff\xfe\x00 Привет #"
	for _, chunks := range chunkings([]byte(in)) {
		p := newCLMPipe(t)
		for _, c := range chunks {
			p.writeReused(p.o, c)
		}
		p.flush()
		if p.out.String() != in || p.errb.Len() != 0 {
			t.Fatalf("%d chunks, first of %d bytes: stdout %q stderr %q", len(chunks), len(chunks[0]), p.out.String(), p.errb.String())
		}
	}
}

func TestFullModeHeldTextComesOutOnFlushAndLaterWritesArrive(t *testing.T) {
	injectOEM(t, cp866)
	p := newCLMPipe(t)
	p.write(p.e, []byte("a <"))
	p.flush()
	if p.errb.String() != "a <" {
		t.Fatalf("after flush: %q", p.errb.String())
	}
	p.write(p.e, []byte(" late #"))
	p.flush()
	if p.errb.String() != "a < late #" {
		t.Fatalf("after a late write: %q", p.errb.String())
	}

	// a flush between two elements of a block that is still open
	p = newCLMPipe(t)
	p.write(p.e, []byte(xmlHeader+xmlOpen+errElem("a|")))
	p.flush()
	p.write(p.e, []byte(errElem("b")+xmlClose))
	p.flush()
	if p.errb.String() != "a|b" {
		t.Fatalf("flush inside a block: %q", p.errb.String())
	}

	// a cut-off string element is not lost
	p = newCLMPipe(t)
	p.write(p.e, []byte(xmlHeader+xmlOpen+`<S S="Error">partial text`))
	p.flush()
	if !strings.Contains(p.errb.String(), "partial text") {
		t.Fatalf("cut-off element lost: %q", p.errb.String())
	}
}

// A flush can fall anywhere inside a record (a background program holds the
// pipe): what comes later must still be dropped up to the record's end.
func TestFullModeRecordGoesOnAfterAFlush(t *testing.T) {
	for _, elem := range []string{informationElem("hi"), progressElem("p")} {
		for n := strings.Index(elem, ">") + 1; n <= len(elem); n++ {
			p := newCLMPipe(t)
			p.writeReused(p.e, []byte(xmlHeader+xmlOpen+elem[:n]))
			p.flush()
			if p.errb.Len() != 0 {
				t.Fatalf("cut at %d, after flush: %q", n, p.errb.String())
			}
			p.writeReused(p.e, []byte(elem[n:]+errElem("next")+xmlClose))
			p.flush()
			if p.errb.String() != "next" {
				t.Fatalf("cut at %d (%q | %q): %q", n, elem[max(0, n-20):n], elem[n:min(len(elem), n+20)], p.errb.String())
			}
		}
	}
}

func TestFullModeCutOffRecordIsDropped(t *testing.T) {
	injectOEM(t, cp866)
	for _, elem := range []string{informationElem("hi"), progressElem("p")} {
		// from the end of the record's start tag to one byte short of its end
		for n := strings.Index(elem, ">") + 1; n < len(elem); n++ {
			in := []byte(xmlHeader + xmlOpen + errElem("e|") + elem[:n])
			for _, chunks := range chunkings(in)[:2] { // whole and byte by byte
				p := newCLMPipe(t)
				for _, c := range chunks {
					p.writeReused(p.e, c)
				}
				p.flush()
				if p.errb.String() != "e|" {
					t.Fatalf("cut at %d, %d chunks: %q", n, len(chunks), p.errb.String())
				}
			}
		}
	}
}

func TestFullModeLongRecordLeavesNothing(t *testing.T) {
	injectOEM(t, cp866)
	// every string of the record alone is longer than what may be held
	long := strings.Repeat("y", clixmlMaxHeld+6<<10)
	for name, elem := range map[string]string{"information": informationElem(long), "progress": progressElem(long)} {
		head := xmlHeader + xmlOpen + errElem("before|")
		whole := head + elem + errElem("after") + xmlClose
		cut := head + elem[:len(elem)-10]
		for _, size := range []int{len(whole), 1, 7, 4096, 32 << 10, clixmlMaxHeld + 1} {
			for _, c := range []struct{ in, want string }{{whole, "before|after"}, {cut, "before|"}} {
				p := newCLMPipe(t)
				for _, s := range pieces(c.in, size) {
					p.write(p.e, []byte(s))
				}
				p.flush()
				if got := p.errb.String(); got != c.want {
					t.Fatalf("%s, pieces of %d: %d bytes out, starting %.200q", name, size, len(got), got)
				}
			}
		}
		// dropped as it arrives, not collected first
		var c clixmlText
		for _, s := range pieces(whole, 1000) {
			c.convert([]byte(s), false)
			if len(c.held) > clixmlMaxTail {
				t.Fatalf("%s: %d bytes held", name, len(c.held))
			}
		}
	}
}

// stderr can arrive before the mark was seen on stdout: its CLIXML is converted
// at once, and decoding starts with what comes after the mark.
func TestStderrCLIXMLAcrossTheCLMMark(t *testing.T) {
	injectOEM(t, cp866)
	in := xmlHeader + xmlOpen + errElem("a_x000A_") + warningElem("b") + informationElem("hi") + errElem("c_x000A_") + xmlClose
	for i := 0; i <= len(in); i++ {
		p := newCLMPipe(t)
		p.writeReused(p.e, []byte(in[:i]))
		p.enterCLM()
		p.writeReused(p.e, []byte(in[i:]))
		p.flush()
		if p.errb.String() != "a\nWARNING: b\nc\n" || p.out.Len() != 0 {
			t.Fatalf("mark after %d bytes: stderr %q stdout %q", i, p.errb.String(), p.out.String())
		}
	}

	p := newCLMPipe(t)
	mark := clmMark(pipeCommand)
	p.write(p.o, []byte(mark[:10]))
	p.write(p.e, []byte(xmlHeader+xmlOpen+errElem("early \x80_x000A_")+`<S S="Err`))
	if p.errb.String() != "early \x80\n" {
		t.Fatalf("before the mark: %q", p.errb.String())
	}
	p.write(p.o, []byte(mark[10:]+"\n"))
	p.write(p.e, append(append([]byte(`or">`), toCP866("Привет")...), "_x000A_</S>"+xmlClose...))
	p.flush()
	if p.errb.String() != "early \x80\nПривет\n" || p.out.Len() != 0 {
		t.Fatalf("after the mark: stderr %q stdout %q", p.errb.String(), p.out.String())
	}
}

// printStub is a command for the shell stub that prints stdout and stderr with
// no mark, as PowerShell does outside Constrained Language Mode.
func printStub(t *testing.T, tail string, stdout, stderr string) string {
	t.Helper()
	dir := t.TempDir()
	outF, errF := filepath.Join(dir, "out"), filepath.Join(dir, "err")
	for name, data := range map[string]string{outF: stdout, errF: stderr} {
		if err := os.WriteFile(name, []byte(data), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	return "cat '" + outF + "'; cat '" + errF + "' >&2" + tail
}

func TestExecFullModeConvertsOnlyStderr(t *testing.T) {
	injectOEM(t, cp866)
	stdout := xmlHeader + xmlOpen + errElem("not stderr") + xmlClose + "\x80\x81\xff Привет\r\n"
	stderr := xmlHeader + xmlOpen + warningElem("w") + informationElem("hi") + errElem("Ошибка \x80_x000A_") + xmlClose
	res, err := Exec(context.Background(), ExecRequest{Command: printStub(t, "; exit 3", stdout, stderr), TimeoutS: 10})
	if err != nil || res.ExitCode == nil || *res.ExitCode != 3 || res.Truncated {
		t.Fatalf("%+v %v", res, err)
	}
	if res.Stdout != stdout || res.Stderr != "WARNING: w\nОшибка \x80\n" {
		t.Fatalf("stdout %q stderr %q", res.Stdout, res.Stderr)
	}
}

func TestExecCmdShellKeepsCLIXML(t *testing.T) {
	injectOEM(t, cp866)
	raw := xmlHeader + xmlOpen + warningElem("w") + informationElem("hi") + errElem("e_x000A_") + xmlClose + "\x80 <"
	res, err := Exec(context.Background(), ExecRequest{Shell: "cmd", Command: printStub(t, "", raw, raw), TimeoutS: 10})
	if err != nil || res.Stdout != raw || res.Stderr != raw {
		t.Fatalf("%q %q %v", res.Stdout, res.Stderr, err)
	}
}

func TestExecFullModeHeldStderrIsFlushedWhenABackgroundProgramHoldsThePipes(t *testing.T) {
	res, err := Exec(context.Background(), ExecRequest{Command: "printf 'a <' >&2; setsid sleep 8 &", TimeoutS: 60})
	if err != nil || res.Stdout != "" || res.Stderr != "a <" {
		t.Fatalf("%+v %v", res, err)
	}
}

func TestJobFullModeOffsetsAndCapCountConvertedText(t *testing.T) {
	injectOEM(t, cp866)
	noise := progressElem("p") + informationElem(strings.Repeat("h", 500))
	const want = "WARNING: внимание\nОшибка 1\r\n"
	stderr := xmlHeader + xmlOpen + noise + warningElem("внимание") + noise + errElem("Ошибка 1_x000D__x000A_") + xmlClose
	j, err := StartJob(context.Background(), ExecRequest{Command: printStub(t, "", "", stderr), TimeoutS: 10})
	if err != nil {
		t.Fatal(err)
	}
	waitDone(t, j, 8*time.Second)
	if sn := j.Snapshot(); sn.StderrTotal != int64(len(want)) || sn.StdoutTotal != 0 || sn.Truncated {
		t.Fatalf("%+v", sn)
	}
	r, err := j.Read("stderr", 0, 1000)
	if err != nil || r.Data != want || r.NextOffset != int64(len(want)) || r.Total != int64(len(want)) || r.Gap {
		t.Fatalf("%+v %v", r, err)
	}
	off := int64(len("WARNING: "))
	if r, _ := j.Read("stderr", off, 1000); r.Data != want[off:] || r.Offset != off {
		t.Fatalf("%+v", r)
	}

	// 100 bytes of text in far more bytes of XML, a cap of 20
	body := strings.Repeat("abcdefghij", 10)
	stderr = xmlHeader + xmlOpen + noise + errElem(body) + noise + xmlClose
	j, err = StartJob(context.Background(), ExecRequest{Command: printStub(t, "", "", stderr), MaxOutput: 20, TimeoutS: 10})
	if err != nil {
		t.Fatal(err)
	}
	waitDone(t, j, 8*time.Second)
	if sn := j.Snapshot(); sn.StderrTotal != 100 || !sn.Truncated {
		t.Fatalf("%+v", sn)
	}
	if r, _ := j.Read("stderr", 0, 1000); r.Data != body[:20] || r.NextOffset != 20 {
		t.Fatalf("head %+v", r)
	}
	if r, _ := j.Read("stderr", 20, 1000); !r.Gap || r.Offset != 80 || r.Data != body[80:] {
		t.Fatalf("tail %+v", r)
	}
	res, err := Exec(context.Background(), ExecRequest{Command: printStub(t, "", "", stderr), MaxOutput: 20, TimeoutS: 10})
	if err != nil || res.Stderr != body[:20] || !res.Truncated {
		t.Fatalf("%+v %v", res, err)
	}
	// text under the cap is not truncated, however long its XML
	stderr = xmlHeader + xmlOpen + noise + errElem("0123456789") + xmlClose
	res, err = Exec(context.Background(), ExecRequest{Command: printStub(t, "", "", stderr), MaxOutput: 20, TimeoutS: 10})
	if err != nil || res.Stderr != "0123456789" || res.Truncated {
		t.Fatalf("%+v %v", res, err)
	}
}

func TestJobFullModeReadWhileRunning(t *testing.T) {
	record := informationElem("hi")
	dir := t.TempDir()
	first, second, gate := filepath.Join(dir, "first"), filepath.Join(dir, "second"), filepath.Join(dir, "gate")
	for name, data := range map[string]string{
		first:  xmlHeader + xmlOpen + errElem("first_x000A_") + record[:len(record)/2],
		second: record[len(record)/2:] + errElem("second_x000A_") + xmlClose,
	} {
		if err := os.WriteFile(name, []byte(data), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	cmd := "cat '" + first + "' >&2; while [ ! -e '" + gate + "' ]; do sleep 0.05; done; cat '" + second + "' >&2"
	j, err := StartJob(context.Background(), ExecRequest{Command: cmd, TimeoutS: 20})
	if err != nil {
		t.Fatal(err)
	}
	defer j.Kill("test_end")
	for deadline := time.Now().Add(10 * time.Second); ; time.Sleep(10 * time.Millisecond) {
		r, err := j.Read("stderr", 0, 1000)
		if err != nil || !strings.HasPrefix("first\n", r.Data) {
			t.Fatalf("while running: %+v %v", r, err)
		}
		if r.Data == "first\n" {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("no text while the job runs: %+v", r)
		}
	}
	if err := os.WriteFile(gate, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	waitDone(t, j, 8*time.Second)
	if r, _ := j.Read("stderr", 6, 1000); r.Data != "second\n" || r.Total != int64(len("first\nsecond\n")) {
		t.Fatalf("%+v", r)
	}
}

// PowerShell's XML reaches the pipe in slabs cut anywhere, and a native program
// or the wrapper writes its line between two of them.
func TestFullModeLineInsideAnElement(t *testing.T) {
	injectOEM(t, cp866)
	for _, line := range []string{
		"Get-Item : Cannot find path 'C:\\nope' -> missing.\r\n",
		"\tat com.foo.Bar.<init>(Bar.java:12)\r\n",
		"usage: tool <command> [args]\r\n",
		"Unexpected token <html> at line 1<br/>\r\n",
	} {
		checkLineInsideAnElement(t, line)
	}
}

func checkLineInsideAnElement(t *testing.T, line string) {
	t.Helper()
	const head = xmlHeader + xmlOpen
	tail := errElem("after") + xmlClose
	for _, elem := range []string{informationElem("hi"), progressElem("p"), warningElem("careful")} {
		for n := 0; n <= len(elem); n++ {
			in := head + elem[:n] + line + elem[n:] + tail
			for _, chunks := range chunkings([]byte(in))[:2] { // whole and byte by byte
				p := newCLMPipe(t)
				for _, c := range chunks {
					p.writeReused(p.e, c)
				}
				p.flush()
				got := p.errb.String()
				if !strings.Contains(got, line) || !strings.HasSuffix(got, "after") {
					t.Fatalf("%q at %d, %d chunks: %q", elem[:n], n, len(chunks), got)
				}
			}
		}
	}

	// between two tags of a record nothing but the line comes out
	record := informationElem("hi")
	n := strings.Index(record[len(record)/2:], ">") + len(record)/2 + 1
	checkFullStderr(t, "between the halves of a record", head+record[:n]+line+line+record[n:]+tail, line+line+"after")
	// in the text of an element, the element is still converted
	checkFullStderr(t, "in a warning", head+`<S S="warning">care`+"\r\n"+`ful</S>`+tail, "care\r\nWARNING: ful\nafter")
}

// A child PowerShell killed in the middle of a record never closes it: the
// parent's elements and text still come out.
func TestFullModeCutOffRecordEndsAtTheNextElement(t *testing.T) {
	injectOEM(t, cp866)
	record := informationElem("hi")
	for n := len(`<Obj S="`); n < len(record); n++ {
		child := xmlHeader + xmlOpen + record[:n]
		in := xmlHeader + xmlOpen + child + errElem("parent|") + "plain\r\n" + xmlClose
		p := newCLMPipe(t)
		p.writeReused(p.e, []byte(in))
		p.flush()
		if p.errb.String() != "parent|plain\r\n" {
			t.Fatalf("child cut at %d: %q", n, p.errb.String())
		}
	}
	checkFullStderr(t, "cut record, then a child block",
		xmlHeader+xmlOpen+record[:len(record)/2]+xmlHeader+xmlOpen+errElem("next")+xmlClose+"end", "nextend")
}

// Only PowerShell's element names make a tag: a line with <init> in it, inside a
// record, loses nothing.
func TestFullModeTagsOfALineAreNotCounted(t *testing.T) {
	for _, line := range []string{
		"\tat com.foo.Bar.<init>(Bar.java:12)\r\n",
		"usage: tool <command> [args]\r\n",
		"Unexpected token <html> at line 1\r\n",
	} {
		checkFullStderr(t, "tags in a line",
			xmlHeader+xmlOpen+`<Obj S="information" RefId="0"><ToString>h`+line+xmlClose, "h"+line)
	}
}

func TestFullModeLongLineInsideARecord(t *testing.T) {
	line := strings.Repeat("E", 8<<10) + "\r\n"
	in := xmlHeader + xmlOpen + `<Obj S="information" RefId="0"><ToString>` + line + xmlClose
	for _, size := range []int{1, 1000, 4096, 6000} {
		p := newCLMPipe(t)
		for _, s := range pieces(in, size) {
			p.writeReused(p.e, []byte(s))
		}
		p.flush()
		if got := p.errb.String(); got != line {
			t.Fatalf("pieces of %d: %d bytes out, starting %.80q", size, len(got), got)
		}
	}
}

func TestFullModeLineInsideTheStartTagOfABlock(t *testing.T) {
	for _, line := range []string{"native line\r\n", "a -> b\r\n", "usage: tool <command>\r\n", "xmlns\r\n"} {
		for n := len("<Objs "); n < len(xmlOpen); n++ {
			in := xmlHeader + xmlOpen[:n] + line + xmlOpen[n:] + informationElem("hi") + errElem("after") + xmlClose
			checkFullStderr(t, "line in the start tag", in, line+"after")
		}
	}
}

func TestFullModeLineInsideAStringStartTag(t *testing.T) {
	const line = "see <br/> here\r\n"
	checkFullStderr(t, "self-closing tag in a line",
		xmlHeader+xmlOpen+`<S S="warn`+line+`ing">x</S>`+errElem("after")+xmlClose, "warn"+line+"xafter")
}
