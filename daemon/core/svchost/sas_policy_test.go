// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import (
	"errors"
	"fmt"
	"slices"
	"strings"
	"testing"
)

// fakeSASStore is the registry of the rules' tests: the policy value and the record. It keeps the calls in their order;
// fail makes a method return an error and change nothing, crash makes it panic before it changes anything.
type fakeSASStore struct {
	policy *uint32
	record *sasRecord
	broken bool // the record exists but does not parse
	fail   map[string]error
	crash  string
	calls  []string
	logs   []string
}

type sasCrash struct{}

func u32(v uint32) *uint32 { return &v }

func was(old, wrote uint32) *sasRecord { return &sasRecord{WasSet: true, Old: old, Wrote: wrote} }

func wasAbsent(wrote uint32) *sasRecord { return &sasRecord{Wrote: wrote} }

func (f *fakeSASStore) call(method, detail string) error {
	f.calls = append(f.calls, method+detail)
	if f.crash == method {
		f.crash = ""
		panic(sasCrash{})
	}
	return f.fail[method]
}

func (f *fakeSASStore) Policy() (uint32, bool, error) {
	if err := f.call("Policy", ""); err != nil {
		return 0, false, err
	}
	if f.policy == nil {
		return 0, false, nil
	}
	return *f.policy, true, nil
}

func (f *fakeSASStore) SetPolicy(v uint32) error {
	if err := f.call("SetPolicy", fmt.Sprintf(" %d", v)); err != nil {
		return err
	}
	f.policy = u32(v)
	return nil
}

func (f *fakeSASStore) DeletePolicy() error {
	if err := f.call("DeletePolicy", ""); err != nil {
		return err
	}
	f.policy = nil
	return nil
}

func (f *fakeSASStore) Record() (sasRecord, bool, error) {
	if err := f.call("Record", ""); err != nil {
		return sasRecord{}, false, err
	}
	if f.broken {
		return sasRecord{}, false, fmt.Errorf("read the record: %w", errSASRecordFormat)
	}
	if f.record == nil {
		return sasRecord{}, false, nil
	}
	return *f.record, true, nil
}

func (f *fakeSASStore) SetRecord(r sasRecord) error {
	if err := f.call("SetRecord", " "+formatSASRecord(r)); err != nil {
		return err
	}
	f.record, f.broken = &r, false
	return nil
}

func (f *fakeSASStore) DeleteRecord() error {
	if err := f.call("DeleteRecord", ""); err != nil {
		return err
	}
	f.record, f.broken = nil, false
	return nil
}

func (f *fakeSASStore) logf(format string, args ...any) {
	f.logs = append(f.logs, fmt.Sprintf(format, args...))
}

// changes are the calls that write or delete, in their order.
func (f *fakeSASStore) changes() []string {
	var out []string
	for _, c := range f.calls {
		if c != "Policy" && c != "Record" {
			out = append(out, c)
		}
	}
	return out
}

func (f *fakeSASStore) start() { ensureSASPolicy(f, f.logf) }

func (f *fakeSASStore) stop() { restoreSASPolicy(f, f.logf) }

// killedIn runs a start or a stop that dies when it reaches the method, before the method changes anything.
func (f *fakeSASStore) killedIn(t *testing.T, method string, run func()) {
	t.Helper()
	f.crash = method
	defer func() {
		t.Helper()
		switch p := recover(); p.(type) {
		case sasCrash:
		case nil:
			t.Fatalf("%s was not called (calls %q)", method, f.calls)
		default:
			panic(p)
		}
	}()
	run()
}

func showPolicy(p *uint32) string {
	if p == nil {
		return "absent"
	}
	return fmt.Sprint(*p)
}

func showRecord(r *sasRecord) string {
	if r == nil {
		return "none"
	}
	return formatSASRecord(*r)
}

func (f *fakeSASStore) check(t *testing.T, when string, policy *uint32, record *sasRecord) {
	t.Helper()
	if got, want := showPolicy(f.policy), showPolicy(policy); got != want {
		t.Errorf("%s: policy %s, want %s (calls %q)", when, got, want, f.calls)
	}
	if got, want := showRecord(f.record), showRecord(record); got != want {
		t.Errorf("%s: record %s, want %s (calls %q)", when, got, want, f.calls)
	}
	if f.broken {
		t.Errorf("%s: the broken record is still there (calls %q)", when, f.calls)
	}
}

