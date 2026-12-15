// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package update

import (
	"os"
	"testing"
)

// Driven by server/tests/test_step7_spec.py: a manifest signed by tools/sign_manifest.py with a key made by
// `it-support keys init` must verify with the daemon's verifier. Skipped when run on its own.
func TestCrossSignedManifest(t *testing.T) {
	pub := os.Getenv("ITSUP_XSIG_PUB")
	if pub == "" {
		t.Skip("driven by the Python test")
	}
	manifest, err := os.ReadFile(os.Getenv("ITSUP_XSIG_MANIFEST"))
	if err != nil {
		t.Fatal(err)
	}
	sig, err := os.ReadFile(os.Getenv("ITSUP_XSIG_SIG"))
	if err != nil {
		t.Fatal(err)
	}
	keys := ParsePublicKeys(pub, "")
	if len(keys) != 1 {
		t.Fatalf("public key not parsed: %q", pub)
	}
	if err := VerifyManifest(manifest, sig, keys); err != nil {
		t.Fatalf("valid signature rejected: %v", err)
	}
	other := ParsePublicKeys(os.Getenv("ITSUP_XSIG_OTHER_PUB"), "")
	if len(other) != 1 {
		t.Fatal("other key not parsed")
	}
	if err := VerifyManifest(manifest, sig, other); err == nil {
		t.Fatal("signature verified under a different key")
	}
	if err := VerifyManifest(manifest, nil, keys); err == nil {
		t.Fatal("unsigned manifest verified")
	}
	if err := VerifyManifest(append([]byte{}, append(manifest, ' ')...), sig, keys); err == nil {
		t.Fatal("tampered manifest verified")
	}
}
