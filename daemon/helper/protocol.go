// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"

	"github.com/abt-nz/it-support/daemon/core/winprobe"
)

// Frame kinds, per PROTOCOL.md §E: "Payload byte0 0x00 means JSON follows. A
// payload starting with 0x01 or 0x02 is a §B frame."
const (
	frameKindJSON  byte = 0x00
	frameKindTile  byte = 0x01 // §B SCREEN_TILE, forwarded as-is
	frameKindChunk byte = 0x02 // §B CHUNK, forwarded as-is
	maxFrameBytes       = 8 << 20
)

// Envelope is the JSON shape every §E text message uses: a "t" discriminator
// plus free-form fields. PROTOCOL.md does not spell out the envelope's own
// field name (only each message's field set); "t" mirrors §A's own
// convention (`{"t":<type>,...}`) — a design choice, not a §E quote.
type Envelope struct {
	T string `json:"t"`
}

// ReadFrame reads one length-prefixed frame (u32 big-endian length + payload)
// and classifies it. For a JSON frame, payload is the JSON bytes (the 0x00
// marker byte is stripped). For a binary frame (tile or chunk), payload is
// the whole §B frame, marker byte included, since the §B frame already
// starts with its own type byte.
func ReadFrame(r io.Reader) (kind byte, payload []byte, err error) {
	return readFrameMax(r, maxFrameBytes)
}

// frameError is a frame that breaks the rules of a channel, as against an error of its reader.
type frameError string

func (e frameError) Error() string { return string(e) }

// readFrameMax is ReadFrame with a limit of its own. The body of a frame over the limit is not read.
func readFrameMax(r io.Reader, limit int) (kind byte, payload []byte, err error) {
	var lenBuf [4]byte
	if _, err = io.ReadFull(r, lenBuf[:]); err != nil {
		return 0, nil, err
	}
	n := binary.BigEndian.Uint32(lenBuf[:])
	if n == 0 {
		return 0, nil, frameError("helper: empty frame")
	}
	if int64(n) > int64(limit) {
		return 0, nil, frameError(fmt.Sprintf("helper: frame too large: %d bytes", n))
	}
	buf := make([]byte, n)
	if _, err = io.ReadFull(r, buf); err != nil {
		return 0, nil, err
	}
	switch buf[0] {
	case frameKindJSON:
		return frameKindJSON, buf[1:], nil
	case frameKindTile, frameKindChunk:
		return buf[0], buf, nil
	default:
		return 0, nil, frameError(fmt.Sprintf("helper: unknown frame marker 0x%02x", buf[0]))
	}
}

// WriteJSON marshals v and writes it as a JSON frame (0x00 marker).
func WriteJSON(w io.Writer, v interface{}) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	payload := make([]byte, 1+len(b))
	payload[0] = frameKindJSON
	copy(payload[1:], b)
	return writeFrame(w, payload)
}

// WriteBinary writes a complete §B frame (SCREEN_TILE or CHUNK, built by
// EncodeScreenTile/EncodeChunk) as-is, length-prefixed.
func WriteBinary(w io.Writer, frame []byte) error {
	if len(frame) == 0 || (frame[0] != frameKindTile && frame[0] != frameKindChunk) {
		return fmt.Errorf("helper: WriteBinary: not a §B frame")
	}
	return writeFrame(w, frame)
}

func writeFrame(w io.Writer, payload []byte) error {
	if len(payload) > maxFrameBytes {
		return fmt.Errorf("helper: outgoing frame too large: %d bytes", len(payload))
	}
	var lenBuf [4]byte
	binary.BigEndian.PutUint32(lenBuf[:], uint32(len(payload)))
	if _, err := w.Write(lenBuf[:]); err != nil {
		return err
	}
	_, err := w.Write(payload)
	return err
}

// ---- §E message bodies (S→H) ----

type ConsentRequestMsg struct {
	T        string `json:"t"` // "consent_request"
	Operator string `json:"operator"`
	Mode     string `json:"mode"` // "ask" | "no_prompt"
	Kind     string `json:"kind"` // "manual" | "ai"
	Purpose  string `json:"purpose"`
	TimeoutS int    `json:"timeout_s"`
	// Join marks a request from one more operator to the session that is already running; Connected names who is
	// connected now. Both absent: the session's first consent prompt.
	Join      bool     `json:"join,omitempty"`
	Connected []string `json:"connected,omitempty"`
}

