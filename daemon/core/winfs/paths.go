// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

// Package winfs is the small set of file operations by open handle, and a check of owner and rights, that core/link (the
// state directory), core/ops (uploads) and core/svchost (the place of the service program) share. This file is pure string
// work and builds everywhere; the rest is Windows only.
package winfs

import "strings"

// Plain removes the \\?\ and \\?\UNC\ prefixes of an absolute Windows path. ok is false for any other device path
// (\\.\..., \\?\GLOBALROOT\..., \\?\Volume{...}\...).
func Plain(p string) (string, bool) {
	p = strings.ReplaceAll(p, "/", `\`)
	switch {
	case len(p) >= 8 && strings.EqualFold(p[:8], `\\?\UNC\`):
		p = `\\` + p[8:]
	case strings.HasPrefix(p, `\\?\`):
		p = p[4:]
		if len(p) < 3 || p[1] != ':' || p[2] != '\\' {
			return "", false
		}
	}
	if strings.HasPrefix(p, `\\.\`) || strings.HasPrefix(p, `\\?\`) || strings.HasPrefix(p, `\??\`) {
		return "", false
	}
	return p, true
}

// Split cuts a plain absolute path into its root (`C:\` or `\\server\share\`) and the components below it.
func Split(p string) (root string, parts []string, ok bool) {
	switch {
	case len(p) >= 3 && p[1] == ':' && p[2] == '\\':
		root, p = p[:3], p[3:]
	case strings.HasPrefix(p, `\\`):
		f := strings.SplitN(p[2:], `\`, 3)
		if len(f) < 2 || f[0] == "" || f[1] == "" {
			return "", nil, false
		}
		root = `\\` + f[0] + `\` + f[1] + `\`
		if len(f) == 3 {
			p = f[2]
		} else {
			p = ""
		}
	default:
		return "", nil, false
	}
	for _, c := range strings.Split(p, `\`) {
		if c != "" {
			parts = append(parts, c)
		}
	}
	return root, parts, true
}

// Within reports whether path is root or lies below it (case-insensitive, whole components).
func Within(path, root string) bool {
	pr, pp, ok1 := Split(path)
	rr, rp, ok2 := Split(root)
	if !ok1 || !ok2 || !strings.EqualFold(pr, rr) || len(pp) < len(rp) {
		return false
	}
	for i := range rp {
		if !strings.EqualFold(pp[i], rp[i]) {
			return false
		}
	}
	return true
}

// ValidLeaf reports whether name can be used as one component of a Windows path.
func ValidLeaf(name string) bool {
	if name == "" || name == "." || name == ".." || strings.HasSuffix(name, ".") || strings.HasSuffix(name, " ") {
		return false
	}
	for _, r := range name {
		if r < 0x20 || strings.ContainsRune(`<>:"/\|?*`, r) {
			return false
		}
	}
	return true
}
