// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

// Enrollment errors. ErrBadKey and ErrRevoked wait for the install key to change; ErrPCExists waits for an
// operator (see its comment).
var (
	ErrNoEnrollURL  = errors.New("link: no enroll URL (MSI registry EnrollUrl is empty)")
	ErrNoInstallKey = errors.New("link: no install key to enroll with")
	ErrBadKey       = errors.New("link: relay refused the install key (bad_key)")
	// Quick mode (core/quick): the one-time ticket was refused, spent or expired; the relay does not do
	// quick enrollment; the quick run is over (the relay revoked this PC, or it must not enroll twice).
	ErrBadTicket        = errors.New("link: relay refused the quick ticket (bad_ticket)")
	ErrQuickUnsupported = errors.New("link: the relay did not confirm a quick enrollment")
	ErrQuickEnded       = errors.New("link: the quick run is over")
	ErrRevoked          = errors.New("link: this PC was removed by the operator (revoked)")
	// ErrPCExists is 409 pc_exists: the relay already holds this machine_id with ANOTHER device key (the
	// sealed key could not be opened here, or the state dir was cloned onto another PC). Re-enrolling cannot
	// succeed until the operator removes the PC (support_pc_remove) and rotates the install key, and the
	// PC then gets the new key by an MSI reinstall.
	ErrPCExists = errors.New("link: the relay already has this PC with another device key (pc_exists)")
)

// RateLimitedError is a 429 from /enroll.
type RateLimitedError struct{ RetryAfter time.Duration }

func (e *RateLimitedError) Error() string {
	return fmt.Sprintf("link: enroll rate limited, retry after %s", e.RetryAfter)
}

type enrollRequest struct {
	InstallKey    string `json:"install_key"`
	MachineID     string `json:"machine_id"`
	Hostname      string `json:"hostname"`
	OS            OSInfo `json:"os"`
	DaemonPubkey  string `json:"daemon_pubkey"`
	DaemonVersion string `json:"daemon_version"`
}

// quickEnrollRequest is POST /enroll of a quick-support exe: the one-time ticket in place of the install
// key, and no machine_id (the relay derives the PC row from the ticket).
type quickEnrollRequest struct {
	QuickTicket   string `json:"quick_ticket"`
	Hostname      string `json:"hostname"`
	OS            OSInfo `json:"os"`
	DaemonPubkey  string `json:"daemon_pubkey"`
	DaemonVersion string `json:"daemon_version"`
}

type enrollResponse struct {
	PCID       string          `json:"pc_id"`
	ProjectNum json.RawMessage `json:"project_num"`
	WSURL      string          `json:"ws_url"`
	HeartbeatS int             `json:"heartbeat_s"`
	Error      string          `json:"error"`
	Quick      bool            `json:"quick"`
}

// enrollEndpoint is <EnrollUrl>/enroll: EnrollUrl is the relay base WITHOUT /enroll (contract choice A).
func enrollEndpoint(base string) string {
	return strings.TrimRight(strings.TrimSpace(base), "/") + "/enroll"
}

// projectNumString accepts the relay's project_num as a JSON string or number.
func projectNumString(raw json.RawMessage) string {
	var s string
	if json.Unmarshal(raw, &s) == nil {
		return s
	}
	var n json.Number
	if json.Unmarshal(raw, &n) == nil {
		return n.String()
	}
	return ""
}

// postEnroll runs POST <base>/enroll (§C) and validates the answer.
func postEnroll(ctx context.Context, client *http.Client, base string, req enrollRequest, allowInsecure bool) (*enrollState, error) {
	if strings.TrimSpace(base) == "" {
		return nil, ErrNoEnrollURL
	}
	if err := checkURL(base, "https", "http", allowInsecure); err != nil {
		return nil, fmt.Errorf("link: enroll URL: %w", err)
	}
	if req.InstallKey == "" {
		return nil, ErrNoInstallKey
	}
	body, err := json.Marshal(req)
	if err != nil {
		return nil, err
	}
	return doEnroll(ctx, client, base, body, allowInsecure, false)
}

