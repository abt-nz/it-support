// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package brand holds every name the daemon shows to people or registers with
// Windows: the service, the install directory, the state directory, the helper
// window titles, the environment variable prefix and the exe name.
//
// The values are package variables so that a rebranded build overrides them at
// link time, without touching the source (see https://abt.nz/it-support/en/docs/branding/ and build.sh):
//
//	go build -ldflags "-X github.com/abt-nz/it-support/daemon/brand.ServiceName=MySupport ..."
//
// The defaults are the neutral it-support brand. Wire-protocol strings (the
// proof-of-possession prefix, the quick-support trailer magic) are NOT brand
// values: they are fixed by PROTOCOL.md and never change with the brand.
package brand

import (
	"os"
	"strings"
)

var (
	// ProductName is the short identifier: pipe and socket names, log prefixes,
	// the flag set name, the winres internal name.
	ProductName = "it-support"
	// DisplayName is the human name: the service display name, window titles,
	// the MSI product name, the install folder.
	DisplayName = "IT Support"
	// ServiceName is the Windows service name registered with the SCM.
	ServiceName = "ItSupport"
	// Manufacturer is the company name in the MSI, the registry and the exe
	// version resource.
	Manufacturer = "it-support"
	// StateDirName is the directory below %ProgramData% (state dir of the service).
	StateDirName = "it-support"
	// EnvPrefix prefixes the daemon's foreground environment variables:
	// <prefix>ENROLL_URL, <prefix>INSTALL_KEY, <prefix>STATE_DIR, <prefix>LANG, ...
	EnvPrefix = "IT_SUPPORT_"
	// ExeName is the installed executable's file name.
	ExeName = "it-support.exe"
	// RegistryProduct is the registry subkey below SOFTWARE\<Manufacturer> that the MSI writes the enrollment
	// values to. Empty (the default) means DisplayName. A fleet that is already installed keeps the subkey its
	// exes read (https://abt.nz/it-support/en/docs/branding/): it is independent of DisplayName so that the two can differ.
	RegistryProduct = ""
)

// EnvName is the full environment variable name for a suffix such as "STATE_DIR".
func EnvName(suffix string) string { return EnvPrefix + suffix }

// Getenv reads the branded environment variable <EnvPrefix><suffix>.
func Getenv(suffix string) string { return os.Getenv(EnvName(suffix)) }

// ExeStem is ExeName without its ".exe" extension.
func ExeStem() string { return strings.TrimSuffix(ExeName, ".exe") }

// PipePrefix is the prefix of the per-session pipe (Windows) / socket (dev builds)
// name; the session id follows it.
func PipePrefix() string { return ProductName + "-" }

// RegistryKey is the HKLM subkey the MSI writes the enrollment values to:
// SOFTWARE\<Manufacturer>\<RegistryProduct, or DisplayName when that is empty>.
// installer/support.wxs builds the same path from the same names (-D RegistryProduct).
func RegistryKey() string { return `SOFTWARE\` + Manufacturer + `\` + RegistrySubkey() }

// PolicyKey is the HKLM subkey of the PC administrator's policy values (RequireConsent):
// SOFTWARE\Policies\<Manufacturer>\<RegistrySubkey>. Nothing of ours writes it.
func PolicyKey() string { return `SOFTWARE\Policies\` + Manufacturer + `\` + RegistrySubkey() }

// RegistrySubkey is the effective subkey below the manufacturer: RegistryProduct, else DisplayName.
func RegistrySubkey() string {
	if RegistryProduct != "" {
		return RegistryProduct
	}
	return DisplayName
}
