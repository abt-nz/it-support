// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package svchost

import "testing"

func TestFirstLanguage(t *testing.T) {
	cases := []struct {
		in   []string
		want string
	}{
		{nil, ""},
		{[]string{}, ""},
		{[]string{"ru-RU", "en-US"}, "ru-RU"},
		{[]string{"", "  ", "en-GB"}, "en-GB"},
		{[]string{" ru-RU "}, "ru-RU"},
		{[]string{"ru RU --evil", "de-DE"}, "de-DE"},
		{[]string{"ru-RU\"x"}, ""},
		{[]string{"zh-Hans-CN", "ru"}, "zh-Hans-CN"},
	}
	for _, c := range cases {
		if got := firstLanguage(c.in); got != c.want {
			t.Errorf("firstLanguage(%q) = %q, want %q", c.in, got, c.want)
		}
	}
}
