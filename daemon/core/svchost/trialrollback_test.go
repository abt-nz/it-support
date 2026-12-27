// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"testing"
	"time"
)

// trialRun records the steps of a TrialRollback in their order.
type trialRun struct {
	steps []string
	texts []string
}

func (r *trialRun) rollback(rollbackErr error, report func(context.Context) error) *TrialRollback {
	t := &TrialRollback{
		Text:     "event text",
		Rollback: func() error { r.steps = append(r.steps, "rollback"); return rollbackErr },
		Event: func(id uint32, text string) {
			r.steps = append(r.steps, fmt.Sprintf("event %d", id))
			r.texts = append(r.texts, text)
		},
	}
	if report != nil {
		t.Report = func(ctx context.Context) error { r.steps = append(r.steps, "report"); return report(ctx) }
	}
	return t
}

func TestTrialRollbackOrder(t *testing.T) {
	if EventUpdateRolledBack != 3 {
		t.Errorf("event id %d, want 3", EventUpdateRolledBack)
	}
	r := &trialRun{}
	err := r.rollback(nil, func(ctx context.Context) error {
		if d, ok := ctx.Deadline(); !ok || time.Until(d) > 20*time.Second {
			t.Errorf("the report has no 20 s limit: %v %v", d, ok)
		}
		return nil
	}).Run(context.Background())
	if !errors.Is(err, ErrRestart) {
		t.Fatalf("err %v, want ErrRestart", err)
	}
	if want := []string{"rollback", "event 3", "report"}; !slices.Equal(r.steps, want) {
		t.Errorf("steps %v, want %v", r.steps, want)
	}
	if !slices.Equal(r.texts, []string{"event text"}) {
		t.Errorf("texts %q", r.texts)
	}
}

func TestTrialRollbackWithoutReport(t *testing.T) {
	r := &trialRun{}
	if err := r.rollback(nil, nil).Run(context.Background()); !errors.Is(err, ErrRestart) {
		t.Fatalf("err %v, want ErrRestart", err)
	}
	if want := []string{"rollback", "event 3"}; !slices.Equal(r.steps, want) {
		t.Errorf("steps %v", r.steps)
	}
}

func TestTrialRollbackReportFailureDoesNotBlock(t *testing.T) {
	for _, reportErr := range []error{errors.New("no route"), context.DeadlineExceeded} {
		r := &trialRun{}
		err := r.rollback(nil, func(context.Context) error { return reportErr }).Run(context.Background())
		if !errors.Is(err, ErrRestart) {
			t.Errorf("report %v: err %v, want ErrRestart", reportErr, err)
		}
		if want := []string{"rollback", "event 3", "report"}; !slices.Equal(r.steps, want) {
			t.Errorf("report %v: steps %v", reportErr, r.steps)
		}
	}
}

func TestTrialRollbackStoppedContextReturns(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	r := &trialRun{}
	done := make(chan error, 1)
	run := r.rollback(nil, func(ctx context.Context) error {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(10 * time.Second):
			return errors.New("the stop did not reach the report")
		}
	})
	go func() { done <- run.Run(ctx) }()
	select {
	case err := <-done:
		if !errors.Is(err, ErrRestart) {
			t.Errorf("err %v, want ErrRestart", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("Run did not return")
	}
	if len(r.steps) == 0 || r.steps[0] != "rollback" {
		t.Errorf("steps %v, want the rollback although the service stops", r.steps)
	}
}

func TestTrialRollbackFailed(t *testing.T) {
	failed := errors.New("the file is in use")
	r := &trialRun{}
	err := r.rollback(failed, func(context.Context) error { return nil }).Run(context.Background())
	if !errors.Is(err, failed) || errors.Is(err, ErrRestart) {
		t.Fatalf("err %v, want the error of the rollback", err)
	}
	if want := []string{"rollback", "event 2"}; !slices.Equal(r.steps, want) {
		t.Fatalf("steps %v, want %v", r.steps, want)
	}
	if !strings.Contains(r.texts[0], failed.Error()) {
		t.Errorf("text %q lacks the error", r.texts[0])
	}
}
