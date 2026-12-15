// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package svchost

import (
	"fmt"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
)

// Ctrl+Alt+Del (the secure attention sequence) cannot be typed with SendInput: Winlogon filters it. A SERVICE may
// ask for it with sas.dll SendSAS(FALSE), provided the policy below allows services to (1) or both services and
// applications (3). The helper is no service, so the call is made here, by the service process, and reaches the
// console session only.
const (
	sasPolicyKey   = `SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System`
	sasPolicyValue = "SoftwareSASGeneration"
)

// readSASPolicy returns the policy value; ok is false when it is not set.
func readSASPolicy() (v uint32, ok bool) {
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, sasPolicyKey, registry.QUERY_VALUE)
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

// ensureSASPolicy is called once when the service starts: it makes SoftwareSASGeneration allow services (1; 3 when
// applications were already allowed, 2) and logs the old value. A value of 1 or 3 stays. A domain policy may put
// the old value back at its next refresh: SendSAS then fails with `sas_failed: policy`.
func ensureSASPolicy(logf func(string, ...any)) {
	old, set := readSASPolicy()
	if set && (old == 1 || old == 3) {
		logf("svchost: %s is %d: services may send Ctrl+Alt+Del", sasPolicyValue, old)
		return
	}
	want := uint32(1)
	if set && old == 2 {
		want = 3
	}
	k, _, err := registry.CreateKey(registry.LOCAL_MACHINE, sasPolicyKey, registry.SET_VALUE)
	if err != nil {
		logf("svchost: %s: cannot open the policy key: %v", sasPolicyValue, err)
		return
	}
	defer k.Close()
	if err := k.SetDWordValue(sasPolicyValue, want); err != nil {
		logf("svchost: %s: cannot set %d: %v", sasPolicyValue, want, err)
		return
	}
	if set {
		logf("svchost: %s was %d, now %d", sasPolicyValue, old, want)
	} else {
		logf("svchost: %s was not set, now %d", sasPolicyValue, want)
	}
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
