// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package session

import (
	"errors"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"unsafe"

	"github.com/abt-nz/it-support/daemon/core/link"
	"github.com/abt-nz/it-support/daemon/core/ops"
	"github.com/google/uuid"
)

// putSeen is the file an upload opens in these tests; it records the request.
type putSeen struct {
	req       ops.PutRequest
	final     string
	commitErr error
	commits   int
	aborts    int
}

func (p *putSeen) Write(b []byte) (int, error) { return len(b), nil }
func (p *putSeen) Sync() error                 { return nil }
func (p *putSeen) Commit() (string, error)     { p.commits++; return p.final, p.commitErr }
func (p *putSeen) Abort()                      { p.aborts++ }

// openWith replaces how m.uploads opens a file. The seam is private to package ops, hence the reflection.
func openWith(t *testing.T, m *Manager, open func(ops.PutRequest) (*putSeen, error)) {
	t.Helper()
	f := reflect.ValueOf(m.uploads).Elem().FieldByName("open")
	if !f.IsValid() || f.Kind() != reflect.Func || f.Type().NumOut() != 2 {
		t.Fatal("ops.Uploads has no open seam")
	}
	f = reflect.NewAt(f.Type(), unsafe.Pointer(f.UnsafeAddr())).Elem()
	f.Set(reflect.MakeFunc(f.Type(), func(args []reflect.Value) []reflect.Value {
		p, err := open(args[0].Interface().(ops.PutRequest))
		file, e := reflect.New(f.Type().Out(0)).Elem(), reflect.New(f.Type().Out(1)).Elem()
		if err != nil {
			e.Set(reflect.ValueOf(err))
		} else {
			file.Set(reflect.ValueOf(p))
		}
		return []reflect.Value{file, e}
	}))
}

func filePutMsg(t *testing.T, id, sid, name, path string, data []byte) (link.Message, uuid.UUID) {
	t.Helper()
	tid := uuid.New()
	f := map[string]any{"t": "file_put", "id": id, "session_id": sid, "transfer_id": tid.String(), "name": name,
		"size": len(data), "sha256": sha256Hex(data), "overwrite": false}
	if path != "" {
		f["path"] = path
	}
	return msg(t, f), tid
}

func lastChunk(t *testing.T, m *Manager, tid uuid.UUID, data []byte) {
	t.Helper()
	c, err := link.EncodeChunk([16]byte(tid), 0, data, true)
	if err != nil {
		t.Fatal(err)
	}
	m.OnBinary(c)
}

func TestUploadCarriesTheSessionUser(t *testing.T) {
	data := []byte("x")
	check := func(t *testing.T, m *Manager, up *fakeUp, sid string, win uint32, user string, self bool) {
		t.Helper()
		var got []ops.PutRequest
		openWith(t, m, func(r ops.PutRequest) (*putSeen, error) {
			got = append(got, r)
			return &putSeen{final: `C:\final`}, nil
		})
		put, tid := filePutMsg(t, "p1", sid, "report.txt", "", data)
		m.OnMessage(put)
		lastChunk(t, m, tid, data)
		if res := up.waitRes(t, "p1"); res["ok"] != true || res["path"] != `C:\final` {
			t.Fatalf("res = %v", res)
		}
		if len(got) != 1 {
			t.Fatalf("%d opens", len(got))
		}
		r := got[0]
		if r.WinSession != win || r.TargetSID != user || r.Self != self || r.Name != "report.txt" || r.Path != "" || r.Owner != sid {
			t.Fatalf("request = %+v; want session %d, user %q, self %v", r, win, user, self)
		}
	}
	t.Run("pinned", func(t *testing.T) {
		m, up, _ := newTargetTest(t, granted)
		startT(t, m, "r1", "s_1", "ask", tgt("1002", 18))
		if res := up.waitRes(t, "r1"); res["ok"] != true {
			t.Fatalf("start = %v", res)
		}
		check(t, m, up, "s_1", 18, tsid+"1002", false)
	})
	t.Run("not pinned", func(t *testing.T) {
		m, up, l := newTest(t, granted)
		activate(t, m, up, l, "s_1")
		check(t, m, up, "s_1", 0, "", false)
	})
	t.Run("quick", func(t *testing.T) {
		m, up, _, _ := newQuick(t, grantedNoPrompt)
		if res := startQuick(t, m, up, "r1", "s_1"); res["ok"] != true {
			t.Fatalf("start = %v", res)
		}
		check(t, m, up, "s_1", 0, "", true)
	})
}

func TestUploadAnswerHasRealPath(t *testing.T) {
	const real = `D:\Real\Folder`
	redirected := &ops.Error{Code: "path_redirected", Msg: "the folder is a link", RealPath: real}
	for _, c := range []struct {
		name            string
		openErr, commit error
		code, real      string
	}{
		{name: "refused at the start", openErr: redirected, code: "path_redirected", real: real},
		{name: "refused at the end", commit: redirected, code: "path_redirected", real: real},
		{name: "real place unknown", openErr: &ops.Error{Code: "path_redirected", Msg: "the folder is a link"}, code: "path_redirected"},
		{name: "another error", openErr: errors.New("boom"), code: "boom"},
	} {
		t.Run(c.name, func(t *testing.T) {
			m, up, l := newTest(t, granted)
			activate(t, m, up, l, "s_1")
			openWith(t, m, func(ops.PutRequest) (*putSeen, error) {
				if c.openErr != nil {
					return nil, c.openErr
				}
				return &putSeen{commitErr: c.commit}, nil
			})
			data := []byte("x")
			put, tid := filePutMsg(t, "p1", "s_1", "a.txt", filepath.Join(t.TempDir(), "a.txt"), data)
			m.OnMessage(put)
			if c.openErr == nil {
				lastChunk(t, m, tid, data)
			}
			res := up.waitRes(t, "p1")
			text, _ := res["error"].(string)
			if res["ok"] != false || !strings.HasPrefix(text, c.code) {
				t.Fatalf("res = %v, want %s", res, c.code)
			}
			// The path is text from the PC: it travels in a field of its own only.
			if strings.Contains(text, real) {
				t.Fatalf("the error text holds the path: %q", text)
			}
			got, has := res["real_path"]
			if has != (c.real != "") || (has && got != c.real) {
				t.Fatalf("real_path = %v (%v), want %q", got, has, c.real)
			}
		})
	}
}

// The session ends between the gate and the upload: a file without a folder gets the same end as one with a path.
func TestUploadWithoutPathOfAnEndedSessionCommitsNothing(t *testing.T) {
	m, up, l := newTest(t, granted)
	activate(t, m, up, l, "s_1")
	s := liveSess(t, m, "s_1")
	file := &putSeen{final: `C:\final`}
	opens := 0
	openWith(t, m, func(ops.PutRequest) (*putSeen, error) { opens++; return file, nil })
	m.beforeUpload = func() { m.end(s, "client_abort", true) }
	data := []byte("x")
	put, tid := filePutMsg(t, "p1", "s_1", "a.txt", "", data)
	m.OnMessage(put)
	if res := up.waitRes(t, "p1"); res["ok"] != false || res["error"] != sessionEndedText {
		t.Fatalf("res = %v, want %q", res, sessionEndedText)
	}
	lastChunk(t, m, tid, data)
	if n := up.resCount("p1"); n != 1 {
		t.Fatalf("%d answers", n)
	}
	if file.commits != 0 || file.aborts != opens {
		t.Fatalf("%d opens, %d commits, %d aborts", opens, file.commits, file.aborts)
	}
}
