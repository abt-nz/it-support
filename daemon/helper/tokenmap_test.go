// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import (
	"sync"
	"testing"
)

func TestTokenMapRoundTripAndRelease(t *testing.T) {
	var m tokenMap[int]
	a, b := new(int), new(int)
	ta, tb := m.register(a), m.register(b)
	if ta == 0 || tb == 0 || ta == tb {
		t.Fatalf("tokens must be non-zero and distinct: %d %d", ta, tb)
	}
	if m.lookup(ta) != a || m.lookup(tb) != b {
		t.Fatal("lookup returned the wrong value")
	}
	m.release(ta)
	if m.lookup(ta) != nil {
		t.Fatal("released token still resolves")
	}
	if m.lookup(0) != nil || m.lookup(9999) != nil {
		t.Fatal("unknown token must resolve to nil")
	}
	if tc := m.register(a); tc == ta {
		t.Fatal("a token was reused")
	}
}

func TestTokenMapConcurrent(t *testing.T) {
	var m tokenMap[int]
	var wg sync.WaitGroup
	for i := 0; i < 64; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 200; j++ {
				v := new(int)
				tok := m.register(v)
				if m.lookup(tok) != v {
					t.Error("mixed up state")
					return
				}
				m.release(tok)
			}
		}()
	}
	wg.Wait()
}
