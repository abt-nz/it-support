// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package winprobe

import "context"

// Supported is false off Windows: there is no window enumeration.
const Supported = false

// Probe is not available off Windows.
func Probe(ctx context.Context, pids []int) (Result, error) { return Result{}, ErrUnsupported }

// Capture is not available off Windows.
func Capture(ctx context.Context, pids []int) ([]ShotImage, error) { return nil, ErrUnsupported }
