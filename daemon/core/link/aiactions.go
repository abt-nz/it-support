// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

// FeatureAIActions is the hello / welcome feature of "the session indicator shows what the AI agent is doing"
// (PROTOCOL.md "AI actions"): where the welcome echoes it, the relay adds `ai_action` to the requests of an AI
// operator and the daemon words them on the PC. It is NOT in DefaultFeatures: only the installed agent (not the
// quick EXE) lists it.
const FeatureAIActions = "ai_actions"
