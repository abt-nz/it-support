// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"context"
	"sync"
	"time"
)

// ConsentResult is the decision the helper reports back as §E
// `consent_result {result}` (and, one level up, §A's consent_result ∈
// granted|denied|timeout — "ask" mode only; "no_prompt" never reaches this
// controller, the relay marks it "not_required" without messaging the
// helper at all).
type ConsentResult string

const (
	ConsentGranted ConsentResult = "granted"
	ConsentDenied  ConsentResult = "denied"
	ConsentTimeout ConsentResult = "timeout"
)

// ConsentCountdown is the pure state machine behind the consent dialog: "no
// answer means refused". The
// Windows backend wires Grant/Deny to the walk dialog's Yes/No buttons (or
// the countdown reaching zero); the non-Windows stub calls Grant
// immediately. Either way Wait is what the "consent countdown logic
// (timeout → deny)" unit test exercises, with no GUI involved.
type ConsentCountdown struct {
	mu       sync.Mutex
	resolved bool
	decision chan ConsentResult
}

// NewConsentCountdown returns a countdown ready for exactly one Wait call.
func NewConsentCountdown() *ConsentCountdown {
	return &ConsentCountdown{decision: make(chan ConsentResult, 1)}
}

// Grant records an explicit "yes". A no-op once Wait has already returned
// (timeout or a prior Grant/Deny already won).
func (c *ConsentCountdown) Grant() { c.resolve(ConsentGranted) }

// Deny records an explicit "no". Same no-op-after-resolution rule as Grant.
func (c *ConsentCountdown) Deny() { c.resolve(ConsentDenied) }

func (c *ConsentCountdown) resolve(r ConsentResult) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.resolved {
		return
	}
	c.resolved = true
	c.decision <- r
}

// Wait blocks until Grant/Deny is called, ctx is cancelled, or timeout
// elapses — whichever comes first. A timeout (or ctx cancellation) with no
// prior Grant/Deny resolves to ConsentTimeout, which is
// equivalent to a deny.
func (c *ConsentCountdown) Wait(ctx context.Context, timeout time.Duration) ConsentResult {
	t := time.NewTimer(timeout)
	defer t.Stop()
	select {
	case r := <-c.decision:
		return r
	case <-t.C:
		c.resolve(ConsentTimeout) // lock out a late Grant/Deny race
		return ConsentTimeout
	case <-ctx.Done():
		c.resolve(ConsentTimeout)
		return ConsentTimeout
	}
}
