// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package update is the support daemon's silent self-update.
//
// Trust model: the service runs as SYSTEM on external PCs, so a compromised relay must not equal code
// execution on every client. An update is installed ONLY when manifest.sig is a valid ed25519 signature
// over the exact manifest.json bytes by one of the two release public keys compiled into the binary
// (ReleaseKey1/ReleaseKey2). Unsigned, badly signed, or no compiled-in key: never installed. The swap
// itself is reachable only through a verified manifest (no exported way to swap arbitrary bytes).
//
// Standard update mechanics: DownloadUpdate (size + sha256
// verified staging), SwapExecutable (rename-rename with rollback), CleanupUpdateLeftovers. Added: the
// signature check, deferral while a session is active, the trial start with rollback, the 6 h timer.
package update

import (
	"crypto/ed25519"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strings"
)

// ReleaseKey1 and ReleaseKey2 are the two release public-key slots (std base64 of the raw 32 bytes), set at
// build time:
//
//	-ldflags "-X github.com/abt-nz/it-support/daemon/core/update.ReleaseKey1=<b64> -X ...update.ReleaseKey2=<b64>"
//
// Two slots let the key rotate: ship a build that trusts old+new, then sign with the new one. A slot that
// is empty or not a 32-byte key is ignored; with no valid slot, updates are disabled (fail closed).
var (
	ReleaseKey1 string
	ReleaseKey2 string
)

// Errors.
var (
	ErrNoReleaseKey = errors.New("update: no release public key compiled in; self-update disabled")
	ErrBadSignature = errors.New("update: manifest signature is missing or invalid")
	ErrBadManifest  = errors.New("update: manifest is malformed")
)

const maxArtifactBytes = 200 << 20 // sanity cap on a declared size before any disk write

var (
	fileNameRe = regexp.MustCompile(`^[A-Za-z0-9._-]{1,128}$`)
	sha256Re   = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

// ParsePublicKeys decodes base64 raw ed25519 public keys, skipping empty or invalid ones.
func ParsePublicKeys(b64 ...string) []ed25519.PublicKey {
	var out []ed25519.PublicKey
	for _, s := range b64 {
		raw, err := base64.StdEncoding.DecodeString(strings.TrimSpace(s))
		if err != nil || len(raw) != ed25519.PublicKeySize {
			continue
		}
		out = append(out, ed25519.PublicKey(raw))
	}
	return out
}

// ReleaseKeys returns the valid compiled-in release keys.
func ReleaseKeys() []ed25519.PublicKey { return ParsePublicKeys(ReleaseKey1, ReleaseKey2) }

// VerifyManifest checks that sigB64 (std base64, padded, the content of manifest.sig; surrounding
// whitespace tolerated) is a 64-byte ed25519 signature over the exact manifest bytes by ANY of keys.
func VerifyManifest(manifest, sigB64 []byte, keys []ed25519.PublicKey) error {
	if len(keys) == 0 {
		return ErrNoReleaseKey
	}
	sig, err := base64.StdEncoding.DecodeString(strings.TrimSpace(string(sigB64)))
	if err != nil || len(sig) != ed25519.SignatureSize {
		return ErrBadSignature
	}
	for _, k := range keys {
		if len(k) == ed25519.PublicKeySize && ed25519.Verify(k, manifest, sig) {
			return nil
		}
	}
	return ErrBadSignature
}

// Artifact is one manifest entry (§C).
type Artifact struct {
	OS     string `json:"os"`
	Arch   string `json:"arch"`
	File   string `json:"file"`
	SHA256 string `json:"sha256"`
	Size   int64  `json:"size"`
}

// Manifest is dist/manifest.json.
type Manifest struct {
	Version   string     `json:"version"`
	Artifacts []Artifact `json:"artifacts"`
}

// parseManifest decodes VERIFIED manifest bytes and validates every field the download path uses.
func parseManifest(raw []byte) (*Manifest, error) {
	var m Manifest
	if err := json.Unmarshal(raw, &m); err != nil {
		return nil, fmt.Errorf("%w: %v", ErrBadManifest, err)
	}
	if m.Version == "" || len(m.Version) > 128 {
		return nil, fmt.Errorf("%w: version", ErrBadManifest)
	}
	return &m, nil
}

// artifactFor returns the valid artifact for goos/goarch, or nil.
func (m *Manifest) artifactFor(goos, goarch string) (*Artifact, error) {
	for i := range m.Artifacts {
		a := m.Artifacts[i]
		if a.OS != goos || a.Arch != goarch {
			continue
		}
		if !fileNameRe.MatchString(a.File) || !sha256Re.MatchString(a.SHA256) || a.Size <= 0 || a.Size > maxArtifactBytes {
			return nil, fmt.Errorf("%w: artifact %s/%s", ErrBadManifest, goos, goarch)
		}
		return &a, nil
	}
	return nil, nil
}
