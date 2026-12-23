// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package svchost

import "golang.org/x/sys/windows/svc/eventlog"

// ReportEvent writes one warning or error to the Windows Application log under the service's name. The name is not
// registered as an event source (that would leave a registry key behind); Windows then shows the text after a line that the
// description of the event is missing.
func ReportEvent(id uint32, text string) {
	l, err := eventlog.Open(ServiceName)
	if err != nil {
		return
	}
	defer l.Close()
	if id == EventStateDirMoved {
		_ = l.Warning(id, text)
		return
	}
	_ = l.Error(id, text)
}
