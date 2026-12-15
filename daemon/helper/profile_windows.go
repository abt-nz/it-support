// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"errors"

	"golang.org/x/sys/windows/registry"

	"github.com/abt-nz/it-support/daemon/brand"
)

// regNames keeps the full name and the company in the user's OWN hive (HKCU), written by the tray host under
// the user's token: HKCU\Software\<Manufacturer>\<RegistryProduct>\SupportRequests, values FullName and
// Company (REG_SZ). The service
// never writes a user hive; it validates what the tray host reports. The value stays after an MSI uninstall.
type regNames struct{}

func newNameStore() nameStore { return regNames{} }

func nameKeyPath() string {
	return `Software\` + brand.Manufacturer + `\` + brand.RegistrySubkey() + `\SupportRequests`
}

func (regNames) Read() (string, string) {
	k, err := registry.OpenKey(registry.CURRENT_USER, nameKeyPath(), registry.QUERY_VALUE)
	if err != nil {
		return "", ""
	}
	defer k.Close()
	get := func(value string) string {
		v, _, err := k.GetStringValue(value)
		if err != nil && !errors.Is(err, registry.ErrNotExist) {
			return ""
		}
		return v
	}
	return get("FullName"), get("Company")
}

func (regNames) Write(name, company string) error {
	k, _, err := registry.CreateKey(registry.CURRENT_USER, nameKeyPath(), registry.SET_VALUE)
	if err != nil {
		return err
	}
	defer k.Close()
	if err := k.SetStringValue("FullName", name); err != nil {
		return err
	}
	return k.SetStringValue("Company", company)
}
