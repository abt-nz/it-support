// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import (
	"image"
	"image/color"
	"math"
	"os"
	"sync"
	"time"
)

// stubBackend is the non-Windows helper backend: synthetic frames, auto-consent, in-memory clipboard. It exists so
// the linux headless build can run the whole §A/§E session flow on
// a host without Windows.
type stubBackend struct {
	started time.Time

	clipMu sync.Mutex
	clip   string

	abortCh chan struct{} // stub never triggers an abort locally; kept open so AbortChan() is always valid to select on
	lostCh  chan error    // the same for IndicatorLost
}

func newBackend() Backend {
	return &stubBackend{started: time.Now(), abortCh: make(chan struct{}), lostCh: make(chan error)}
}

var stubMonitor = Monitor{I: 0, X: 0, Y: 0, W: 1280, H: 720, Primary: true}

func (s *stubBackend) Hello() (int, string, []Monitor) {
	return os.Getpid(), "default", []Monitor{stubMonitor}
}

func (s *stubBackend) CurrentMonitors() ([]Monitor, error) {
	return []Monitor{stubMonitor}, nil
}

// CaptureMonitor renders a moving synthetic pattern (a sweeping vertical
// bar over a solid field) so DiffTiles actually sees changed tiles across
// calls, exercising the streaming path end to end in a dev setup.
func (s *stubBackend) CaptureMonitor(monitor int) (*image.RGBA, error) {
	m := stubMonitor
	img := image.NewRGBA(image.Rect(0, 0, m.W, m.H))
	for y := 0; y < m.H; y++ {
		for x := 0; x < m.W; x++ {
			img.SetRGBA(x, y, color.RGBA{R: 30, G: 30, B: 30, A: 255})
		}
	}
	t := time.Since(s.started).Seconds()
	barX := int(math.Mod(t*120, float64(m.W)))
	for y := 0; y < m.H; y++ {
		for dx := 0; dx < 40 && barX+dx < m.W; dx++ {
			img.SetRGBA(barX+dx, y, color.RGBA{R: 0, G: 180, B: 255, A: 255})
		}
	}
	return img, nil
}

func (s *stubBackend) SendInputEvents(evs []ResolvedInputEvent) error { return nil }

func (s *stubBackend) GetClipboardText() (string, error) {
	s.clipMu.Lock()
	defer s.clipMu.Unlock()
	return s.clip, nil
}

func (s *stubBackend) SetClipboardText(text string) error {
	s.clipMu.Lock()
	defer s.clipMu.Unlock()
	s.clip = text
	return nil
}

func (s *stubBackend) CursorPos() (int, int, error) { return 0, 0, nil }

// ShowConsentDialog auto-consents: no UI exists off Windows, and the helper's
// contract for this platform is "auto-consent", not "fail closed" — that
// choice is the helper's (the stub is for exercising the relay and the service, not for
// testing the deny path, which the unit tests on ConsentCountdown already
// cover platform-independently).
func (s *stubBackend) ShowConsentDialog(req ConsentRequestMsg, countdown *ConsentCountdown) {
	countdown.Grant()
}

func (s *stubBackend) CloseConsentDialog() <-chan struct{} {
	gone := make(chan struct{}) // there is no window to wait for
	close(gone)
	return gone
}

// ShowIndicator: there is no screen to draw on off Windows; the stub reports
// the indicator "shown" so the service's gate (runner sends indicator_state
// {shown:true} after a nil return) opens for the dev flow. Real
// failure handling is exercised through gateBackend in runner_test.go.
func (s *stubBackend) ShowIndicator(_ []IndicatorOperator) error { return nil }
func (s *stubBackend) HideIndicator()                            {}
func (s *stubBackend) AbortChan() <-chan struct{}                { return s.abortCh }
func (s *stubBackend) IndicatorLost() <-chan error               { return s.lostCh }
func (s *stubBackend) Close()                                    {}

// newQuickBackend is the quick exe's backend; the stub has no windows.
func newQuickBackend() Backend { return newBackend() }