type sasRuleCase struct {
	name       string
	policy     *uint32
	record     *sasRecord
	broken     bool
	fail       map[string]error
	changes    []string
	wantPolicy *uint32
	wantRecord *sasRecord
	logged     bool // something must be logged
}

func runSASRules(t *testing.T, run func(*fakeSASStore), cases []sasRuleCase) {
	t.Helper()
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			f := &fakeSASStore{policy: c.policy, record: c.record, broken: c.broken, fail: c.fail}
			run(f)
			if got := f.changes(); !slices.Equal(got, c.changes) {
				t.Errorf("changes %q, want %q", got, c.changes)
			}
			f.check(t, "after", c.wantPolicy, c.wantRecord)
			if (c.logged || len(c.changes) > 0) && len(f.logs) == 0 {
				t.Error("nothing was logged")
			}
		})
	}
}

func TestEnsureSASPolicy(t *testing.T) {
	boom := errors.New("boom")
	typeErr := fmt.Errorf("read the policy: %w", errSASPolicyType)
	runSASRules(t, (*fakeSASStore).start, []sasRuleCase{
		// 1: the policy cannot be read.
		{name: "policy unreadable", policy: u32(0), fail: map[string]error{"Policy": boom},
			wantPolicy: u32(0), logged: true},
		{name: "policy unreadable with a record", policy: u32(0), record: was(2, 3), fail: map[string]error{"Policy": boom},
			wantPolicy: u32(0), wantRecord: was(2, 3), logged: true},
		{name: "policy of another type", fail: map[string]error{"Policy": typeErr}, logged: true},
		{name: "policy of another type with a record", record: was(0, 1), fail: map[string]error{"Policy": typeErr},
			wantRecord: was(0, 1), logged: true},

		// 2: the record cannot be read.
		{name: "broken record, value to change", policy: u32(0), broken: true,
			changes:    []string{"DeleteRecord", "SetRecord old=0 wrote=1", "SetPolicy 1"},
			wantPolicy: u32(1), wantRecord: was(0, 1)},
		{name: "broken record, value 1", policy: u32(1), broken: true,
			changes: []string{"DeleteRecord"}, wantPolicy: u32(1)},
		{name: "broken record, value 3", policy: u32(3), broken: true,
			changes: []string{"DeleteRecord"}, wantPolicy: u32(3)},
		{name: "record unreadable", policy: u32(0), fail: map[string]error{"Record": boom},
			wantPolicy: u32(0), logged: true},
		{name: "record unreadable, no value", fail: map[string]error{"Record": boom}, logged: true},

		// 3: the value is still the one the service wrote.
		{name: "record kept, 1", policy: u32(1), record: was(0, 1), wantPolicy: u32(1), wantRecord: was(0, 1)},
		{name: "record kept, 3", policy: u32(3), record: was(2, 3), wantPolicy: u32(3), wantRecord: was(2, 3)},
		{name: "record kept, was absent", policy: u32(1), record: wasAbsent(1), wantPolicy: u32(1), wantRecord: wasAbsent(1)},

		// 4: the record is stale.
		{name: "stale, somebody set 3", policy: u32(3), record: was(0, 1),
			changes: []string{"DeleteRecord"}, wantPolicy: u32(3)},
		{name: "stale, somebody set 1", policy: u32(1), record: was(2, 3),
			changes: []string{"DeleteRecord"}, wantPolicy: u32(1)},
		{name: "stale, somebody set 0", policy: u32(0), record: was(2, 3),
			changes: []string{"SetRecord old=0 wrote=1", "SetPolicy 1"}, wantPolicy: u32(1), wantRecord: was(0, 1)},
		{name: "stale, somebody set 2", policy: u32(2), record: wasAbsent(1),
			changes: []string{"SetRecord old=2 wrote=3", "SetPolicy 3"}, wantPolicy: u32(3), wantRecord: was(2, 3)},
		{name: "stale, somebody deleted the value", record: was(0, 1),
			changes: []string{"SetRecord old=absent wrote=1", "SetPolicy 1"}, wantPolicy: u32(1), wantRecord: wasAbsent(1)},

		// 5: services are already allowed.
		{name: "value 1", policy: u32(1), wantPolicy: u32(1)},
		{name: "value 3", policy: u32(3), wantPolicy: u32(3)},

		// 6: record, then change.
		{name: "absent", changes: []string{"SetRecord old=absent wrote=1", "SetPolicy 1"},
			wantPolicy: u32(1), wantRecord: wasAbsent(1)},
		{name: "value 0", policy: u32(0), changes: []string{"SetRecord old=0 wrote=1", "SetPolicy 1"},
			wantPolicy: u32(1), wantRecord: was(0, 1)},
		{name: "value 2", policy: u32(2), changes: []string{"SetRecord old=2 wrote=3", "SetPolicy 3"},
			wantPolicy: u32(3), wantRecord: was(2, 3)},
		{name: "unknown value", policy: u32(7), changes: []string{"SetRecord old=7 wrote=1", "SetPolicy 1"},
			wantPolicy: u32(1), wantRecord: was(7, 1)},
		{name: "record not written", policy: u32(0), fail: map[string]error{"SetRecord": boom},
			changes: []string{"SetRecord old=0 wrote=1"}, wantPolicy: u32(0)},
		{name: "record not written, no value", fail: map[string]error{"SetRecord": boom},
			changes: []string{"SetRecord old=absent wrote=1"}},
		{name: "policy not written", policy: u32(2), fail: map[string]error{"SetPolicy": boom},
			changes: []string{"SetRecord old=2 wrote=3", "SetPolicy 3", "DeleteRecord"}, wantPolicy: u32(2)},
		{name: "policy not written, stale record", policy: u32(0), record: was(2, 3), fail: map[string]error{"SetPolicy": boom},
			changes: []string{"SetRecord old=0 wrote=1", "SetPolicy 1", "DeleteRecord"}, wantPolicy: u32(0)},
	})
}

