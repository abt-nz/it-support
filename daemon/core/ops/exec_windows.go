// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ops

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"syscall"
	"unsafe"

	"github.com/abt-nz/it-support/daemon/core/winusers"
	"golang.org/x/sys/windows"
)

const createNoWindow = 0x08000000

// userDesktop is where a run_as:user command lives. CreateProcessAsUser with
// no desktop would give the child the service's non-interactive window
// station, which does not exist in the user's session: programs that load
// user32 (powershell.exe among them) then fail to start (0xC0000142).
const userDesktop = `winsta0\default`

func system32(name string) string {
	root := os.Getenv("SystemRoot")
	if root == "" {
		root = `C:\Windows`
	}
	return filepath.Join(root, "System32", name)
}

// commandLine returns the shell binary (from System32 by absolute path, no
// PATH lookup) and its command line. PowerShell gets the command as
// -EncodedCommand (UTF-16LE base64) so no quoting can break it, wrapped by
// psWrap so that an error gives exit code 1 and plain-text stderr (pswrap.go;
// in Constrained Language Mode the text is made by clmout.go); cmd gets `/d /s /c "chcp 65001>nul & <command>"`.
func commandLine(req ExecRequest) (app, line string) {
	if req.Shell == "cmd" {
		return system32("cmd.exe"), `cmd.exe /d /s /c "chcp 65001>nul & ` + req.Command + `"`
	}
	app = system32(`WindowsPowerShell\v1.0\powershell.exe`)
	return app, windows.ComposeCommandLine(append([]string{app}, psArgs(req.Command)...))
}

