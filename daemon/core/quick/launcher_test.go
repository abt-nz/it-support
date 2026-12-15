// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package quick

import (
	"context"
	"encoding/json"
	"os"
	"testing"
	"time"

	"github.com/abt-nz/it-support/daemon/core/ipc"
)

func TestLauncherRefusesBadSessionID(t *testing.T) {
	l := NewLauncher(nil)
	for _, id := range []string{"", "../x", "a b", `a\b`} {
		if h, err := l.Launch(context.Background(), id); err == nil {
			_ = h.Close()
			t.Fatalf("launched for session id %q", id)
		}
	}
	if !l.UserPresent() {
		t.Fatal("the exe is started by the user: UserPresent must be true")
	}
}

func TestInProcessHelperPIDIsThisProcess(t *testing.T) {
	h, err := NewLauncher(t.Logf).Launch(context.Background(), "s_0123456789abcdef0123")
	if err != nil {
		t.Fatal(err)
	}
	defer h.Close()
	if h.PID() != os.Getpid() {
		t.Fatalf("PID %d, want this process %d (the session manager checks it)", h.PID(), os.Getpid())
	}
}

// The in-process helper speaks the same §E frames as the service's helper: hello first, naming this
// process and the session id, then the indicator protocol.
func TestInProcessHelperHelloAndIndicator(t *testing.T) {
	l := NewLauncher(t.Logf)
	h, err := l.Launch(context.Background(), "s_0123456789abcdef0123")
	if err != nil {
		t.Fatal(err)
	}
	defer h.Close()

	recv := func() map[string]any {
		type res struct {
			f   ipc.Frame
			err error
		}
		c := make(chan res, 1)
		go func() { f, err := h.Recv(); c <- res{f, err} }()
		select {
		case r := <-c:
			if r.err != nil {
				t.Fatalf("recv: %v", r.err)
			}
			var m map[string]any
			if json.Unmarshal(r.f.Payload, &m) != nil {
				t.Fatalf("not JSON: %q", r.f.Payload)
			}
			return m
		case <-time.After(5 * time.Second):
			t.Fatal("no frame from the helper")
			return nil
		}
	}
	hello := recv()
	if hello["t"] != "hello" || hello["session_id"] != "s_0123456789abcdef0123" || hello["pid"] != float64(os.Getpid()) {
		t.Fatalf("hello = %v", hello)
	}
	if err := h.Send(map[string]any{"t": "indicator_show", "operators": []map[string]any{{"name": "Anna"}}}); err != nil {
		t.Fatal(err)
	}
	st := recv()
	if st["t"] != "indicator_state" || st["shown"] != true {
		t.Fatalf("indicator_state = %v", st)
	}
}

func TestInProcessHelperCloseIsIdempotentAndEndsRecv(t *testing.T) {
	l := NewLauncher(nil)
	h, err := l.Launch(context.Background(), "s_0123456789abcdef0123")
	if err != nil {
		t.Fatal(err)
	}
	_ = h.Close()
	_ = h.Close()
	done := make(chan error, 1)
	go func() {
		for {
			if _, err := h.Recv(); err != nil {
				done <- err
				return
			}
		}
	}()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("Recv still blocks after Close")
	}
}