func TestRestoreSASPolicy(t *testing.T) {
	boom := errors.New("boom")
	typeErr := fmt.Errorf("read the policy: %w", errSASPolicyType)
	runSASRules(t, (*fakeSASStore).stop, []sasRuleCase{
		// 1: no record, or one that cannot be read.
		{name: "no record, value 1", policy: u32(1), wantPolicy: u32(1)},
		{name: "no record, no value"},
		{name: "record unreadable", policy: u32(1), record: was(0, 1), fail: map[string]error{"Record": boom},
			wantPolicy: u32(1), wantRecord: was(0, 1), logged: true},
		{name: "broken record", policy: u32(1), broken: true, changes: []string{"DeleteRecord"}, wantPolicy: u32(1)},

		// 2: the value is the one the service wrote.
		{name: "back to 0", policy: u32(1), record: was(0, 1),
			changes: []string{"SetPolicy 0", "DeleteRecord"}, wantPolicy: u32(0)},
		{name: "back to 2", policy: u32(3), record: was(2, 3),
			changes: []string{"SetPolicy 2", "DeleteRecord"}, wantPolicy: u32(2)},
		{name: "back to absent", policy: u32(1), record: wasAbsent(1),
			changes: []string{"DeletePolicy", "DeleteRecord"}},
		{name: "value not written back", policy: u32(1), record: was(0, 1), fail: map[string]error{"SetPolicy": boom},
			changes: []string{"SetPolicy 0"}, wantPolicy: u32(1), wantRecord: was(0, 1)},
		{name: "value not deleted", policy: u32(1), record: wasAbsent(1), fail: map[string]error{"DeletePolicy": boom},
			changes: []string{"DeletePolicy"}, wantPolicy: u32(1), wantRecord: wasAbsent(1)},
		{name: "record not deleted", policy: u32(1), record: was(0, 1), fail: map[string]error{"DeleteRecord": boom},
			changes: []string{"SetPolicy 0", "DeleteRecord"}, wantPolicy: u32(0), wantRecord: was(0, 1)},

		// 3: somebody else changed it.
		{name: "somebody set 0", policy: u32(0), record: was(2, 3), changes: []string{"DeleteRecord"}, wantPolicy: u32(0)},
		{name: "somebody set 3", policy: u32(3), record: was(0, 1), changes: []string{"DeleteRecord"}, wantPolicy: u32(3)},
		{name: "somebody set 1", policy: u32(1), record: was(2, 3), changes: []string{"DeleteRecord"}, wantPolicy: u32(1)},
		{name: "somebody deleted the value", record: was(0, 1), changes: []string{"DeleteRecord"}},
		{name: "somebody changed the type", record: was(0, 1), fail: map[string]error{"Policy": typeErr},
			changes: []string{"DeleteRecord"}},
		{name: "policy unreadable", policy: u32(1), record: was(0, 1), fail: map[string]error{"Policy": boom},
			wantPolicy: u32(1), wantRecord: was(0, 1), logged: true},
	})
}

