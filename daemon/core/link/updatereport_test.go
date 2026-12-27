// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"
)

var testReport = UpdateReport{Hostname: "PC-1", Version: "2026.12.23", Reason: ReasonStateDirUntrusted}

// The relay's tests send this text.
const testReportBody = `{"hostname":"PC-1","version":"2026.12.23","reason":"state_dir_untrusted"}`

type reportTransport func(*http.Request) (*http.Response, error)

func (f reportTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

// countingClient fails every request and counts them.
func countingClient(n *int, then func()) *http.Client {
	return &http.Client{Transport: reportTransport(func(r *http.Request) (*http.Response, error) {
		*n++
		if d, ok := r.Context().Deadline(); !ok || time.Until(d) > 5*time.Second {
			return nil, errors.New("a try without its 5 s limit")
		}
		if then != nil {
			then()
		}
		return nil, errors.New("no route")
	})}
}

func TestUpdateReportReasons(t *testing.T) {
	if ReasonStateDirUntrusted != "state_dir_untrusted" || ReasonStateDirUnchecked != "state_dir_unchecked" {
		t.Errorf("reasons %q %q", ReasonStateDirUntrusted, ReasonStateDirUnchecked)
	}
}

func TestUpdateReportPathAndBody(t *testing.T) {
	var hits atomic.Int32
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		b, _ := io.ReadAll(r.Body)
		if r.Method != http.MethodPost || r.URL.Path != "/support/dist/update-report" || r.URL.RawQuery != "" {
			t.Errorf("%s %s", r.Method, r.URL)
		}
		if string(b) != testReportBody {
			t.Errorf("body %s, want %s", b, testReportBody)
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	defer srv.Close()
	for _, base := range []string{srv.URL + "/support", srv.URL + "/support/"} {
		if err := SendUpdateReport(context.Background(), srv.Client(), base, testReport, false); err != nil {
			t.Fatalf("%s: %v", base, err)
		}
	}
	if hits.Load() != 2 {
		t.Errorf("%d requests, want one for each call", hits.Load())
	}
}

// answeringRelay answers the nth request with status(n) and counts the requests.
func answeringRelay(t *testing.T, hits *atomic.Int32, status func(n int32) int) string {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := hits.Add(1)
		if b, _ := io.ReadAll(r.Body); string(b) != testReportBody {
			t.Errorf("request %d: body %s, want %s", n, b, testReportBody)
		}
		w.WriteHeader(status(n))
	}))
	t.Cleanup(srv.Close)
	return srv.URL
}

func TestUpdateReportOtherAnswerEndsIt(t *testing.T) {
	for _, status := range []int{204, 400, 404, 405, 429, 499} {
		var hits atomic.Int32
		url := answeringRelay(t, &hits, func(int32) int { return status })
		if err := SendUpdateReport(context.Background(), nil, url, testReport, true); err != nil || hits.Load() != 1 {
			t.Errorf("status %d: %d requests, err %v", status, hits.Load(), err)
		}
	}
}

func TestUpdateReportServerErrorIsTriedThreeTimes(t *testing.T) {
	for _, status := range []int{500, 503} {
		var hits atomic.Int32
		url := answeringRelay(t, &hits, func(int32) int { return status })
		if err := SendUpdateReport(context.Background(), nil, url, testReport, true); err == nil || hits.Load() != 3 {
			t.Errorf("status %d: %d requests, err %v, want 3 and an error", status, hits.Load(), err)
		}
	}
}

func TestUpdateReportServerErrorThenAccepted(t *testing.T) {
	var hits atomic.Int32
	url := answeringRelay(t, &hits, func(n int32) int {
		if n == 1 {
			return http.StatusBadGateway
		}
		return http.StatusNoContent
	})
	if err := SendUpdateReport(context.Background(), nil, url, testReport, true); err != nil || hits.Load() != 2 {
		t.Errorf("%d requests, err %v, want 2 and no error", hits.Load(), err)
	}
}

func TestUpdateReportDoesNotReadTheAnswer(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.WriteHeader(http.StatusOK)
		w.(http.Flusher).Flush()
		select { // the body never ends
		case <-r.Context().Done():
		case <-time.After(10 * time.Second):
		}
	}))
	defer srv.Close()
	start := time.Now()
	if err := SendUpdateReport(context.Background(), nil, srv.URL, testReport, true); err != nil {
		t.Fatal(err)
	}
	if took := time.Since(start); took > 3*time.Second {
		t.Errorf("waited %s for the body", took)
	}
}

func TestUpdateReportTransportErrorIsTriedThreeTimes(t *testing.T) {
	n := 0
	err := SendUpdateReport(context.Background(), countingClient(&n, nil), "https://relay.example", testReport, false)
	if err == nil || n != 3 {
		t.Fatalf("%d tries, err %v, want 3 and an error", n, err)
	}
}

func TestUpdateReportEndsWithTheContext(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	n := 0
	start := time.Now()
	err := SendUpdateReport(ctx, countingClient(&n, cancel), "https://relay.example", testReport, false)
	if err == nil || n != 1 {
		t.Fatalf("%d tries, err %v, want 1 and an error", n, err)
	}
	if took := time.Since(start); took > time.Second {
		t.Errorf("returned after %s", took)
	}
}

func TestUpdateReportRedirectIsNotFollowed(t *testing.T) {
	var first, second atomic.Int32
	mux := http.NewServeMux()
	mux.HandleFunc("/dist/update-report", func(w http.ResponseWriter, r *http.Request) {
		first.Add(1)
		http.Redirect(w, r, "/elsewhere", http.StatusTemporaryRedirect)
	})
	mux.HandleFunc("/elsewhere", func(http.ResponseWriter, *http.Request) { second.Add(1) })
	srv := httptest.NewServer(mux)
	defer srv.Close()
	own := srv.Client()
	for _, client := range []*http.Client{nil, own} {
		if err := SendUpdateReport(context.Background(), client, srv.URL, testReport, true); err != nil {
			t.Fatal(err)
		}
	}
	if first.Load() != 2 || second.Load() != 0 {
		t.Errorf("requests %d, followed %d", first.Load(), second.Load())
	}
	if own.CheckRedirect != nil {
		t.Error("the caller's client was changed")
	}
}

func TestUpdateReportRefusedAddressSendsNothing(t *testing.T) {
	var hits atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { hits.Add(1) }))
	defer srv.Close()
	for _, tc := range []struct {
		url      string
		insecure bool
	}{
		{"", false}, {"  ", true},
		{srv.URL, false}, // http, loopback included
		{"ftp://relay.example", true},
		{"relay.example", true},
	} {
		n := 0
		if err := SendUpdateReport(context.Background(), countingClient(&n, nil), tc.url, testReport, tc.insecure); err == nil || n != 0 {
			t.Errorf("%q insecure=%v: %d requests, err %v", tc.url, tc.insecure, n, err)
		}
	}
	if err := SendUpdateReport(context.Background(), nil, srv.URL, testReport, false); err == nil || hits.Load() != 0 {
		t.Errorf("http without permission: %d requests, err %v", hits.Load(), err)
	}
}
