// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// Why an update on trial was rolled back, as the relay knows it.
const (
	ReasonStateDirUntrusted = "state_dir_untrusted"
	ReasonStateDirUnchecked = "state_dir_unchecked"
)

const (
	updateReportTries   = 3
	updateReportTimeout = 5 * time.Second
	updateReportPause   = 2 * time.Second
)

// UpdateReport is the body of POST <EnrollUrl>/dist/update-report. It is unsigned: the relay treats it as a claim.
type UpdateReport struct {
	Hostname string `json:"hostname"`
	Version  string `json:"version"`
	Reason   string `json:"reason"`
}

// SendUpdateReport posts r to the relay. It is best effort: a transport error or a 5xx answer is tried again, within
// the time limit of ctx; any other answer, 4xx included, ends it. The address must be https; http passes with allowInsecure only, a loopback host included. A redirect is not
// followed and the body of the answer is not read. client may be nil.
func SendUpdateReport(ctx context.Context, client *http.Client, enrollURL string, r UpdateReport, allowInsecure bool) error {
	base := strings.TrimRight(strings.TrimSpace(enrollURL), "/")
	if base == "" {
		return ErrNoEnrollURL
	}
	u, err := url.Parse(base)
	if err != nil || u.Host == "" || u.Scheme != "https" && !(allowInsecure && u.Scheme == "http") {
		return fmt.Errorf("link: update report: enroll URL %q refused (TLS required)", base)
	}
	body, err := json.Marshal(r)
	if err != nil {
		return err
	}
	var c http.Client
	if client != nil {
		c = *client // a copy: the redirect rule below is this request's own
	} else {
		c.Transport = &http.Transport{Proxy: http.ProxyFromEnvironment, TLSClientConfig: &tls.Config{MinVersion: tls.VersionTLS12}}
	}
	c.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	post := func() error {
		ctx, cancel := context.WithTimeout(ctx, updateReportTimeout)
		defer cancel()
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, base+"/dist/update-report", bytes.NewReader(body))
		if err != nil {
			return err
		}
		req.Header.Set("Content-Type", "application/json")
		resp, err := c.Do(req)
		if err != nil {
			return err
		}
		_ = resp.Body.Close()
		if resp.StatusCode >= http.StatusInternalServerError {
			return fmt.Errorf("the relay answered %d", resp.StatusCode)
		}
		return nil
	}
	for try := 1; ; try++ {
		err := post()
		if err == nil {
			return nil
		}
		if try == updateReportTries || ctx.Err() != nil {
			return fmt.Errorf("link: update report: %w", err)
		}
		select {
		case <-ctx.Done():
			return fmt.Errorf("link: update report: %w", ctx.Err())
		case <-time.After(updateReportPause):
		}
	}
}
