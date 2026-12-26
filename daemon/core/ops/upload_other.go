// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package ops

import (
	"os"
	"path/filepath"
)

// diskUpload is the upload of the development builds: the process's own rights, by path.
type diskUpload struct {
	f         *os.File
	tmp, dest string
	over      bool
}

func openUpload(req PutRequest) (uploadFile, error) {
	if req.Path == "" {
		return nil, errf("unsupported", "this PC has no default folder; give a destination folder")
	}
	dest := filepath.Clean(req.Path)
	if st, err := os.Stat(dest); err == nil {
		if st.IsDir() {
			return nil, errf("is_a_directory", "destination is a folder")
		}
		if !req.Overwrite {
			return nil, errf("exists", "file exists")
		}
	}
	tmp := filepath.Join(filepath.Dir(dest), partName(filepath.Base(dest)))
	f, err := os.OpenFile(tmp, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return nil, mapFSErr(err)
	}
	return &diskUpload{f: f, tmp: tmp, dest: dest, over: req.Overwrite}, nil
}

func (u *diskUpload) Write(p []byte) (int, error) { return u.f.Write(p) }
func (u *diskUpload) Sync() error                 { return u.f.Sync() }

func (u *diskUpload) Commit() (string, error) {
	err := u.f.Close()
	if err == nil && !u.over {
		if _, lerr := os.Lstat(u.dest); lerr == nil {
			err = errf("exists", "file exists")
		}
	}
	if err == nil {
		err = os.Rename(u.tmp, u.dest)
	}
	if err != nil {
		_ = os.Remove(u.tmp)
		return "", mapFSErr(err)
	}
	return u.dest, nil
}

func (u *diskUpload) Abort() {
	_ = u.f.Close()
	_ = os.Remove(u.tmp)
}
