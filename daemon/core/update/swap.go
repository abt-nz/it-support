// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package update

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
	"time"
)

// Download staging, the executable swap and leftover cleanup (DownloadUpdate,
// SwapExecutable, CleanupUpdateLeftovers). Unexported on purpose: staging and the swap are called only from the verified
// path in updater.go, so nothing can swap bytes that did not come from a signed manifest; trial.go only puts the
// previous binary back.

const (
	swapRetries    = 5
	swapRetryDelay = 300 * time.Millisecond
)

// File names next to the running exe.
func stagedPath(exe string) string { return exe + ".new" }
func oldPath(exe string) string    { return exe + ".old" }
func badPath(exe string) string    { return exe + ".bad" }

// downloadToFile streams url into path, bounding the read at the declared size and verifying both the
// exact size and the sha256. Any mismatch is an error and the caller deletes the file.
func downloadToFile(ctx context.Context, client *http.Client, url, path string, a *Artifact) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return err
	}
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("update: download returned HTTP %d", resp.StatusCode)
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o755)
	if err != nil {
		return err
	}
	h := sha256.New()
	n, cpErr := io.Copy(io.MultiWriter(f, h), io.LimitReader(resp.Body, a.Size+1))
	closeErr := f.Close()
	if cpErr != nil {
		return fmt.Errorf("update: download: %w", cpErr)
	}
	if closeErr != nil {
		return fmt.Errorf("update: download: close: %w", closeErr)
	}
	if n != a.Size {
		return fmt.Errorf("update: download: got %d bytes, manifest declares %d", n, a.Size)
	}
	if got := hex.EncodeToString(h.Sum(nil)); got != a.SHA256 {
		return fmt.Errorf("update: download: sha256 mismatch (got %.12s…, manifest %.12s…)", got, a.SHA256)
	}
	return nil
}

// stage downloads into <exe>.new via <exe>.new.tmp. An existing <exe>.new with the right hash (a swap that
// was deferred) is reused without a second download.
func stage(ctx context.Context, client *http.Client, url, exe string, a *Artifact) (string, error) {
	staged := stagedPath(exe)
	if sha, err := sha256OfFile(staged); err == nil && sha == a.SHA256 {
		return staged, nil
	}
	tmp := staged + ".tmp"
	if err := downloadToFile(ctx, client, url, tmp, a); err != nil {
		_ = os.Remove(tmp)
		return "", err
	}
	_ = os.Remove(staged)
	if err := renameWithRetry(tmp, staged); err != nil {
		_ = os.Remove(tmp)
		return "", fmt.Errorf("update: stage verified file: %w", err)
	}
	return staged, nil
}

// swapExecutable: cur → cur.old (allowed while running on Windows), staged → cur; the first rename is
// undone if the second fails, so a runnable exe always stays at cur.
func swapExecutable(cur, staged string) error {
	old := oldPath(cur)
	if err := removeWithRetry(old); err != nil {
		return fmt.Errorf("update: clear stale %s: %w", old, err)
	}
	if err := renameWithRetry(cur, old); err != nil {
		return fmt.Errorf("update: set aside running binary: %w", err)
	}
	if err := renameWithRetry(staged, cur); err != nil {
		if rb := renameWithRetry(old, cur); rb != nil {
			return fmt.Errorf("update: move update into place: %w (ROLLBACK ALSO FAILED: %v — restore %s by hand)", err, rb, old)
		}
		return fmt.Errorf("update: move update into place: %w (previous binary restored)", err)
	}
	return nil
}

// rollbackExecutable puts cur.old back: cur → cur.bad, cur.old → cur (undone if the second rename fails).
func rollbackExecutable(cur string) error {
	old, bad := oldPath(cur), badPath(cur)
	if _, err := os.Stat(old); err != nil {
		return fmt.Errorf("update: no previous binary to roll back to: %w", err)
	}
	if err := removeWithRetry(bad); err != nil {
		return fmt.Errorf("update: clear stale %s: %w", bad, err)
	}
	if err := renameWithRetry(cur, bad); err != nil {
		return fmt.Errorf("update: set aside failed binary: %w", err)
	}
	if err := renameWithRetry(old, cur); err != nil {
		if rb := renameWithRetry(bad, cur); rb != nil {
			return fmt.Errorf("update: restore previous binary: %w (UNDO ALSO FAILED: %v)", err, rb)
		}
		return fmt.Errorf("update: restore previous binary: %w", err)
	}
	return nil
}

// cleanupLeftovers best-effort removes a past update's debris. .old is kept while an update is on trial
// (it is the rollback target), so the caller only runs this outside a trial. Staging files go at once,
// before any new check can stage again; .old/.bad are retried in the background because they stay locked
// for a moment while the previous process exits.
func cleanupLeftovers(exe string, logf func(string, ...any)) {
	// .old marks a trial (PreviousBinary), so the name goes at once; the removal below may take longer or fail.
	_ = os.Rename(oldPath(exe), badPath(exe))
	for _, p := range []string{stagedPath(exe), stagedPath(exe) + ".tmp"} {
		if err := os.Remove(p); err == nil {
			logf("update: removed leftover %s", p)
		}
	}
	paths := []string{oldPath(exe), badPath(exe)}
	go func() {
		for _, p := range paths {
			for i := 0; i < swapRetries; i++ {
				err := os.Remove(p)
				if err == nil {
					logf("update: removed leftover %s", p)
					break
				}
				if os.IsNotExist(err) {
					break
				}
				time.Sleep(time.Duration(i+1) * time.Second)
			}
		}
	}()
}

func sha256OfFile(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return strings.ToLower(hex.EncodeToString(h.Sum(nil))), nil
}

func renameWithRetry(from, to string) error {
	var err error
	for i := 0; i < swapRetries; i++ {
		if err = os.Rename(from, to); err == nil {
			return nil
		}
		time.Sleep(swapRetryDelay)
	}
	return err
}

func removeWithRetry(path string) error {
	var err error
	for i := 0; i < swapRetries; i++ {
		if err = os.Remove(path); err == nil || os.IsNotExist(err) {
			return nil
		}
		time.Sleep(swapRetryDelay)
	}
	return err
}
