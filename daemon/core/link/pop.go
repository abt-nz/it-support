// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"crypto/ed25519"
	"encoding/base64"
	"regexp"
)

// PoPPrefix is the domain-separation prefix of the support handshake transcript. It differs from the
// other products that use the same scheme with their own prefix, so a proof for one product never verifies for the other.
const PoPPrefix = "abt-support-pop-v1:"

// pcIDRe mirrors the relay's PC_ID_RE (pop.py).
var pcIDRe = regexp.MustCompile(`^pc_[a-z2-7]{26}$`)

// PoPMessage builds the signed bytes of §A `proof`:
//
//	"abt-support-pop-v1:" || nonce || utf8(pc_id) || 0x0A || utf8(project_num)
//
// Byte-for-byte mirror of the relay's pop.pop_message; tests/vectors/pop_v1.json is the parity vector.
func PoPMessage(nonce []byte, pcID, projectNum string) []byte {
	msg := make([]byte, 0, len(PoPPrefix)+len(nonce)+len(pcID)+1+len(projectNum))
	msg = append(msg, PoPPrefix...)
	msg = append(msg, nonce...)
	msg = append(msg, pcID...)
	msg = append(msg, '\n')
	msg = append(msg, projectNum...)
	return msg
}

// SignPoP returns the std-base64 ed25519 signature the `proof` frame carries.
func SignPoP(priv ed25519.PrivateKey, nonce []byte, pcID, projectNum string) string {
	return base64.StdEncoding.EncodeToString(ed25519.Sign(priv, PoPMessage(nonce, pcID, projectNum)))
}

// ValidPCID reports whether s has the relay's pc_id shape.
func ValidPCID(s string) bool { return pcIDRe.MatchString(s) }