// startProcess starts the command with CreateProcess (run_as:system) or
// CreateProcessAsUser (run_as:user) directly rather than through os/exec, for
// two things os/exec cannot do:
//
//   - run_as:user runs with the primary token of the user logged on to the
//     active console session (WTSQueryUserToken; the service holds
//     SeTcbPrivilege as LocalSystem), that user's environment block
//     (CreateEnvironmentBlock), the profile directory as working directory, and
//     StartupInfo.Desktop = winsta0\default. No user logged on -> no_user.
//   - the process is created SUSPENDED, put into a fresh kill job, and only
//     then resumed, so nothing it starts can escape the timeout or
//     session-end kill. A process that cannot be put into the job is
//     terminated before it runs a single instruction (exec_error): a command
//     that could outlive its kill is never run.
//
// Only stdin (NUL) and the two pipe write ends are inherited
// (PROC_THREAD_ATTRIBUTE_HANDLE_LIST), so concurrent commands never hold each
// other's pipes open.
func startProcess(req ExecRequest) (process, *os.File, *os.File, error) {
	app, line := commandLine(req)
	appPtr, err := windows.UTF16PtrFromString(app)
	if err != nil {
		return nil, nil, nil, errf("bad_request", "command: "+err.Error())
	}
	linePtr, err := windows.UTF16PtrFromString(line)
	if err != nil {
		return nil, nil, nil, errf("bad_request", "command contains a NUL character")
	}

	var (
		userTok windows.Token
		env     *uint16
		desktop *uint16
		dir     = system32("")
	)
	asUser := req.RunAs == "user" && !req.Self
	// What daemon.log is told when a Windows call fails the start.
	st := StartFailure{Program: filepath.Base(app), RunAs: "system"}
	if asUser || req.Self {
		st.RunAs = "user"
	}
	if !asUser {
		_ = windows.ProcessIdToSessionId(windows.GetCurrentProcessId(), &st.WinSession) // stays 0 on failure
	}
	if req.Self {
		// Quick mode: plain CreateProcess below with this process's own token. The exe already runs in the
		// user's session on the user's desktop, so the inherited desktop and environment are the user's.
		if h, err := os.UserHomeDir(); err == nil && h != "" {
			dir = h
		}
	}
	if asUser {
		sid := req.WinSession
		if sid == 0 {
			var ok bool
			if sid, ok = ActiveSessionID(); !ok {
				return nil, nil, nil, errf("no_user", "no interactive session on this PC")
			}
		}
		st.WinSession = sid
		if err := windows.WTSQueryUserToken(sid, &userTok); err != nil {
			return nil, nil, nil, startErrf(st, "token", err, "no_user", "nobody is logged on to the active session")
		}
		defer userTok.Close()
		if req.WinSession != 0 {
			// Pinned: the token must be the target's, whoever is logged on to that Windows session now.
			got, err := winusers.TokenSID(userTok)
			if err != nil {
				return nil, nil, nil, startErrf(st, "token", err, "no_user", "cannot tell who is logged on to the target session")
			}
			if err := winusers.CheckPin(req.TargetSID, got); err != nil {
				return nil, nil, nil, errf("no_user", "the target session now belongs to another user; not running")
			}
		}
		if err := windows.CreateEnvironmentBlock(&env, userTok, false); err != nil {
			return nil, nil, nil, startErrf(st, "environment", err, "exec_error", "user environment: "+err.Error())
		}
		defer windows.DestroyEnvironmentBlock(env)
		if p, err := userTok.GetUserProfileDirectory(); err == nil && p != "" {
			dir = p
		}
		desktop, _ = windows.UTF16PtrFromString(userDesktop)
	}
	dirPtr, err := windows.UTF16PtrFromString(dir)
	if err != nil {
		return nil, nil, nil, startErrf(st, "directory", nil, "exec_error", "working directory: "+err.Error()) // no Windows call: errno 0
	}

	// No KILL_ON_JOB_CLOSE: a program the command started on purpose (an
	// installer launched with Start-Process) keeps running after a normal exit.
	job, err := windows.CreateJobObject(nil, nil)
	if err != nil {
		return nil, nil, nil, startErrf(st, "kill_job", err, "exec_error", "kill job: "+err.Error())
	}
	started := false
	defer func() {
		if !started {
			_ = windows.CloseHandle(job)
		}
	}()

	sa := &windows.SecurityAttributes{InheritHandle: 1}
	sa.Length = uint32(unsafe.Sizeof(*sa))
	nulName, _ := windows.UTF16PtrFromString("NUL")
	nul, err := windows.CreateFile(nulName, windows.GENERIC_READ, windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE, sa, windows.OPEN_EXISTING, 0, 0)
	if err != nil {
		return nil, nil, nil, startErrf(st, "stdin", err, "exec_error", "stdin: "+err.Error())
	}
	defer windows.CloseHandle(nul)
	outR, outW, err := childPipe(sa)
	if err != nil {
		return nil, nil, nil, startErrf(st, "stdout_pipe", err, "exec_error", "stdout pipe: "+err.Error())
	}
	defer windows.CloseHandle(outW) // the child holds its own copy
	errR, errW, err := childPipe(sa)
	if err != nil {
		_ = windows.CloseHandle(outR)
		return nil, nil, nil, startErrf(st, "stderr_pipe", err, "exec_error", "stderr pipe: "+err.Error())
	}
	defer windows.CloseHandle(errW)
	fail := func(step string, cause error, msg string) (process, *os.File, *os.File, error) {
		_ = windows.CloseHandle(outR)
		_ = windows.CloseHandle(errR)
		return nil, nil, nil, startErrf(st, step, cause, "exec_error", msg)
	}

	attrs, err := windows.NewProcThreadAttributeList(1)
	if err != nil {
		return fail("attributes", err, "attribute list: "+err.Error())
	}
	defer attrs.Delete()
	inherit := []windows.Handle{nul, outW, errW}
	if err := attrs.Update(windows.PROC_THREAD_ATTRIBUTE_HANDLE_LIST, unsafe.Pointer(&inherit[0]), uintptr(len(inherit))*unsafe.Sizeof(inherit[0])); err != nil {
		return fail("attributes", err, "handle list: "+err.Error())
	}
	si := windows.StartupInfoEx{ProcThreadAttributeList: attrs.List()}
	si.Cb = uint32(unsafe.Sizeof(si))
	si.Desktop = desktop
	si.Flags = windows.STARTF_USESTDHANDLES
	si.StdInput, si.StdOutput, si.StdErr = nul, outW, errW
	flags := uint32(createNoWindow | windows.CREATE_NEW_PROCESS_GROUP | windows.CREATE_SUSPENDED |
		windows.CREATE_UNICODE_ENVIRONMENT | windows.EXTENDED_STARTUPINFO_PRESENT)

	var pi windows.ProcessInformation
	if asUser {
		err = windows.CreateProcessAsUser(userTok, appPtr, linePtr, nil, nil, true, flags, env, dirPtr, &si.StartupInfo, &pi)
	} else {
		err = windows.CreateProcess(appPtr, linePtr, nil, nil, true, flags, nil, dirPtr, &si.StartupInfo, &pi)
	}
	runtime.KeepAlive(inherit)
	if err != nil {
		if errors.Is(err, windows.ERROR_ACCESS_DENIED) {
			st.Image = imageCheck(app) // tells a blocked file from a blocked process creation
		}
		return fail("create", err, "start: "+err.Error())
	}
	defer windows.CloseHandle(pi.Thread)
	if err := windows.AssignProcessToJobObject(job, pi.Process); err != nil {
		_ = windows.TerminateProcess(pi.Process, 1)
		_ = windows.CloseHandle(pi.Process)
		return fail("assign", err, "could not put the command into its kill job, not run: "+err.Error())
	}
	if _, err := windows.ResumeThread(pi.Thread); err != nil {
		_ = windows.TerminateJobObject(job, 1)
		_ = windows.CloseHandle(pi.Process)
		return fail("resume", err, "resume: "+err.Error())
	}
	started = true
	return &winProc{proc: pi.Process, job: job, pid: int(pi.ProcessId)}, os.NewFile(uintptr(outR), "stdout"), os.NewFile(uintptr(errR), "stderr"), nil
}