// IndicatorOperator is one connected operator named by the indicator.
type IndicatorOperator struct {
	Name string `json:"name"`
	Kind string `json:"kind"` // "manual" | "ai"
}

type IndicatorShowMsg struct {
	T        string `json:"t"` // "indicator_show"
	Operator string `json:"operator"`
	Kind     string `json:"kind"`
	// Operators is every connected operator (up to 3), the first one is Operator/Kind. A service that predates
	// several operators sends only Operator/Kind.
	Operators []IndicatorOperator `json:"operators,omitempty"`
	// AIActions keeps rows in the window for what the AI agent does (`indicator_actions`). Set only when the
	// relay agreed the feature and an AI operator is connected; absent, the window has no rows.
	AIActions bool `json:"ai_actions,omitempty"`
}

// List is the operators the indicator must name: Operators, or the single Operator/Kind of an older service.
func (m IndicatorShowMsg) List() []IndicatorOperator {
	if len(m.Operators) > 0 {
		return m.Operators
	}
	return []IndicatorOperator{{Name: m.Operator, Kind: m.Kind}}
}

// IndicatorActionsMsg is what the AI agent does and did, for the indicator's rows: the whole state, never a
// difference. It is not answered. Names are set only when the rows have to say whose AI it is.
type IndicatorActionsMsg struct {
	T       string          `json:"t"`                 // "indicator_actions"
	Running *RunningActions `json:"running,omitempty"` // absent: no command runs
	Past    []PastAction    `json:"past"`              // newest first
}

// RunningActions are the commands that run now. Shell and RunAs are set only with Count 1; Note is the agent's
// own words about the newest one.
type RunningActions struct {
	Count   int      `json:"count"`
	Who     []string `json:"who,omitempty"`
	Shell   string   `json:"shell,omitempty"`  // "powershell" | "cmd"
	RunAs   string   `json:"run_as,omitempty"` // "system" | "user"
	Note    string   `json:"note,omitempty"`
	NoteWho string   `json:"note_who,omitempty"`
}

// PastAction is one line of what was done: Code names the action (texts_actions.go), At is when it started
// (unix seconds), Count how many equal ones it stands for.
type PastAction struct {
	Code  string `json:"code"`
	At    int64  `json:"at"`
	Count int    `json:"count"`
	Who   string `json:"who,omitempty"`
	File  string `json:"file,omitempty"`
	Shell string `json:"shell,omitempty"`
	RunAs string `json:"run_as,omitempty"`
}

type IndicatorHideMsg struct {
	T string `json:"t"` // "indicator_hide"
}

// IndicatorPlaceMsg asks for the indicator in another corner, on behalf of an AI agent.
type IndicatorPlaceMsg struct {
	T       string `json:"t"` // "indicator_place"
	Req     string `json:"req"`
	Corner  string `json:"corner"`
	WaitS   int    `json:"wait_s,omitempty"` // seconds left of the session's limit on moves
	Expires int64  `json:"expires"`          // unix ms; never carried out later
}

type StreamStartMsg struct {
	T       string `json:"t"` // "stream_start"
	Monitor int    `json:"monitor"`
	FPSMax  int    `json:"fps_max"`
	Quality int    `json:"quality"`
	// Keyframe false (with a stream already running on the same monitor) changes fps/quality in place, without
	// restarting from a keyframe. Absent or true: restart (the first frame is a keyframe).
	Keyframe *bool `json:"keyframe,omitempty"`
	// Paced: capture the next frame only after `frame_left` for the one before. A service that does not send it gets a
	// stream that runs free.
	Paced bool `json:"paced,omitempty"`
}

// FrameLeftMsg: the frame whose last tile carried seq (the helper's own) has left the PC, and those before it.
type FrameLeftMsg struct {
	T   string `json:"t"` // "frame_left"
	Seq uint32 `json:"seq"`
}

type StreamStopMsg struct {
	T string `json:"t"` // "stream_stop"
}

