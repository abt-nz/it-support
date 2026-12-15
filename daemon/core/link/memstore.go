// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"strings"
	"sync"
)

// MemoryStore is the StateStore of a quick-support exe (core/quick): an ephemeral device key and the
// enrollment result live in memory only. Nothing is ever written to disk or the registry, so after the
// process exits nothing of this PC's identity remains.
type MemoryStore struct {
	mu   sync.Mutex
	priv ed25519.PrivateKey
	st   *enrollState
	key  string
}

var _ StateStore = (*MemoryStore)(nil)

// NewMemoryStore returns a store with a fresh ed25519 key.
func NewMemoryStore() (*MemoryStore, error) {
	_, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return nil, fmt.Errorf("link: generate device key: %w", err)
	}
	return &MemoryStore{priv: priv}, nil
}

func (m *MemoryStore) loadOrCreateDeviceKey() (ed25519.PrivateKey, bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.priv, false, nil
}

func (m *MemoryStore) installKey() string {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.key
}

func (m *MemoryStore) putInstallKey(key string) (bool, error) {
	key = strings.TrimSpace(key)
	m.mu.Lock()
	defer m.mu.Unlock()
	if key == "" || key == m.key {
		return false, nil
	}
	m.key = key
	return true, nil
}

func (m *MemoryStore) loadState() (*enrollState, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.st == nil {
		var b [16]byte
		if _, err := rand.Read(b[:]); err != nil {
			return nil, fmt.Errorf("link: machine id: %w", err)
		}
		m.st = &enrollState{MachineID: "m_" + hex.EncodeToString(b[:])}
	}
	cp := *m.st
	return &cp, nil
}

func (m *MemoryStore) saveState(st *enrollState) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	cp := *st
	m.st = &cp
	return nil
}
