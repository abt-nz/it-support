// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package ops

import (
	"strings"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

// jobBasicAccounting mirrors JOBOBJECT_BASIC_ACCOUNTING_INFORMATION (x/sys does not declare it).
type jobBasicAccounting struct {
	TotalUserTime             int64 // 100 ns units
	TotalKernelTime           int64
	ThisPeriodTotalUserTime   int64
	ThisPeriodTotalKernelTime int64
	TotalPageFaultCount       uint32
	TotalProcesses            uint32
	ActiveProcesses           uint32
	TotalTerminatedProcesses  uint32
}

// jobBasicAndIo mirrors JOBOBJECT_BASIC_AND_IO_ACCOUNTING_INFORMATION.
type jobBasicAndIo struct {
	Basic jobBasicAccounting
	IO    windows.IO_COUNTERS
}

const maxJobPIDs = 256

var procQueryInformationJobObject = windows.NewLazySystemDLL("kernel32.dll").NewProc("QueryInformationJobObject")

// jobStats samples the whole job (every process the command started, finished ones included in the totals) with
// QueryInformationJobObject: user+kernel time, read+write+other transfer bytes, and the live process ids. No per-process
// walk is needed for the totals.
func jobStats(job windows.Handle) (Stats, error) {
	var acct jobBasicAndIo
	var n uint32
	// Not windows.QueryInformationJobObject: it takes the buffer as uintptr without //go:uintptrescapes, so a stack
	// move during the call would leave Windows writing to the old address. LazyProc.Call keeps the buffers in place.
	if r, _, err := procQueryInformationJobObject.Call(uintptr(job),
		uintptr(windows.JobObjectBasicAndIoAccountingInformation), uintptr(unsafe.Pointer(&acct)),
		unsafe.Sizeof(acct), uintptr(unsafe.Pointer(&n))); r == 0 {
		return Stats{}, err
	}
	st := Stats{
		CPU:     time.Duration(acct.Basic.TotalUserTime+acct.Basic.TotalKernelTime) * 100 * time.Nanosecond,
		IOBytes: acct.IO.ReadTransferCount + acct.IO.WriteTransferCount + acct.IO.OtherTransferCount,
	}
	// JOBOBJECT_BASIC_PROCESS_ID_LIST: two DWORD counts (assigned, in the list), then ULONG_PTR ids at offset 8 on
	// both 32- and 64-bit Windows. The buffer is uint64-aligned.
	buf := make([]uint64, 1+maxJobPIDs)
	if r, _, _ := procQueryInformationJobObject.Call(uintptr(job), uintptr(windows.JobObjectBasicProcessIdList),
		uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)*8), uintptr(unsafe.Pointer(&n))); r == 0 {
		return st, nil // totals are enough to judge idleness; the probe then has no pids and finds nothing
	}
	count := int((*[2]uint32)(unsafe.Pointer(&buf[0]))[1])
	if count > maxJobPIDs {
		count = maxJobPIDs
	}
	ids := unsafe.Slice((*uintptr)(unsafe.Add(unsafe.Pointer(&buf[0]), 8)), count)
	for _, id := range ids {
		st.PIDs = append(st.PIDs, int(id))
	}
	return st, nil
}

// ProcessTree describes the processes of a job for the stall report: parent, image path (no command line: it may hold
// secrets), session and CPU time. A pid that can no longer be opened is reported alive=false.
func ProcessTree(pids []int) []ProcInfo {
	snap, err := windows.CreateToolhelp32Snapshot(windows.TH32CS_SNAPPROCESS, 0)
	parents := map[int]int{}
	names := map[int]string{}
	if err == nil {
		defer windows.CloseHandle(snap)
		var e windows.ProcessEntry32
		e.Size = uint32(unsafe.Sizeof(e))
		for ok := windows.Process32First(snap, &e); ok == nil; ok = windows.Process32Next(snap, &e) {
			parents[int(e.ProcessID)] = int(e.ParentProcessID)
			names[int(e.ProcessID)] = windows.UTF16ToString(e.ExeFile[:])
		}
	}
	out := make([]ProcInfo, 0, len(pids))
	for _, pid := range pids {
		pi := ProcInfo{PID: pid, PPID: parents[pid], Image: names[pid], SessionID: -1}
		var sid uint32
		if windows.ProcessIdToSessionId(uint32(pid), &sid) == nil {
			pi.SessionID = int(sid)
		}
		if h, err := windows.OpenProcess(windows.PROCESS_QUERY_LIMITED_INFORMATION, false, uint32(pid)); err == nil {
			var code uint32
			if windows.GetExitCodeProcess(h, &code) == nil {
				pi.Alive = code == 259 // STILL_ACTIVE
			}
			buf := make([]uint16, windows.MAX_PATH*2)
			size := uint32(len(buf))
			if windows.QueryFullProcessImageName(h, 0, &buf[0], &size) == nil {
				pi.Image = windows.UTF16ToString(buf[:size])
			}
			var c, x, k, u windows.Filetime
			if windows.GetProcessTimes(h, &c, &x, &k, &u) == nil {
				pi.CPUMs = cpuMsFromFiletimes(k.HighDateTime, k.LowDateTime, u.HighDateTime, u.LowDateTime)
			}
			_ = windows.CloseHandle(h)
		}
		pi.Image = capImage(pi.Image)
		out = append(out, pi)
	}
	return out
}

func capImage(s string) string {
	if len(s) == 0 {
		return s
	}
	if strings.ContainsAny(s, "\x00") {
		s = s[:strings.IndexByte(s, 0)]
	}
	if r := []rune(s); len(r) > 260 {
		s = string(r[:260])
	}
	return s
}