// imageCheck opens the program file for execution and closes it at once; it runs nothing. It returns "ok" or
// "errno=N". It is done by the agent's own account, for run_as=user too, so it does not show what that user may do.
func imageCheck(path string) string {
	p, err := windows.UTF16PtrFromString(path)
	if err == nil {
		var h windows.Handle
		h, err = windows.CreateFile(p, windows.GENERIC_EXECUTE,
			windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE|windows.FILE_SHARE_DELETE, nil, windows.OPEN_EXISTING, 0, 0)
		if err == nil {
			_ = windows.CloseHandle(h)
			return "ok"
		}
	}
	var errno syscall.Errno
	errors.As(err, &errno) // stays 0 when err carries none
	return fmt.Sprintf("errno=%d", uintptr(errno))
}

// childPipe returns an anonymous pipe whose write end is inheritable and
// whose read end (the daemon's) is not.
func childPipe(sa *windows.SecurityAttributes) (r, w windows.Handle, err error) {
	if err := windows.CreatePipe(&r, &w, sa, 0); err != nil {
		return 0, 0, err
	}
	if err := windows.SetHandleInformation(r, windows.HANDLE_FLAG_INHERIT, 0); err != nil {
		_ = windows.CloseHandle(r)
		_ = windows.CloseHandle(w)
		return 0, 0, err
	}
	return r, w, nil
}

// winProc owns the process and job handles until Release (after Wait).
type winProc struct {
	proc windows.Handle
	job  windows.Handle
	pid  int
}

func (p *winProc) Wait() (int, error) {
	if _, err := windows.WaitForSingleObject(p.proc, windows.INFINITE); err != nil {
		return 0, err
	}
	var code uint32
	if err := windows.GetExitCodeProcess(p.proc, &code); err != nil {
		return 0, err
	}
	return int(code), nil
}

func (p *winProc) KillTree() {
	_ = windows.TerminateJobObject(p.job, 1)
	_ = windows.TerminateProcess(p.proc, 1)
}

func (p *winProc) Release() {
	_ = windows.CloseHandle(p.proc)
	_ = windows.CloseHandle(p.job)
}

func (p *winProc) Pid() int { return p.pid }

// Stats is the job-object sampler of the stall detector (stats_windows.go).
func (p *winProc) Stats() (Stats, error) { return jobStats(p.job) }
