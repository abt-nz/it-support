// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import (
	"context"
	"fmt"
	"os"
	"time"

	"github.com/abt-nz/it-support/daemon/core/session"
)

const trialReportTimeout = 20 * time.Second

// TrialRollback is the whole run of a service whose update on trial cannot use the state directory. It is a Runner and
// writes nothing to that directory.
type TrialRollback struct {
	Text     string                          // event text
	Rollback func() error                    // update.RollbackTrial
	Report   func(ctx context.Context) error // nil: none
	Event    func(id uint32, text string)    // ReportEvent
}

// Run rolls back, writes the event and reports to the relay, in this order: a stop or a crash during the report changes
// nothing. It returns ErrRestart, or the error of the rollback.
func (t *TrialRollback) Run(ctx context.Context) error {
	if err := t.Rollback(); err != nil {
		t.Event(EventStateDirFailed, fmt.Sprintf("The update could not be rolled back: %v. The state directory is not used. "+
			"The service tries again at its next start.", err))
		return err
	}
	t.Event(EventUpdateRolledBack, t.Text)
	if t.Report != nil {
		rctx, cancel := context.WithTimeout(ctx, trialReportTimeout)
		defer cancel()
		if err := t.Report(rctx); err != nil {
			fmt.Fprintln(os.Stderr, "The rollback was not reported to the relay:", err)
		}
	}
	return ErrRestart
}

// SessionEvent does nothing: there is no session.
func (t *TrialRollback) SessionEvent(session.OSEvent, uint32) {}
