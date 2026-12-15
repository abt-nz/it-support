// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package crashlog

import "runtime/debug"

func resetCrashOutput() { _ = debug.SetCrashOutput(nil, debug.CrashOptions{}) }
