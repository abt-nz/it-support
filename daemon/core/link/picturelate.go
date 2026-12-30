// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

// FeaturePictureLate is the hello feature of "the PC says when its screen picture is late" (PROTOCOL.md): while it is,
// the daemon sends picture_late {session_id, age_ms, dropped}, and age_ms 0 once it is not any more. Every build
// lists it (it is in DefaultFeatures); the welcome does not echo it.
const FeaturePictureLate = "picture_late"
