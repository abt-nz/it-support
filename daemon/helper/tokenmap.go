// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"sync"
	"sync/atomic"
)

// tokenMap hands per-call state to a Win32 callback that exists only once. Go's syscall.NewCallback slots are keyed
// by the funcval pointer and never freed (hard cap 2000, then a fatal throw), so a callback must be a package-level
// value and what it needs travels through the API's user-data word (LPARAM / dwData) as a token. A raw pointer would
// not be safe there: Go does not keep a uintptr alive or pinned. Safe for concurrent use; tokens start at 1 and are
// never reused, so a stale token finds nothing.
type tokenMap[T any] struct {
	m    sync.Map // uintptr -> *T
	next atomic.Uintptr
}

func (t *tokenMap[T]) register(v *T) uintptr {
	tok := t.next.Add(1)
	t.m.Store(tok, v)
	return tok
}

func (t *tokenMap[T]) lookup(tok uintptr) *T {
	v, ok := t.m.Load(tok)
	if !ok {
		return nil
	}
	return v.(*T)
}

func (t *tokenMap[T]) release(tok uintptr) { t.m.Delete(tok) }
