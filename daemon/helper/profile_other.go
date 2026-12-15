// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package helper

import "sync"

// memNames is the non-Windows profile (name, company) store: in memory (the headless build has no user hive; tests inject their own).
type memNames struct {
	mu      sync.Mutex
	name    string
	company string
	fail    bool // tests: writes fail
}

func newNameStore() nameStore { return &memNames{} }

func (m *memNames) Read() (string, string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.name, m.company
}

func (m *memNames) Write(name, company string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.fail {
		return errNameWrite
	}
	m.name, m.company = name, company
	return nil
}
