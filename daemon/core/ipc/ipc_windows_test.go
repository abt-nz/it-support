// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ipc

import (
	"context"
	"fmt"
	"os"
	"testing"
	"time"

	"github.com/Microsoft/go-winio"
	"golang.org/x/sys/windows"
)

// The service asks whether a helper is still there by writing to its pipe: once the helper has closed its end, the
// write fails at once, whatever is still unread in either direction.
func TestWindowsSendFailsOnceThePeerHasClosed(t *testing.T) {
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		t.Fatal(err)
	}
	// the product's pipe is for SYSTEM alone; this one is for the user of the test
	s, err := listenSDDL(fmt.Sprintf("peer-closed-%d", os.Getpid()), "D:P(A;;GA;;;"+user.User.Sid.String()+")")
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	type accepted struct {
		c   *Conn
		err error
	}
	ch := make(chan accepted, 1)
	go func() {
		c, err := s.Accept(ctx, os.Getpid())
		ch <- accepted{c, err}
	}()
	limit := 5 * time.Second
	client, err := winio.DialPipe(s.Name(), &limit)
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	a := <-ch
	if a.err != nil {
		t.Fatal(a.err)
	}
	defer a.c.Close()

	within := func(what string, f func() error) error {
		t.Helper()
		done := make(chan error, 1)
		go func() { done <- f() }()
		select {
		case err := <-done:
			return err
		case <-time.After(time.Second):
			t.Fatalf("%s does not return within a second", what)
			return nil
		}
	}
	msg := map[string]any{"t": "still_there"}
	if err := within("a write to the server", func() error { _, err := client.Write([]byte("unread")); return err }); err != nil {
		t.Fatal(err)
	}
	// the control: while the peer is there the same write succeeds
	if err := within("Send", func() error { return a.c.Send(msg) }); err != nil {
		t.Fatalf("Send with the peer there: %v", err)
	}
	if err := client.Close(); err != nil {
		t.Fatal(err)
	}
	if err := within("Send", func() error { return a.c.Send(msg) }); err == nil {
		t.Error("Send succeeds after the peer has closed the pipe")
	}
}
