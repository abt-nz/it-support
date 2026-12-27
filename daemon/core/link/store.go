// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
)

// On-disk state, all inside the state dir (Windows: %ProgramData%\<brand state dir> with a protected DACL for
// SYSTEM and Administrators, see PrepareStateDir). Secrets are sealed with DPAPI in the service account's scope on
// Windows; on other OS they are plain 0600 files (dev / CI only).
const (
	deviceKeyFile  = "device_ed25519.key" // sealed 32-byte ed25519 seed
	installKeyFile = "install_key.sealed" // sealed install key (re-enroll on unknown_pc)
	stateFile      = "link.json"          // enrollment result, not secret
)

// enrollState is what enrollment returns plus the stable machine_id this daemon presents.
type enrollState struct {
	MachineID  string `json:"machine_id"`
	EnrollURL  string `json:"enroll_url,omitempty"`
	PCID       string `json:"pc_id,omitempty"`
	ProjectNum string `json:"project_num,omitempty"`
	WSURL      string `json:"ws_url,omitempty"`
	HeartbeatS int    `json:"heartbeat_s,omitempty"`
}

func (s *enrollState) enrolled() bool {
	return s != nil && ValidPCID(s.PCID) && s.WSURL != ""
}

// StateStore is where a Link keeps its device key, install key and enrollment result. The service uses
// the files store below (state dir); quick mode (core/quick) uses MemoryStore, which never touches disk.
// The methods are unexported on purpose: the only implementations are the two in this package.
type StateStore interface {
	loadOrCreateDeviceKey() (priv ed25519.PrivateKey, regenerated bool, err error)
	installKey() string
	putInstallKey(key string) (changed bool, err error)
	loadState() (*enrollState, error)
	saveState(st *enrollState) error
}

// store owns the files in the state dir. Methods are safe for concurrent use.
type store struct {
	dir string
	mu  sync.Mutex
}

var _ StateStore = (*store)(nil)

func newStore(dir string) (*store, error) {
	if dir == "" {
		return nil, errors.New("link: empty state dir")
	}
	if err := EnsureStateDir(dir); err != nil {
		return nil, err
	}
	return &store{dir: dir}, nil
}

func (s *store) path(name string) string { return filepath.Join(s.dir, name) }

// writeAtomic writes via a temp file + rename so a crash never leaves a half-written file. The data is
// flushed before the rename: after a nil error the caller may remove the only other copy of it.
func writeAtomic(path string, data []byte) error {
	tmp := path + ".tmp"
	if err := writeSynced(tmp, data); err != nil {
		_ = os.Remove(tmp)
		return err
	}
	if err := renameDurable(tmp, path); err != nil {
		_ = os.Remove(tmp)
		return err
	}
	return nil
}

// writeSynced is os.WriteFile (mode 0600) with a flush to disk before the close.
func writeSynced(path string, data []byte) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o600)
	if err != nil {
		return err
	}
	_, err = f.Write(data)
	if err == nil {
		err = f.Sync()
	}
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	return err
}

// loadOrCreateDeviceKey returns the device key. regenerated is true when a sealed key existed but could
// not be opened (other machine, corruption) and a fresh one replaced it: the relay then holds a stale
// public key, so the caller must enroll again. Sealing failure is fatal: never a plaintext fallback on
// Windows.
func (s *store) loadOrCreateDeviceKey() (priv ed25519.PrivateKey, regenerated bool, err error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	p := s.path(deviceKeyFile)
	existed := false
	if sealed, rerr := os.ReadFile(p); rerr == nil {
		existed = true
		seed, oerr := unseal(sealed)
		if oerr == nil && len(seed) == ed25519.SeedSize {
			return ed25519.NewKeyFromSeed(seed), false, nil
		}
	}
	_, fresh, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return nil, false, fmt.Errorf("link: generate device key: %w", err)
	}
	sealed, err := seal(fresh.Seed())
	if err != nil {
		return nil, false, fmt.Errorf("link: seal device key: %w", err)
	}
	if err := writeAtomic(p, sealed); err != nil {
		return nil, false, fmt.Errorf("link: write device key: %w", err)
	}
	return fresh, existed, nil
}

// installKey returns the sealed install key, or "" when none is stored.
func (s *store) installKey() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	sealed, err := os.ReadFile(s.path(installKeyFile))
	if err != nil {
		return ""
	}
	raw, err := unseal(sealed)
	if err != nil {
		return ""
	}
	return string(raw)
}

// putInstallKey seals key unless the same key is already stored. changed reports a write.
func (s *store) putInstallKey(key string) (changed bool, err error) {
	key = strings.TrimSpace(key)
	if key == "" {
		return false, nil
	}
	if s.installKey() == key {
		return false, nil
	}
	sealed, err := seal([]byte(key))
	if err != nil {
		return false, fmt.Errorf("link: seal install key: %w", err)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := writeAtomic(s.path(installKeyFile), sealed); err != nil {
		return false, fmt.Errorf("link: write install key: %w", err)
	}
	return true, nil
}

// loadState reads link.json; a missing or unreadable file yields an empty state (not an error) so a
// broken file means "enroll again", never a crash loop. A machine_id is minted on first use.
func (s *store) loadState() (*enrollState, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	st := &enrollState{}
	if b, err := os.ReadFile(s.path(stateFile)); err == nil {
		if json.Unmarshal(b, st) != nil {
			st = &enrollState{}
		}
	}
	if !validMachineID(st.MachineID) {
		// The machine_id is a random id kept in the protected state dir rather than an OS identifier
		// (MachineGuid, /etc/machine-id) that any local user can read: knowing it is one of the two
		// things an enroll call needs to address an existing PC row.
		var b [16]byte
		if _, err := rand.Read(b[:]); err != nil {
			return nil, fmt.Errorf("link: machine id: %w", err)
		}
		st.MachineID = "m_" + hex.EncodeToString(b[:])
		st.PCID, st.WSURL, st.ProjectNum = "", "", ""
		if err := s.saveStateLocked(st); err != nil {
			return nil, err
		}
	}
	return st, nil
}

func validMachineID(s string) bool {
	if len(s) != 34 || !strings.HasPrefix(s, "m_") {
		return false
	}
	_, err := hex.DecodeString(s[2:])
	return err == nil
}

func (s *store) saveState(st *enrollState) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.saveStateLocked(st)
}

func (s *store) saveStateLocked(st *enrollState) error {
	b, err := json.MarshalIndent(st, "", "  ")
	if err != nil {
		return err
	}
	if err := writeAtomic(s.path(stateFile), b); err != nil {
		return fmt.Errorf("link: write %s: %w", stateFile, err)
	}
	return nil
}

func pubB64(priv ed25519.PrivateKey) string {
	return base64.StdEncoding.EncodeToString(priv.Public().(ed25519.PublicKey))
}
