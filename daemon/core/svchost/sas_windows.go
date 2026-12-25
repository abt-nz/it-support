// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package svchost

import (
	"errors"
	"fmt"

	"github.com/abt-nz/it-support/daemon/brand"
	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
)

// Ctrl+Alt+Del (the secure attention sequence) cannot be typed with SendInput: Winlogon filters it. A SERVICE may
// ask for it with sas.dll SendSAS(FALSE), provided the policy below allows services to (1) or both services and
// applications (3). The helper is no service, so the call is made here, by the service process, and reaches the
// console session only.
const (
	sasPolicyKey   = `SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System`
	sasRecordValue = "SASPolicyBefore" // REG_SZ in the product's own key, brand.RegistryKey()
)

// readSASPolicy returns the policy value; ok is false when it is not set.
func readSASPolicy() (v uint32, ok bool) {
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, sasPolicyKey, registry.QUERY_VALUE|registry.WOW64_64KEY)
	if err != nil {
		return 0, false
	}
	defer k.Close()
	n, _, err := k.GetIntegerValue(sasPolicyValue)
	if err != nil {
		return 0, false
	}
	return uint32(n), true
}

// registrySASStore is the sasStore of the service: the 64-bit view of HKLM for the policy and for the record.
type registrySASStore struct{}

func (registrySASStore) Policy() (uint32, bool, error) {
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, sasPolicyKey, registry.QUERY_VALUE|registry.WOW64_64KEY)
	if errors.Is(err, registry.ErrNotExist) {
		return 0, false, nil
	}
	if err != nil {
		return 0, false, err
	}
	defer k.Close()
	// The type first: GetIntegerValue would take a QWORD, and fails otherwise on a long value of another type.
	_, typ, err := k.GetValue(sasPolicyValue, nil)
	if errors.Is(err, registry.ErrNotExist) {
		return 0, false, nil
	}
	if err != nil {
		return 0, false, err
	}
	if typ != registry.DWORD {
		return 0, false, errSASPolicyType
	}
	n, _, err := k.GetIntegerValue(sasPolicyValue)
	if err != nil {
		return 0, false, err
	}
	return uint32(n), true, nil
}

func (registrySASStore) SetPolicy(v uint32) error {
	k, _, err := registry.CreateKey(registry.LOCAL_MACHINE, sasPolicyKey, registry.SET_VALUE|registry.WOW64_64KEY)
	if err != nil {
		return err
	}
	defer k.Close()
	return k.SetDWordValue(sasPolicyValue, v)
}

func (registrySASStore) DeletePolicy() error { return deleteHKLMValue(sasPolicyKey, sasPolicyValue) }

func (registrySASStore) Record() (sasRecord, bool, error) {
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, brand.RegistryKey(), registry.QUERY_VALUE|registry.WOW64_64KEY)
	if errors.Is(err, registry.ErrNotExist) {
		return sasRecord{}, false, nil
	}
	if err != nil {
		return sasRecord{}, false, err
	}
	defer k.Close()
	s, typ, err := k.GetStringValue(sasRecordValue)
	if errors.Is(err, registry.ErrNotExist) {
		return sasRecord{}, false, nil
	}
	if errors.Is(err, registry.ErrUnexpectedType) || (err == nil && typ != registry.SZ) {
		return sasRecord{}, false, fmt.Errorf("%w: not a REG_SZ value", errSASRecordFormat)
	}
	if err != nil {
		return sasRecord{}, false, err
	}
	r, err := parseSASRecord(s)
	if err != nil {
		return sasRecord{}, false, err
	}
	return r, true, nil
}

func (registrySASStore) SetRecord(r sasRecord) error {
	k, _, err := registry.CreateKey(registry.LOCAL_MACHINE, brand.RegistryKey(), registry.SET_VALUE|registry.WOW64_64KEY)
	if err != nil {
		return err
	}
	defer k.Close()
	return k.SetStringValue(sasRecordValue, formatSASRecord(r))
}

func (registrySASStore) DeleteRecord() error {
	return deleteHKLMValue(brand.RegistryKey(), sasRecordValue)
}

// deleteHKLMValue deletes a value in the 64-bit view; an absent key or value is no error.
func deleteHKLMValue(key, value string) error {
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, key, registry.SET_VALUE|registry.WOW64_64KEY)
	if errors.Is(err, registry.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	defer k.Close()
	if err := k.DeleteValue(value); err != nil && !errors.Is(err, registry.ErrNotExist) {
		return err
	}
	return nil
}

var (
	modSas      = windows.NewLazySystemDLL("sas.dll")
	procSendSAS = modSas.NewProc("SendSAS")
)

// sendSAS is SendSAS(FALSE) from the service process. Windows gives no result: the policy is checked first, so a
// domain override is reported (`policy`) instead of a call that silently does nothing.
func sendSAS() error {
	if v, ok := readSASPolicy(); !ok || (v != 1 && v != 3) {
		if !ok {
			return fmt.Errorf("policy: %s is not set", sasPolicyValue)
		}
		return fmt.Errorf("policy: %s=%d does not allow services", sasPolicyValue, v)
	}
	if err := procSendSAS.Find(); err != nil {
		return fmt.Errorf("sas.dll SendSAS: %w", err)
	}
	procSendSAS.Call(0) // AsUser = FALSE: the call of a service
	return nil
}

// platformSAS is the hook the session manager calls for {k:"sas"}.
func platformSAS() func() error { return sendSAS }