// postQuickEnroll runs the quick variant of POST <base>/enroll: the same answer shape plus quick:true,
// which must be present (a relay that ignores quick_ticket would answer 403 anyway).
func postQuickEnroll(ctx context.Context, client *http.Client, base string, req quickEnrollRequest, allowInsecure bool) (*enrollState, error) {
	if strings.TrimSpace(base) == "" {
		return nil, ErrNoEnrollURL
	}
	if err := checkURL(base, "https", "http", allowInsecure); err != nil {
		return nil, fmt.Errorf("link: enroll URL: %w", err)
	}
	if req.QuickTicket == "" {
		return nil, ErrBadTicket
	}
	body, err := json.Marshal(req)
	if err != nil {
		return nil, err
	}
	return doEnroll(ctx, client, base, body, allowInsecure, true)
}

// ValidateEnrollURL reports whether base is an acceptable relay base for enrollment (https, or http to a
// loopback host / when allowInsecure).
func ValidateEnrollURL(base string, allowInsecure bool) error {
	return checkURL(base, "https", "http", allowInsecure)
}

// doEnroll posts body to <base>/enroll and validates the answer. quick selects the quick error mapping
// (a 403 is a bad ticket) and requires quick:true in the answer.
func doEnroll(ctx context.Context, client *http.Client, base string, body []byte, allowInsecure, quick bool) (*enrollState, error) {
	hreq, err := http.NewRequestWithContext(ctx, http.MethodPost, enrollEndpoint(base), bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	hreq.Header.Set("Content-Type", "application/json")
	resp, err := client.Do(hreq)
	if err != nil {
		return nil, fmt.Errorf("link: enroll: %w", err)
	}
	defer resp.Body.Close()
	var r enrollResponse
	_ = json.NewDecoder(io.LimitReader(resp.Body, 64<<10)).Decode(&r)
	switch {
	case resp.StatusCode == http.StatusTooManyRequests:
		ra := time.Minute
		v := resp.Header.Get("Retry-After")
		s, err := strconv.Atoi(v)
		// Digits too big for int still ask for a long wait: Atoi then returns the largest int.
		tooBig := errors.Is(err, strconv.ErrRange) && strings.Trim(strings.TrimPrefix(v, "+"), "0123456789") == ""
		if (err == nil || tooBig) && s > 0 {
			ra = time.Duration(min(s, int(maxRetryAfter/time.Second))) * time.Second
		}
		return nil, &RateLimitedError{RetryAfter: ra}
	case resp.StatusCode == http.StatusForbidden && r.Error == "revoked":
		return nil, ErrRevoked
	case resp.StatusCode == http.StatusForbidden && quick:
		return nil, ErrBadTicket
	case resp.StatusCode == http.StatusForbidden:
		return nil, ErrBadKey
	case resp.StatusCode == http.StatusConflict:
		return nil, ErrPCExists
	case resp.StatusCode != http.StatusOK:
		return nil, fmt.Errorf("link: enroll: HTTP %d %s", resp.StatusCode, r.Error)
	}
	if quick && !r.Quick {
		return nil, ErrQuickUnsupported
	}
	st := &enrollState{
		PCID:       r.PCID,
		ProjectNum: projectNumString(r.ProjectNum),
		WSURL:      r.WSURL,
		HeartbeatS: r.HeartbeatS,
	}
	if !ValidPCID(st.PCID) {
		return nil, fmt.Errorf("link: enroll: bad pc_id %q", st.PCID)
	}
	if st.ProjectNum == "" {
		return nil, errors.New("link: enroll: no project_num")
	}
	if err := checkURL(st.WSURL, "wss", "ws", allowInsecure); err != nil {
		return nil, fmt.Errorf("%w: %w", errAnswerWSURL, err)
	}
	return st, nil
}

// errAnswerWSURL: the tunnel address of the enroll answer failed the scheme rule.
var errAnswerWSURL = errors.New("link: enroll: ws_url")

// checkURL accepts the secure scheme always and the plain one only for a loopback host or when the
// caller opted in (dev/test). The tunnel carries exec as SYSTEM: a relay that is not authenticated by
// TLS could be anybody, so plain ws/http to a real host is refused (fail closed).
func checkURL(raw, secure, plain string, allowInsecure bool) error {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil || u.Host == "" {
		return fmt.Errorf("bad URL %q", raw)
	}
	switch u.Scheme {
	case secure:
		return nil
	case plain:
		if allowInsecure || isLoopback(u.Hostname()) {
			return nil
		}
		return fmt.Errorf("%s:// refused for %q (TLS required)", plain, u.Host)
	}
	return fmt.Errorf("unsupported scheme %q", u.Scheme)
}

func isLoopback(host string) bool {
	if host == "localhost" {
		return true
	}
	ip := net.ParseIP(host)
	return ip != nil && ip.IsLoopback()
}
