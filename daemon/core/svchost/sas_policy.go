// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import (
	"errors"
	"fmt"
	"strconv"
	"strings"
)

// The rules of the SoftwareSASGeneration policy: the service changes it at its start, records the value it found and
// puts it back at every orderly end. The registry is behind sasStore (sas_windows.go).

const sasPolicyValue = "SoftwareSASGeneration"

// sasRecord is what the service remembers while the policy is changed. Old is meaningful only with WasSet.
type sasRecord struct {
	WasSet bool
	Old    uint32
	Wrote  uint32
}

var (
	// errSASPolicyType: the policy value exists but is no DWORD.
	errSASPolicyType = errors.New("the policy value is not a DWORD")
	// errSASRecordFormat: the record exists but does not parse.
	errSASRecordFormat = errors.New("the record of the old policy value is not valid")
)

type sasStore interface {
	Policy() (v uint32, set bool, err error)
	SetPolicy(v uint32) error
	DeletePolicy() error // an absent value is no error
	Record() (r sasRecord, found bool, err error)
	SetRecord(r sasRecord) error
	DeleteRecord() error // an absent record is no error
}

func formatSASRecord(r sasRecord) string {
	old := "absent"
	if r.WasSet {
		old = strconv.FormatUint(uint64(r.Old), 10)
	}
	return fmt.Sprintf("old=%s wrote=%d", old, r.Wrote)
}

// parseSASRecord accepts exactly what formatSASRecord writes for a change the service can have made.
func parseSASRecord(s string) (sasRecord, error) {
	bad := fmt.Errorf("%w: %q", errSASRecordFormat, s)
	oldText, wroteText, ok := strings.Cut(s, " wrote=")
	oldText, hasOld := strings.CutPrefix(oldText, "old=")
	if !ok || !hasOld {
		return sasRecord{}, bad
	}
	var r sasRecord
	wrote, err := strconv.ParseUint(wroteText, 10, 32)
	if err != nil || (wrote != 1 && wrote != 3) {
		return sasRecord{}, bad
	}
	r.Wrote = uint32(wrote)
	if oldText != "absent" {
		old, err := strconv.ParseUint(oldText, 10, 32)
		if err != nil || old == 1 || old == 3 {
			return sasRecord{}, bad
		}
		r.WasSet, r.Old = true, uint32(old)
	}
	if formatSASRecord(r) != s { // leading zeros and the like
		return sasRecord{}, bad
	}
	return r, nil
}

func sasAllowsServices(v uint32) bool { return v == 1 || v == 3 }

// ensureSASPolicy is called once when the service starts: it makes SoftwareSASGeneration allow services (1; 3 when
// applications were already allowed, 2), after it recorded the old value. A value of 1 or 3 stays. A domain policy
// may put the old value back at its next refresh: SendSAS then fails with `sas_failed: policy`.
func ensureSASPolicy(st sasStore, logf func(string, ...any)) {
	cur, set, err := st.Policy()
	if err != nil {
		logf("svchost: %s: cannot read the policy, not changed: %v", sasPolicyValue, err)
		return
	}
	rec, found, err := st.Record()
	switch {
	case errors.Is(err, errSASRecordFormat):
		logf("svchost: %s: dropping the record: %v", sasPolicyValue, err)
		deleteSASRecord(st, logf)
		found = false
	case err != nil:
		logf("svchost: %s: cannot read the record, not changed: %v", sasPolicyValue, err)
		return
	}
	if found && set && cur == rec.Wrote {
		// The last run did not restore (crash, kill, power loss): the record still holds the old value.
		logf("svchost: %s is %d, set by an earlier start (%s)", sasPolicyValue, cur, formatSASRecord(rec))
		return
	}
	if set && sasAllowsServices(cur) {
		if found {
			logf("svchost: %s is %d, changed by somebody else: dropping the record (%s)", sasPolicyValue, cur, formatSASRecord(rec))
			deleteSASRecord(st, logf)
		}
		logf("svchost: %s is %d: services may send Ctrl+Alt+Del", sasPolicyValue, cur)
		return
	}
	next := sasRecord{WasSet: set, Wrote: 1}
	if set {
		next.Old = cur
		if cur == 2 {
			next.Wrote = 3
		}
	}
	// The record comes first: never a change that cannot be undone.
	if err := st.SetRecord(next); err != nil {
		logf("svchost: %s: cannot record the old value, not changed: %v", sasPolicyValue, err)
		return
	}
	if err := st.SetPolicy(next.Wrote); err != nil {
		logf("svchost: %s: cannot set %d: %v", sasPolicyValue, next.Wrote, err)
		deleteSASRecord(st, logf)
		return
	}
	if set {
		logf("svchost: %s was %d, now %d", sasPolicyValue, cur, next.Wrote)
	} else {
		logf("svchost: %s was not set, now %d", sasPolicyValue, next.Wrote)
	}
}

// restoreSASPolicy is called at every orderly end of the service, before the SCM learns that it stopped. It puts the
// recorded old value back, unless somebody else changed the policy since. It may be called more than once.
func restoreSASPolicy(st sasStore, logf func(string, ...any)) {
	rec, found, err := st.Record()
	if errors.Is(err, errSASRecordFormat) {
		logf("svchost: %s: dropping the record, the policy stays: %v", sasPolicyValue, err)
		deleteSASRecord(st, logf)
		return
	}
	if err != nil {
		logf("svchost: %s: cannot read the record, not restored: %v", sasPolicyValue, err)
		return
	}
	if !found {
		return
	}
	cur, set, err := st.Policy()
	if err != nil && !errors.Is(err, errSASPolicyType) {
		logf("svchost: %s: cannot read the policy, not restored: %v", sasPolicyValue, err)
		return
	}
	if err != nil || !set || cur != rec.Wrote {
		now := "not set"
		if err != nil {
			now = "not a DWORD"
		} else if set {
			now = strconv.FormatUint(uint64(cur), 10)
		}
		logf("svchost: %s is %s, not the %d the service set: left as it is", sasPolicyValue, now, rec.Wrote)
		deleteSASRecord(st, logf)
		return
	}
	if rec.WasSet {
		err = st.SetPolicy(rec.Old)
	} else {
		err = st.DeletePolicy()
	}
	if err != nil {
		logf("svchost: %s: cannot restore from %d (%s): %v", sasPolicyValue, cur, formatSASRecord(rec), err)
		return
	}
	if rec.WasSet {
		logf("svchost: %s was %d, restored to %d", sasPolicyValue, cur, rec.Old)
	} else {
		logf("svchost: %s was %d, removed: it was not set before", sasPolicyValue, cur)
	}
	deleteSASRecord(st, logf)
}

func deleteSASRecord(st sasStore, logf func(string, ...any)) {
	if err := st.DeleteRecord(); err != nil {
		logf("svchost: %s: cannot delete the record: %v", sasPolicyValue, err)
	}
}
