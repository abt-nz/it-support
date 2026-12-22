// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package svchost

import (
	"errors"

	"github.com/abt-nz/it-support/daemon/brand"
	"github.com/abt-nz/it-support/daemon/core/session"
	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
)

// platformConsentPolicy is the PC's policy as the registry holds it now.
func platformConsentPolicy() *session.ConsentPolicy {
	return &session.ConsentPolicy{
		Source: consentPolicyPath(),
		Read:   func() (bool, string) { return consentFromRaw(readConsentRaw()) },
	}
}

// readConsentRaw reads the value from the 64-bit view. A missing key or value is not an error.
func readConsentRaw() (rawPolicy, error) {
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, brand.PolicyKey(), registry.QUERY_VALUE|registry.WOW64_64KEY)
	if err != nil {
		return rawPolicy{}, unlessMissing(err)
	}
	defer k.Close()
	buf := make([]byte, 64)
	n, typ, err := k.GetValue(consentValueName, buf)
	switch {
	case errors.Is(err, registry.ErrShortBuffer):
		return rawPolicy{exists: true, typ: typ}, nil // too long to be a DWORD
	case err != nil:
		return rawPolicy{}, unlessMissing(err)
	}
	return rawPolicy{exists: true, typ: typ, data: buf[:n]}, nil
}

// unlessMissing drops the errors that mean "does not exist".
func unlessMissing(err error) error {
	if errors.Is(err, windows.ERROR_FILE_NOT_FOUND) || errors.Is(err, windows.ERROR_PATH_NOT_FOUND) {
		return nil
	}
	return err
}
