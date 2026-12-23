// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package link

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"time"
)

// ErrStateDir: the state directory cannot be used. The service must not start.
var ErrStateDir = errors.New("link: the state directory cannot be used")

// ErrStateDirUntrusted (with ErrStateDir): the check was completed and found the directory not trusted.
var ErrStateDirUntrusted = errors.New("the state directory is not trusted")

// StateDirResult says what PrepareStateDir had to do.
type StateDirResult struct {
	MovedTo []string // the names it moved an untrusted directory to (normally none)
	Reason  string   // what was wrong with the last one
}

const (
	stateDirTries = 5
	stateDirPause = time.Second // 5 tries stay well below the 30 s the SCM waits for a service
)

// stateDirOS is the platform part of the state directory.
type stateDirOS interface {
	// create makes dir with its owner and rights in one call; fs.ErrExist when something has that name.
	create(dir string) error
	// check examines dir and everything in it and puts the rights of dir right. finding != "" is an established
	// violation (foreign owner, a right of another account to change, link); err means that it could not be told.
	check(dir string) (finding string, err error)
	// moveAside renames dir to newName in the same parent folder.
	moveAside(dir, newName string) error
	pause(d time.Duration)
}

// PrepareStateDir creates or accepts the state directory at process start. A directory that somebody else owns or may
// change, or that holds a file somebody else owns or may change, or a link, is moved aside and an empty one takes its
// place. On an error nothing in the directory may be used.
func PrepareStateDir(dir string) (StateDirResult, error) {
	return prepareStateDir(platformStateDir{}, dir, true)
}

// EnsureStateDir is PrepareStateDir for the later callers of the same process: it never moves anything.
func EnsureStateDir(dir string) error {
	_, err := prepareStateDir(platformStateDir{}, dir, false)
	return err
}

// CheckStateDirOnTrial is EnsureStateDir for an update on trial. It never moves anything, and a stored key that this
// version refuses counts as a finding, so that no new key replaces it. A key file that cannot be read is tried again
// like the directory check before the error is returned.
func CheckStateDirOnTrial(dir string) error {
	if err := EnsureStateDir(dir); err != nil {
		return err
	}
	o := platformStateDir{}
	for _, name := range []string{deviceKeyFile, installKeyFile} {
		b, err := os.ReadFile(filepath.Join(dir, name))
		for try := 1; try < stateDirTries && err != nil && !errors.Is(err, fs.ErrNotExist); try++ {
			o.pause(stateDirPause)
			b, err = os.ReadFile(filepath.Join(dir, name))
		}
		switch {
		case errors.Is(err, fs.ErrNotExist):
		case err != nil:
			return fmt.Errorf("%w: %v", ErrStateDir, err)
		case machineScopeBlob(b):
			return fmt.Errorf("%w: %w: %s is sealed for the whole machine", ErrStateDir, ErrStateDirUntrusted, name)
		}
	}
	return nil
}

func prepareStateDir(o stateDirOS, dir string, move bool) (StateDirResult, error) {
	var res StateDirResult
	dir, err := filepath.Abs(dir)
	if err != nil {
		return res, fmt.Errorf("%w: %v", ErrStateDir, err)
	}
	replaced := errors.New("it was replaced again and again")
	last, wait := replaced, false
	for try := 0; try < stateDirTries; try++ {
		if wait { // after a failure only: a moved directory is replaced at once
			o.pause(stateDirPause)
		}
		wait = false
		if err := o.create(dir); err != nil && !errors.Is(err, fs.ErrExist) {
			return res, fmt.Errorf("%w: create %q: %v", ErrStateDir, dir, err)
		}
		finding, err := o.check(dir)
		if err != nil {
			last, wait = fmt.Errorf("check %q: %w", dir, err), true
			continue
		}
		if finding == "" {
			return res, nil
		}
		if !move {
			return res, fmt.Errorf("%w: %w: %s", ErrStateDir, ErrStateDirUntrusted, finding)
		}
		var b [8]byte
		if _, err := rand.Read(b[:]); err != nil {
			return res, fmt.Errorf("%w: %v", ErrStateDir, err)
		}
		name := filepath.Base(dir) + ".untrusted-" + hex.EncodeToString(b[:])
		if err := o.moveAside(dir, name); err != nil {
			last, wait = fmt.Errorf("%s; move it aside: %w", finding, err), true
			continue
		}
		res.MovedTo, res.Reason = append(res.MovedTo, filepath.Join(filepath.Dir(dir), name)), finding
		last = replaced
	}
	return res, fmt.Errorf("%w: %v", ErrStateDir, last)
}