type InputMsg struct {
	T  string       `json:"t"` // "input"
	Ev []InputEvent `json:"ev"`
	// Viewer marks input of the web viewer; absent, it is an AI agent's or unknown.
	Viewer bool `json:"viewer,omitempty"`
}

type ScreenshotMsg struct {
	T          string `json:"t"` // "screenshot"
	Monitor    int    `json:"monitor"`
	TransferID string `json:"transfer_id"` // uuid string form
}

// ProbeWindowsMsg asks which windows the given processes own on the user's desktops (stall report of a background
// job). Req is echoed in the answer.
type ProbeWindowsMsg struct {
	T    string `json:"t"` // "probe_windows"
	Req  string `json:"req"`
	PIDs []int  `json:"pids"`
}

// ProbeShotMsg asks for a PNG of one monitor, like `screenshot` (same CHUNK path), tagged with the probe's Req.
type ProbeShotMsg struct {
	T          string `json:"t"` // "probe_shot"
	Req        string `json:"req"`
	Monitor    int    `json:"monitor"`
	TransferID string `json:"transfer_id"`
}

// ClipGetMsg asks for the clipboard text. Answered once, by clip with the same Req.
type ClipGetMsg struct {
	T   string `json:"t"` // "clip_get"
	Req string `json:"req"`
}

// ClipSetMsg replaces the clipboard text. Answered once, by clip_set_result with the same Req.
type ClipSetMsg struct {
	T    string `json:"t"` // "clip_set"
	Req  string `json:"req"`
	Text string `json:"text"`
}

// PasteMsg asks for a text to be entered with ctrl+v through the clipboard (paste.go). Answered once, by
// paste_result.
type PasteMsg struct {
	T       string `json:"t"` // "paste"
	Req     string `json:"req"`
	Text    string `json:"text"`
	Expires int64  `json:"expires"` // unix ms; ctrl+v is never sent after it
}

// ---- §E message bodies (H→S) ----

type HelloMsg struct {
	T         string    `json:"t"` // "hello"
	Pid       int       `json:"pid"`
	SessionID string    `json:"session_id"`
	Desktop   string    `json:"desktop"` // "default" | "winlogon"
	Monitors  []Monitor `json:"monitors"`
}

// DesktopMsg is H→S `desktop`: the input desktop the helper follows changed (hello.desktop is the first value).
// Additive: a service that does not know it ignores it.
type DesktopMsg struct {
	T       string `json:"t"`       // "desktop"
	Desktop string `json:"desktop"` // "default" | "winlogon"
}

// ScreenErrorMsg is H→S `screen_error`: the stream has made no frame for some seconds, and why (a pair of
// link.ScreenErrorSteps, the Windows error number, 0 = not given). Additive: a service that does not know it
// ignores it. Errno is deliberately NOT omitempty: 0 must reach the wire.
type ScreenErrorMsg struct {
	T     string `json:"t"` // "screen_error"
	Code  string `json:"code"`
	Step  string `json:"step"`
	Errno uint32 `json:"errno"`
}

type ConsentResultMsg struct {
	T      string `json:"t"`      // "consent_result"
	Result string `json:"result"` // "granted" | "denied" | "timeout"
}

// IndicatorStateMsg is the H→S answer to every `indicator_show` (README
// "Service ↔ helper additions to §E"; the service's confirmIndicator waits
// for it). Shown is deliberately NOT omitempty: `shown:false` must reach the
// wire, and the service treats a missing or false value as "not shown".
type IndicatorStateMsg struct {
	T     string `json:"t"` // "indicator_state"
	Shown bool   `json:"shown"`
	Error string `json:"error,omitempty"`
}

// IndicatorPlaceResultMsg answers indicator_place: every request gets one. Reason is set only with "refused".
type IndicatorPlaceResultMsg struct {
	T      string `json:"t"` // "indicator_place_result"
	Req    string `json:"req"`
	Result string `json:"result"` // "moved" | "unchanged" | "refused" | "busy"
	Reason string `json:"reason,omitempty"`
}

// ProbeWindowsResultMsg answers probe_windows. Monitors are the indexes of the monitors that hold a visible window (what a
// picture should cover). Error is set when the windows could not be looked at.
type ProbeWindowsResultMsg struct {
	T        string             `json:"t"` // "probe_windows_result"
	Req      string             `json:"req"`
	Windows  []winprobe.Window  `json:"windows"`
	Desktops []winprobe.Desktop `json:"desktops"`
	Monitors []int              `json:"monitors"`
	Error    string             `json:"error,omitempty"`
}

