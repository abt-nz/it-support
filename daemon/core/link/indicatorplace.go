// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

// FeatureIndicatorPlace is the hello feature of "the relay may ask the session indicator into another corner"
// (PROTOCOL.md "Place of the session indicator"). It is NOT in DefaultFeatures: only the installed agent (not the
// quick EXE) lists it; the welcome does not echo it.
const FeatureIndicatorPlace = "indicator_place"