// sasOriginals are the values a PC can have before the agent, with what the service makes of each.
var sasOriginals = []struct {
	name    string
	before  *uint32
	running uint32
	record  *sasRecord // while the service runs
}{
	{"absent", nil, 1, wasAbsent(1)},
	{"0", u32(0), 1, was(0, 1)},
	{"2", u32(2), 3, was(2, 3)},
	{"1", u32(1), 1, nil},
	{"3", u32(3), 3, nil},
}

func TestSASPolicySequences(t *testing.T) {
	for _, o := range sasOriginals {
		running := u32(o.running)
		// begin is a PC with the original value and the service started once.
		begin := func(t *testing.T) *fakeSASStore {
			t.Helper()
			f := &fakeSASStore{policy: o.before}
			f.start()
			f.check(t, "running", running, o.record)
			return f
		}
		end := func(t *testing.T, f *fakeSASStore) {
			t.Helper()
			f.stop()
			f.check(t, "stopped", o.before, nil)
		}
		t.Run(o.name+"/start stop", func(t *testing.T) {
			f := begin(t)
			end(t, f)
			f.start() // the next start sets it again
			f.check(t, "running again", running, o.record)
			end(t, f)
		})
		t.Run(o.name+"/killed once", func(t *testing.T) {
			f := begin(t)
			f.start()
			f.check(t, "after the kill", running, o.record)
			end(t, f)
		})
		t.Run(o.name+"/killed twice", func(t *testing.T) {
			f := begin(t)
			f.start()
			f.start()
			f.check(t, "after two kills", running, o.record)
			end(t, f)
		})
		t.Run(o.name+"/restored twice", func(t *testing.T) {
			f := begin(t)
			end(t, f)
			n := len(f.changes())
			end(t, f)
			if got := f.changes()[n:]; len(got) != 0 {
				t.Errorf("the second restore changed %q", got)
			}
		})
		if o.record == nil {
			continue // nothing is written, so no crash between two writes
		}
		t.Run(o.name+"/crash between the record and the policy", func(t *testing.T) {
			f := &fakeSASStore{policy: o.before}
			f.killedIn(t, "SetPolicy", f.start)
			f.check(t, "after the crash", o.before, o.record)
			f.start()
			f.check(t, "started again", running, o.record)
			end(t, f)
		})
		t.Run(o.name+"/crash between the restore and the record", func(t *testing.T) {
			f := begin(t)
			f.killedIn(t, "DeleteRecord", f.stop)
			f.check(t, "after the crash", o.before, o.record)
			f.start()
			f.check(t, "started again", running, o.record)
			end(t, f)
		})
		t.Run(o.name+"/failed restore is done at the next stop", func(t *testing.T) {
			f := begin(t)
			method := "SetPolicy"
			if o.before == nil {
				method = "DeletePolicy"
			}
			f.fail = map[string]error{method: errors.New("boom")}
			f.stop()
			f.check(t, "failed stop", running, o.record)
			f.fail = nil
			f.start()
			f.check(t, "started again", running, o.record)
			end(t, f)
		})
	}
}

func TestSASPolicyChangedBySomebodyElse(t *testing.T) {
	for _, o := range sasOriginals {
		for _, other := range []struct {
			name    string
			value   *uint32
			running *uint32 // after the next start
			record  *sasRecord
		}{
			{"0", u32(0), u32(1), was(0, 1)},
			{"absent", nil, u32(1), wasAbsent(1)},
			{"3", u32(3), u32(3), nil},
		} {
			// Without a change of its own the service has no record; a value equal to its own is not told apart.
			if o.record == nil || (other.value != nil && *other.value == o.running) {
				continue
			}
			t.Run(o.name+" then "+other.name, func(t *testing.T) {
				f := &fakeSASStore{policy: o.before}
				f.start()
				f.policy = other.value
				f.stop()
				f.check(t, "stopped", other.value, nil)
				f.start()
				f.check(t, "started again", other.running, other.record)
				f.stop()
				f.check(t, "stopped again", other.value, nil)
			})
		}
	}
}

