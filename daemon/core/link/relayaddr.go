// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"errors"
	"fmt"
	"net"
	"net/url"
	"strings"
)

// ErrRelayAddress: the tunnel address does not fit the enroll URL (or this process's rule for plain ws://).
var ErrRelayAddress = errors.New("link: relay address refused")

// checkScheme is the scheme rule of this process: TLS always passes; plain passes with AllowInsecure; to a loopback host it
// passes in a manual run and in quick mode, but not in the installed service.
func (l *Link) checkScheme(raw, secure, plain string) error {
	if err := checkURL(raw, secure, plain, l.cfg.AllowInsecure); err != nil {
		return err
	}
	if u, err := url.Parse(strings.TrimSpace(raw)); err != nil || l.cfg.Installed && !l.cfg.AllowInsecure && u.Scheme != secure {
		return fmt.Errorf("%s:// refused in the installed service (TLS required)", plain)
	}
	return nil
}

// checkRelay applies the scheme rule to the tunnel address and, in the installed service, requires the host of the enroll
// URL. The port may differ.
func (l *Link) checkRelay(wsURL, enrollURL string) error {
	if err := l.checkScheme(wsURL, "wss", "ws"); err != nil {
		return fmt.Errorf("%w: %v", ErrRelayAddress, err)
	}
	if l.cfg.Installed && !sameHost(wsURL, enrollURL) {
		return fmt.Errorf("%w: the tunnel address %q is not on the host of the enroll URL %q", ErrRelayAddress, hostOf(wsURL), hostOf(enrollURL))
	}
	return nil
}

func sameHost(a, b string) bool {
	ha, hb := hostOf(a), hostOf(b)
	if ha == "" || hb == "" {
		return false
	}
	if ia, ib := net.ParseIP(ha), net.ParseIP(hb); ia != nil && ib != nil {
		return ia.Equal(ib)
	}
	return ha == hb
}

// hostOf is the host of a URL without port, user and trailing dot, in lower case; "" when there is none.
func hostOf(raw string) string {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil {
		return ""
	}
	return strings.TrimSuffix(strings.ToLower(u.Hostname()), ".")
}
