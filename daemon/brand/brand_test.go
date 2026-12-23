// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package brand

import "testing"

func TestDefaultsAreNeutral(t *testing.T) {
	if ProductName != "it-support" || DisplayName != "IT Support" || ServiceName != "ItSupport" ||
		Manufacturer != "it-support" || StateDirName != "it-support" || EnvPrefix != "IT_SUPPORT_" || ExeName != "it-support.exe" {
		t.Fatalf("unexpected defaults: %q %q %q %q %q %q %q", ProductName, DisplayName, ServiceName, Manufacturer, StateDirName, EnvPrefix, ExeName)
	}
}

func TestDerivedNames(t *testing.T) {
	if EnvName("STATE_DIR") != "IT_SUPPORT_STATE_DIR" {
		t.Fatal(EnvName("STATE_DIR"))
	}
	if ExeStem() != "it-support" || PipePrefix() != "it-support-" {
		t.Fatal(ExeStem(), PipePrefix())
	}
	if RegistryKey() != `SOFTWARE\it-support\IT Support` {
		t.Fatal(RegistryKey())
	}
	if RegistrySubkey() != "IT Support" {
		t.Fatal(RegistrySubkey())
	}
	if PolicyKey() != `SOFTWARE\Policies\it-support\IT Support` {
		t.Fatal(PolicyKey())
	}
	t.Setenv("IT_SUPPORT_LANG", "ru")
	if Getenv("LANG") != "ru" {
		t.Fatal("Getenv")
	}
}

// RegistryProduct decouples the registry subkey from DisplayName, so a fleet keeps the key its installed exes read.
func TestRegistryProductOverridesDisplayName(t *testing.T) {
	old := RegistryProduct
	RegistryProduct = "Support"
	defer func() { RegistryProduct = old }()
	if RegistryKey() != `SOFTWARE\it-support\Support` || RegistrySubkey() != "Support" {
		t.Fatal(RegistryKey(), RegistrySubkey())
	}
	if PolicyKey() != `SOFTWARE\Policies\it-support\Support` {
		t.Fatal(PolicyKey())
	}
}
