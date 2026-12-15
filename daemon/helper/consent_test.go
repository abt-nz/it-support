// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"context"
	"testing"
	"time"
)

func TestConsentCountdown_GrantBeforeTimeout(t *testing.T) {
	c := NewConsentCountdown()
	go func() {
		time.Sleep(5 * time.Millisecond)
		c.Grant()
	}()
	got := c.Wait(context.Background(), 200*time.Millisecond)
	if got != ConsentGranted {
		t.Fatalf("got %v, want %v", got, ConsentGranted)
	}
}

func TestConsentCountdown_DenyBeforeTimeout(t *testing.T) {
	c := NewConsentCountdown()
	go func() {
		time.Sleep(5 * time.Millisecond)
		c.Deny()
	}()
	got := c.Wait(context.Background(), 200*time.Millisecond)
	if got != ConsentDenied {
		t.Fatalf("got %v, want %v", got, ConsentDenied)
	}
}

func TestConsentCountdown_NoAnswerMeansTimeout(t *testing.T) {
	c := NewConsentCountdown()
	start := time.Now()
	got := c.Wait(context.Background(), 20*time.Millisecond)
	elapsed := time.Since(start)
	if got != ConsentTimeout {
		t.Fatalf("got %v, want %v", got, ConsentTimeout)
	}
	if elapsed < 20*time.Millisecond {
		t.Fatalf("returned before the timeout elapsed: %v", elapsed)
	}
}

func TestConsentCountdown_LateGrantAfterTimeoutIsNoOp(t *testing.T) {
	c := NewConsentCountdown()
	got := c.Wait(context.Background(), 10*time.Millisecond)
	if got != ConsentTimeout {
		t.Fatalf("got %v, want %v", got, ConsentTimeout)
	}
	// Must not panic or deadlock: resolve() on an already-resolved countdown
	// is a documented no-op.
	c.Grant()
	c.Deny()
}

func TestConsentCountdown_FirstDecisionWins(t *testing.T) {
	c := NewConsentCountdown()
	c.Grant()
	c.Deny() // must not override the first decision, and must not panic/block
	got := c.Wait(context.Background(), 50*time.Millisecond)
	if got != ConsentGranted {
		t.Fatalf("got %v, want %v (first decision should win)", got, ConsentGranted)
	}
}

func TestConsentCountdown_ContextCancelMeansTimeout(t *testing.T) {
	c := NewConsentCountdown()
	ctx, cancel := context.WithCancel(context.Background())
	go func() {
		time.Sleep(5 * time.Millisecond)
		cancel()
	}()
	got := c.Wait(ctx, time.Second)
	if got != ConsentTimeout {
		t.Fatalf("got %v, want %v", got, ConsentTimeout)
	}
}