func TestSASPolicyChangesAreLogged(t *testing.T) {
	// has: one line names the policy and every one of the words; "absent" may be said in other words.
	has := func(t *testing.T, lines []string, words ...string) {
		t.Helper()
	next:
		for _, l := range lines {
			if !strings.Contains(l, "SoftwareSASGeneration") {
				continue
			}
			rest := strings.ReplaceAll(l, "SoftwareSASGeneration", "")
			for _, w := range words {
				if w == "absent" {
					if !slices.ContainsFunc([]string{"not set", "absent", "delet", "remov"}, func(s string) bool { return strings.Contains(rest, s) }) {
						continue next
					}
				} else if !strings.Contains(rest, w) {
					continue next
				}
			}
			return
		}
		t.Errorf("no log line names the policy and %q: %q", words, lines)
	}
	for _, c := range []struct {
		name   string
		before *uint32
		start  []string
		stop   []string
	}{
		{"absent", nil, []string{"absent", "1"}, []string{"1", "absent"}},
		{"0", u32(0), []string{"0", "1"}, []string{"1", "0"}},
		{"2", u32(2), []string{"2", "3"}, []string{"3", "2"}},
	} {
		t.Run(c.name, func(t *testing.T) {
			f := &fakeSASStore{policy: c.before}
			f.start()
			has(t, f.logs, c.start...)
			f.logs = nil
			f.stop()
			has(t, f.logs, c.stop...)
		})
	}
}

func TestSASRecordFormat(t *testing.T) {
	for _, c := range []struct {
		text string
		r    sasRecord
	}{
		{"old=absent wrote=1", sasRecord{Wrote: 1}},
		{"old=absent wrote=3", sasRecord{Wrote: 3}},
		{"old=0 wrote=1", sasRecord{WasSet: true, Old: 0, Wrote: 1}},
		{"old=2 wrote=3", sasRecord{WasSet: true, Old: 2, Wrote: 3}},
		{"old=4 wrote=1", sasRecord{WasSet: true, Old: 4, Wrote: 1}},
		{"old=4294967295 wrote=1", sasRecord{WasSet: true, Old: 4294967295, Wrote: 1}},
	} {
		if got := formatSASRecord(c.r); got != c.text {
			t.Errorf("formatSASRecord(%+v) = %q, want %q", c.r, got, c.text)
		}
		got, err := parseSASRecord(c.text)
		if err != nil {
			t.Errorf("parseSASRecord(%q): %v", c.text, err)
			continue
		}
		if !got.WasSet {
			got.Old = 0 // meaningful only with WasSet
		}
		if got != c.r {
			t.Errorf("parseSASRecord(%q) = %+v, want %+v", c.text, got, c.r)
		}
	}
	if got := formatSASRecord(sasRecord{Old: 7, Wrote: 1}); got != "old=absent wrote=1" {
		t.Errorf("a value that was not set is written as %q", got)
	}
}

func TestSASRecordParsingIsStrict(t *testing.T) {
	for _, s := range []string{
		"", "old=0", "wrote=1", "old=absent", "absent 1", "0 1",
		"old= wrote=1", "old=0 wrote=", "old=Absent wrote=1", "OLD=0 wrote=1",
		"old=0 wrote=0", "old=0 wrote=2", "old=0 wrote=4", "old=0 wrote=absent",
		"old=1 wrote=1", "old=3 wrote=1", "old=1 wrote=3", "old=3 wrote=3",
		"old=-1 wrote=1", "old=+2 wrote=3", "old=0x2 wrote=3", "old=2.0 wrote=3", "old=4294967296 wrote=1",
		"old=0 wrote=+1", "old=0 wrote=4294967297",
		" old=0 wrote=1", "old=0 wrote=1 ", "old=0  wrote=1", "old=0\twrote=1", "old=0 wrote=1\n", "old=0 wrote=1\x00",
		"old=0,wrote=1", "old=0wrote=1", "wrote=1 old=0", "old=0 wrote=1 x", "old=0 wrote=1 wrote=1",
	} {
		r, err := parseSASRecord(s)
		if !errors.Is(err, errSASRecordFormat) {
			t.Errorf("parseSASRecord(%q) = %+v, %v; want errSASRecordFormat", s, r, err)
		}
	}
}
