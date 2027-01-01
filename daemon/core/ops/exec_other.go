// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build !windows

package ops

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
)

// startProcess on non-Windows is the headless stub used by the linux build
// (integration run): both shells map to /bin/sh -c and run_as is the
// daemon's own user. It exists so the relay's exec path can be exercised end
// to end; it is not a supported client platform. The kill scope is the
// process group the command leads.
func startProcess(req ExecRequest) (process, *os.File, *os.File, error) {
	const shell = "/bin/sh"
	st := StartFailure{Program: filepath.Base(shell), RunAs: "system"}
	if req.RunAs == "user" || req.Self {
		st.RunAs = "user"
	}
	outR, outW, err := os.Pipe()
	if err != nil {
		return nil, nil, nil, startErrf(st, "stdout_pipe", err, "exec_error", err.Error())
	}
	errR, errW, err := os.Pipe()
	if err != nil {
		closeAll(outR, outW)
		return nil, nil, nil, startErrf(st, "stderr_pipe", err, "exec_error", err.Error())
	}
	c := exec.Command(shell, "-c", req.Command)
	c.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	c.Env = []string{"PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG=C.UTF-8", "TERM=dumb"}
	c.Stdout, c.Stderr = outW, errW // *os.File: handed to the child as is, no copy goroutine
	err = c.Start()
	closeAll(outW, errW) // the child holds its own copies
	if err != nil {
		closeAll(outR, errR)
		return nil, nil, nil, startErrf(st, "create", err, "exec_error", err.Error())
	}
	return &unixProc{c: c}, outR, errR, nil
}

type unixProc struct{ c *exec.Cmd }

func (p *unixProc) Wait() (int, error) {
	err := p.c.Wait()
	var ee *exec.ExitError
	if err != nil && !errors.As(err, &ee) {
		return 0, err
	}
	return p.c.ProcessState.ExitCode(), nil
}

func (p *unixProc) KillTree() { _ = syscall.Kill(-p.c.Process.Pid, syscall.SIGKILL) }

func (p *unixProc) Release() {}

func (p *unixProc) Pid() int { return p.c.Process.Pid }

func (p *unixProc) Stats() (Stats, error) { return Stats{}, ErrUnsupported }

func closeAll(fs ...*os.File) {
	for _, f := range fs {
		_ = f.Close()
	}
}