// InputRefusedMsg is H→S `input_refused`: remote input on the helper's own windows that was dropped. Window and By
// are link.InputRefusedWindows and link.InputRefusedBy. Additive: a service that does not know it ignores it.
type InputRefusedMsg struct {
	T      string `json:"t"` // "input_refused"
	Window string `json:"window"`
	By     string `json:"by"`
	Count  int    `json:"count"`
}

// InputFailedMsg is H→S `input_failed`: remote input that Windows did not take. Kind is one of link.InputFailedKinds,
// By one of link.InputRefusedBy. All fields are always sent, zeros too. Additive: a service that does not know it
// ignores it.
type InputFailedMsg struct {
	T     string `json:"t"` // "input_failed"
	Kind  string `json:"kind"`
	By    string `json:"by"`
	Count int    `json:"count"`
	Errno uint32 `json:"errno"`
}

type AbortMsg struct {
	T string `json:"t"` // "abort"
}

// PasteResultMsg answers paste. No Error: the program with the focus was given the text, or, with Reader, the text was
// handed over to a reader that could not be told: it may not be in the field. Error is one of
// link.PasteErrors, or "unsupported". Clipboard is one of link.PasteClipboard and is set exactly when the clipboard
// was changed. Asked ("other" | "unknown") says that somebody who is not, or may not be, that program asked for the
// text and was refused; it is for the PC's log only. Reader is link.PasteReaderUnverified or empty, and is set only
// without Error.
type PasteResultMsg struct {
	T         string `json:"t"` // "paste_result"
	Req       string `json:"req"`
	Error     string `json:"error,omitempty"`
	Clipboard string `json:"clipboard,omitempty"`
	Asked     string `json:"asked,omitempty"`
	Reader    string `json:"reader,omitempty"`

	ClipboardRetry string `json:"clipboard_retry,omitempty"` // link.PasteRetryPending: not_restored, but the helper goes on trying
	TextLeft       bool   `json:"text_left,omitempty"`       // with ClipboardRetry, for the PC's log only
}

// PasteRestoreMsg is the later result of a restore that went on after its paste_result (ClipboardRetry). Once for each.
type PasteRestoreMsg struct {
	T        string `json:"t"` // "paste_restore"
	Req      string `json:"req"`
	Result   string `json:"result"` // one of link.PasteRestoreResults
	TextLeft bool   `json:"text_left,omitempty"`
}

// ClipSetResultMsg answers clip_set. No Error: Windows took the text. Error is link.PasteClipboardBusy (not opened,
// the content is as before), link.PasteClipboardFailed (the old text may be gone) or link.ClipNotDone.
type ClipSetResultMsg struct {
	T     string `json:"t"` // "clip_set_result"
	Req   string `json:"req"`
	Error string `json:"error,omitempty"`
}

// ClipMsg answers clip_get.
type ClipMsg struct {
	T    string `json:"t"` // "clip"
	Req  string `json:"req"`
	Text string `json:"text"`
	// With Error the Text is empty. It is "too_large" when the clipboard text is over MaxClipBytes, "busy" while a
	// paste has the clipboard and while the restore of an earlier paste waits and the clipboard is still closed, else
	// link.PasteClipboardBusy, link.PasteClipboardFailed or link.ClipNotDone.
	Error string `json:"error,omitempty"`
}

// MaxClipBytes caps clipboard text sent to the service (same as the daemon's clip limit).
const MaxClipBytes = 1 << 20

// CursorMsg is the pointer position in MONITOR-LOCAL physical pixels of the
// streamed monitor (the same space as the tiles and the viewer overlay).
// session_id is included because the relay's cursor handler keys on it.
type CursorMsg struct {
	T         string `json:"t"` // "cursor"
	SessionID string `json:"session_id,omitempty"`
	X         int    `json:"x"`
	Y         int    `json:"y"`
}

type MonitorsMsg struct {
	T    string    `json:"t"` // "monitors"
	List []Monitor `json:"list"`
}
