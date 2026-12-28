// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import "slices"

// FeatureScreenErrors is the hello feature of "the PC says why it sends no screen image" (PROTOCOL.md): the daemon
// sends screen_error {session_id, code, step, errno} while a failure lasts. Every build lists it (it is in
// DefaultFeatures); the welcome does not echo it.
const FeatureScreenErrors = "screen_errors"

// ScreenErrorSteps is the whole vocabulary of screen_error: the codes, each with its steps. It is the relay's table
// (server/tests/vectors/screen_errors_v1.json holds the shared copy). Nothing else goes on the wire: no free text,
// only one of these pairs and the Windows error number (0 = not given).
var ScreenErrorSteps = map[string][]string{
	"monitors": {"enum", "none", "missing", "empty"},
	"desktop":  {"open", "attach"},
	"capture":  {"get_dc", "create_dc", "create_bitmap", "select_bitmap", "bitblt", "get_dibits", "other"},
	"encode":   {"jpeg"},
}

// ValidScreenError reports whether code and step are a pair of ScreenErrorSteps.
func ValidScreenError(code, step string) bool { return slices.Contains(ScreenErrorSteps[code], step) }
