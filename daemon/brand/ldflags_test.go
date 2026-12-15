// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package brand

import (
	"os/exec"
	"strings"
	"testing"
)

// A rebranded build overrides the variables with -ldflags -X and touches no source (https://abt.nz/it-support/en/docs/branding/).
func TestLdflagsOverride(t *testing.T) {
	if _, err := exec.LookPath("go"); err != nil {
		t.Skip("no go toolchain on PATH")
	}
	const pkg = "github.com/abt-nz/it-support/daemon/brand."
	flags := []string{"ProductName=acme-help", "DisplayName=Acme Help", "ServiceName=AcmeHelp", "Manufacturer=Acme", "StateDirName=Acme Help",
		"EnvPrefix=ACME_HELP_", "ExeName=acme-help.exe"}
	// one -ldflags argument: go keeps only the last of several
	args := []string{"run", "-ldflags=" + joinX(pkg, flags), "./testdata/print"}
	out, err := exec.Command("go", args...).CombinedOutput()
	if err != nil {
		t.Fatalf("go run: %v\n%s", err, out)
	}
	got := string(out)
	// no RegistryProduct: the subkey follows DisplayName
	for _, want := range []string{"ServiceName=AcmeHelp", "DisplayName=Acme Help", "EnvPrefix=ACME_HELP_", "ExeName=acme-help.exe",
		`RegistryKey=SOFTWARE\Acme\Acme Help`, "PipePrefix=acme-help-", "StateDirName=Acme Help"} {
		if !strings.Contains(got, want+"\n") {
			t.Errorf("missing %q in\n%s", want, got)
		}
	}
}

func joinX(pkg string, flags []string) string {
	var parts []string
	for _, f := range flags {
		parts = append(parts, "-X '"+pkg+f+"'")
	}
	return strings.Join(parts, " ")
}

// A fleet whose installed exes read SOFTWARE\<Manufacturer>\<other than DisplayName> sets RegistryProduct.
func TestLdflagsRegistryProduct(t *testing.T) {
	if _, err := exec.LookPath("go"); err != nil {
		t.Skip("no go toolchain on PATH")
	}
	const pkg = "github.com/abt-nz/it-support/daemon/brand."
	flags := []string{"DisplayName=Acme Help", "Manufacturer=Acme", "RegistryProduct=Help"}
	out, err := exec.Command("go", "run", "-ldflags="+joinX(pkg, flags), "./testdata/print").CombinedOutput()
	if err != nil {
		t.Fatalf("go run: %v\n%s", err, out)
	}
	for _, want := range []string{"RegistryProduct=Help", `RegistryKey=SOFTWARE\Acme\Help`, "DisplayName=Acme Help"} {
		if !strings.Contains(string(out), want+"\n") {
			t.Errorf("missing %q in\n%s", want, out)
		}
	}
}
