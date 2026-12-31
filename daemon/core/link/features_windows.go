// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package link

// "job_stall": the daemon detects stalled background jobs (a job idle for a minute that owns a visible window) and serves
// job_report / job_shot. Only Windows builds have the job accounting and the window probes, so only they advertise it.
//
// "upload_desktop": file_put without a path puts the file on the user's Desktop, which this program finds itself.
//
// "paste_text": a text is entered with ctrl+v through the clipboard, which only Windows builds do.
func init() {
	DefaultFeatures = append(DefaultFeatures, "job_stall", "upload_desktop", FeaturePasteText)
}
