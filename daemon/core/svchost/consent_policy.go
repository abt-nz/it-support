// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import (
	"encoding/binary"
	"fmt"

	"github.com/abt-nz/it-support/daemon/brand"
)

// The PC's consent requirement is one registry value set by its administrator or by Group Policy:
// HKLM\<brand.PolicyKey()>\RequireConsent, 64-bit view (PROTOCOL.md "Consent required by the PC"). The meaning of what
// is found lives here, on every platform; the Windows code only reads the raw value.

const (
	consentValueName = "RequireConsent"
	regDWORD         = 4 // REG_DWORD
)

// rawPolicy is the value as the registry gives it; exists=false: the key or the value does not exist.
type rawPolicy struct {
	exists bool
	typ    uint32
	data   []byte
}

// consentPolicyPath is the full path of the value, for the log.
func consentPolicyPath() string { return `HKLM\` + brand.PolicyKey() + `\` + consentValueName }

// consentFromRaw decides whether consent is required. Only "does not exist" and a DWORD 0 are off: any other value or
// type, and a read error, are on (fail closed).
func consentFromRaw(v rawPolicy, err error) (required bool, note string) {
	switch {
	case err != nil:
		return true, "read error: " + err.Error()
	case !v.exists:
		return false, "not set"
	case v.typ != regDWORD:
		return true, fmt.Sprintf("type %d, not REG_DWORD", v.typ)
	case len(v.data) != 4:
		return true, "malformed REG_DWORD"
	}
	n := binary.LittleEndian.Uint32(v.data)
	return n != 0, fmt.Sprintf("REG_DWORD %d", n)
}
