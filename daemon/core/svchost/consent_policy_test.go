// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import (
	"errors"
	"strings"
	"testing"

	"github.com/abt-nz/it-support/daemon/brand"
)

// The registry value RequireConsent: only a missing key or value and a DWORD 0 are off (fail closed).
func TestConsentFromRaw(t *testing.T) {
	dword := func(b ...byte) rawPolicy { return rawPolicy{exists: true, typ: regDWORD, data: b} }
	of := func(typ uint32, b ...byte) rawPolicy { return rawPolicy{exists: true, typ: typ, data: b} }
	denied := errors.New("access is denied")
	cases := []struct {
		name string
		v    rawPolicy
		err  error
		want bool
		note string // a part of the note, for the log
	}{
		{"no key or value", rawPolicy{}, nil, false, "not set"},
		{"DWORD 0", dword(0, 0, 0, 0), nil, false, "0"},
		{"DWORD 1", dword(1, 0, 0, 0), nil, true, "1"},
		{"DWORD 2", dword(2, 0, 0, 0), nil, true, "2"},
		{"DWORD with only the high byte set", dword(0, 0, 0, 1), nil, true, ""},
		{"DWORD all ones", dword(0xff, 0xff, 0xff, 0xff), nil, true, ""},
		{"DWORD without data", dword(), nil, true, ""},
		{"DWORD of 3 bytes", dword(0, 0, 0), nil, true, ""},
		{"DWORD of 8 bytes", dword(0, 0, 0, 0, 0, 0, 0, 0), nil, true, ""},
		{"REG_NONE", of(0), nil, true, ""},
		{"REG_SZ 0", of(1, '0', 0, 0, 0), nil, true, ""},
		{"REG_BINARY 0", of(3, 0, 0, 0, 0), nil, true, ""},
		{"REG_DWORD_BIG_ENDIAN 0", of(5, 0, 0, 0, 0), nil, true, ""},
		{"REG_QWORD 0", of(11, 0, 0, 0, 0, 0, 0, 0, 0), nil, true, ""},
		{"read error", rawPolicy{}, denied, true, "access is denied"},
		{"read error with a zero value", dword(0, 0, 0, 0), denied, true, "access is denied"},
	}
	for _, c := range cases {
		got, note := consentFromRaw(c.v, c.err)
		if got != c.want {
			t.Errorf("%s: required = %v, want %v (note %q)", c.name, got, c.want, note)
		}
		if note == "" || !strings.Contains(note, c.note) {
			t.Errorf("%s: note = %q, want it to hold %q", c.name, note, c.note)
		}
	}
}

func TestConsentPolicyPath(t *testing.T) {
	if got, want := consentPolicyPath(), `HKLM\SOFTWARE\Policies\it-support\IT Support\RequireConsent`; got != want {
		t.Fatalf("path = %q, want %q", got, want)
	}
	old := brand.RegistryProduct
	brand.RegistryProduct = "Support"
	defer func() { brand.RegistryProduct = old }()
	if got, want := consentPolicyPath(), `HKLM\SOFTWARE\Policies\it-support\Support\RequireConsent`; got != want {
		t.Fatalf("path = %q, want %q", got, want)
	}
}
