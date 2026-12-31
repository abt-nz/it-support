// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

// The rules of the queue guard: which remote input our own window thread takes. All platforms; the hooks that
// apply them are Windows'.

// The dwExtraInfo of every event the helper sends. Constants, so that one of our processes also knows what another
// one sent. Not a secret: any program can set a value. Below 0x80000000 (no sign extension through LPARAM) and not
// the touch / pen signature 0xFF5157xx.
const (
	markRemote = 0x49545301 // input of an AI agent, or of a viewer the relay did not mark
	markViewer = 0x49545302 // input marked viewer
)

// markOf reads the dwExtraInfo of an input message: remote says the helper sent it, viewer that it is a viewer's.
func markOf(v uintptr) (viewer, remote bool) {
	return v == markViewer, v == markRemote || v == markViewer
}

// guardState is what the window thread knows when a remote mouse message reaches it.
type guardState struct {
	prompt bool // a consent prompt is up
	held   bool // a move, resize or menu loop of the thread runs
	drag   bool // that loop was begun by a viewer
}

type guardKind int

const (
	guardOther    guardKind = iota // any message that is none of the below, a double click included
	guardMove                      // a pointer move
	guardLeftDown                  // a press of the left button
	guardLeftUp                    // its release
)

type guardEvent struct {
	viewer  bool
	kind    guardKind
	caption bool // on the title bar of a window that a viewer may drag
}

// guardMouse says whether a remote mouse message is taken, and what guardState.drag is after it. The first rule
// that applies wins. Remote key messages are always dropped, so they have no rules here.
func guardMouse(s guardState, e guardEvent) (pass, drag bool) {
	switch {
	case s.prompt:
		return false, s.drag
	case s.drag: // a viewer's: its moves and its release, which ends it
		if !e.viewer || (e.kind != guardMove && e.kind != guardLeftUp) {
			return false, true
		}
		return true, e.kind != guardLeftUp
	case s.held: // the person's
		return false, false
	case e.kind == guardMove:
		return true, false
	case e.viewer && e.kind == guardLeftDown && e.caption:
		return true, true
	}
	return false, false
}
