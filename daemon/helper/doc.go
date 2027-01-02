// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package helper implements the helper process of the support daemon (contract:
// PROTOCOL.md).
//
// The service launches the helper in the active console session as
// `<exe> --helper --pipe <name>` and talks to it over a named pipe using
// the frame protocol of PROTOCOL.md §E. The helper is the pipe CLIENT; the
// service owns the pipe SERVER.
//
// On Windows the helper drives GDI screen capture, SendInput, the clipboard,
// a consent dialog and an always-on-top indicator (lxn/walk + lxn/win). On
// every other GOOS it runs a synthetic stub (synthetic frames, auto-consent,
// in-memory clipboard) so the rest of the stack can be exercised on Linux
// (a headless dev host).
//
// The dialog and the indicator of the installed service's helper are shown by
// a process of their own, which the helper starts and asks over pipes
// (winhost.go is the helper's end, winserve.go the other one). A helper run
// inside the service's own process (quick support) shows them itself.
//
// Platform split:
//   - dial_windows.go / dial_other.go: connect to the pipe as a client.
//   - backend_windows.go / backend_other.go: the Backend implementation.
//   - winproc_windows.go / winproc_other.go: the start of the window process
//     and its entry.
//   - everything else in this package is platform-independent and unit-tested
//     without a Windows host: protocol framing, the SCREEN_TILE/CHUNK binary
//     headers (§B), the 64x64 tile diff, the DOM-code→VK keymap, the
//     multi-monitor/DPI absolute-coordinate mapping and the consent countdown
//     state machine.
package helper
