// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package svchost

import "github.com/abt-nz/it-support/daemon/core/session"

// platformConsentPolicy: the headless build has no registry and never reads a consent policy; tests inject one through
// Options.
func platformConsentPolicy() *session.ConsentPolicy { return nil }
