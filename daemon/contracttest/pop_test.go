// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package contracttest

import (
	"bytes"
	"crypto/ed25519"
	"encoding/base64"
	"encoding/hex"
	"testing"

	"github.com/abt-nz/it-support/daemon/core/link"
)

// §A proof: ed25519 over "abt-support-pop-v1:" || nonce || utf8(pc_id) || 0x0A || utf8(project_num),
// against the relay's pop_v1.json vectors.

type popVectors struct {
	SeedHex   string `json:"seed_hex"`
	PubkeyB64 string `json:"pubkey_b64"`
	NonceB64  string `json:"nonce_b64"`
	Cases     []struct {
		PCID       string `json:"pc_id"`
		ProjectNum string `json:"project_num"`
		MessageHex string `json:"message_hex"`
		SigB64     string `json:"sig_b64"`
	} `json:"cases"`
}

func loadPop(t *testing.T) (popVectors, ed25519.PrivateKey, []byte) {
	var v popVectors
	loadJSON(t, repoPath(t, "server/tests/vectors/pop_v1.json"), &v)
	seed := mustHex(t, v.SeedHex)
	priv := ed25519.NewKeyFromSeed(seed)
	nonce, err := base64.StdEncoding.DecodeString(v.NonceB64)
	if err != nil {
		t.Fatal(err)
	}
	if got := base64.StdEncoding.EncodeToString(priv.Public().(ed25519.PublicKey)); got != v.PubkeyB64 {
		t.Fatalf("vector seed does not give the vector pubkey: %s", got)
	}
	return v, priv, nonce
}

func TestPoPPrefixConstant(t *testing.T) {
	if link.PoPPrefix != "abt-support-pop-v1:" {
		t.Fatalf("prefix %q", link.PoPPrefix)
	}
}

func TestPoPMessageAndSignatureMatchVectors(t *testing.T) {
	v, priv, nonce := loadPop(t)
	if len(v.Cases) < 2 {
		t.Fatal("vector file has no cases")
	}
	for _, c := range v.Cases {
		msg := link.PoPMessage(nonce, c.PCID, c.ProjectNum)
		if want := mustHex(t, c.MessageHex); !bytes.Equal(msg, want) {
			t.Errorf("%s/%s message\n got %s\nwant %s", c.PCID, c.ProjectNum, hex.EncodeToString(msg), c.MessageHex)
		}
		if got := link.SignPoP(priv, nonce, c.PCID, c.ProjectNum); got != c.SigB64 {
			t.Errorf("%s/%s signature\n got %s\nwant %s", c.PCID, c.ProjectNum, got, c.SigB64)
		}
		sig, err := base64.StdEncoding.DecodeString(c.SigB64)
		if err != nil || !ed25519.Verify(priv.Public().(ed25519.PublicKey), msg, sig) {
			t.Errorf("vector signature does not verify over our message")
		}
	}
}

func TestPoPIsBoundToEveryInput(t *testing.T) {
	_, priv, nonce := loadPop(t)
	pub := priv.Public().(ed25519.PublicKey)
	base := link.SignPoP(priv, nonce, "pc_abcdefghijklmnopqrstuvwxyz", "1901")
	verify := func(sigB64 string, n []byte, pc, project string) bool {
		sig, _ := base64.StdEncoding.DecodeString(sigB64)
		return ed25519.Verify(pub, link.PoPMessage(n, pc, project), sig)
	}
	if !verify(base, nonce, "pc_abcdefghijklmnopqrstuvwxyz", "1901") {
		t.Fatal("own signature must verify")
	}
	other := append([]byte(nil), nonce...)
	other[0] ^= 1
	if verify(base, other, "pc_abcdefghijklmnopqrstuvwxyz", "1901") {
		t.Error("signature must not verify for another nonce (replay)")
	}
	if verify(base, nonce, "pc_abcdefghijklmnopqrstuvwxyy", "1901") {
		t.Error("signature must not verify for another pc_id")
	}
	if verify(base, nonce, "pc_abcdefghijklmnopqrstuvwxyz", "1902") {
		t.Error("signature must not verify for another project (cross-project replay)")
	}
	// domain separation from another product
	ws := append([]byte("other-product-pop-v1:"), nonce...)
	ws = append(ws, []byte("pc_abcdefghijklmnopqrstuvwxyz\n1901")...)
	sig, _ := base64.StdEncoding.DecodeString(base)
	if ed25519.Verify(pub, ws, sig) {
		t.Error("a support proof must not verify as a workstation proof")
	}
}

func TestPoPSeparatorIsNewlineNotAmbiguous(t *testing.T) {
	nonce := make([]byte, 32)
	a := link.PoPMessage(nonce, "pc_x", "1901")
	b := link.PoPMessage(nonce, "pc_x1", "901")
	if bytes.Equal(a, b) {
		t.Fatal("pc_id/project boundary must be unambiguous (0x0A separator)")
	}
	if !bytes.HasSuffix(a, []byte("pc_x\n1901")) || !bytes.HasPrefix(a, []byte(link.PoPPrefix)) {
		t.Fatalf("layout: %q", a)
	}
}

func TestValidPCID(t *testing.T) {
	for _, ok := range []string{"pc_abcdefghijklmnopqrstuvwxyz", "pc_234567abcdefghijklmnopqrst"} {
		if !link.ValidPCID(ok) {
			t.Errorf("%q must be valid (pc_ + 26 base32)", ok)
		}
	}
	for _, bad := range []string{"", "pc_", "pc_short", "xx_abcdefghijklmnopqrstuvwxyz", "pc_abcdefghijklmnopqrstuvwxyz0",
		"pc_abcdefghijklmnopqrstuvwxy!", "../../etc/passwd", "pc_abcdefghijklmnopqrstuvwxyz\n"} {
		if link.ValidPCID(bad) {
			t.Errorf("%q must be invalid", bad)
		}
	}
}
