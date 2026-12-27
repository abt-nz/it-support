// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package winfs

import (
	"fmt"
	"unsafe"

	"golang.org/x/sys/windows"
)

const (
	ShareAll = windows.FILE_SHARE_READ | windows.FILE_SHARE_WRITE | windows.FILE_SHARE_DELETE
	// surrogateBit marks a reparse tag that stands for another name (junction, symbolic link). Cloud files, WOF
	// compression and deduplication have tags without it: they are files, not links.
	surrogateBit = 0x20000000
)

// Info is what a decision about an open file or folder needs.
type Info struct {
	Attributes uint32
	ReparseTag uint32
	Links      uint32
	Volume     uint32
	Index      uint64
}

func (i Info) IsDir() bool { return i.Attributes&windows.FILE_ATTRIBUTE_DIRECTORY != 0 }

// IsLink reports a junction, a symbolic link or a volume mounted in a folder (which has the tag of a junction).
func (i Info) IsLink() bool {
	return i.Attributes&windows.FILE_ATTRIBUTE_REPARSE_POINT != 0 && i.ReparseTag&surrogateBit != 0
}

// SameFile reports the same file system object.
func (i Info) SameFile(o Info) bool { return i.Volume == o.Volume && i.Index == o.Index }

// maxName keeps a name within what a UNICODE_STRING can count. NewNTUnicodeString refuses a longer one with EINVAL;
// the check in OpenAt gives the caller the clearer ERROR_FILENAME_EXCED_RANGE.
const maxName = 32766

// Open opens an absolute path, plain or with a \\?\ prefix (see Plain). Errors are syscall.Errno.
func Open(path string, access, share, disposition, options uint32) (windows.Handle, error) {
	if p, ok := Plain(path); ok {
		path = p
	}
	nt := `\??\` + path
	if len(path) > 2 && path[:2] == `\\` {
		nt = `\??\UNC\` + path[2:]
	}
	return OpenAt(0, nt, access, share, disposition, options)
}

// OpenAt opens name relative to the open folder dir, without looking up the path of dir again.
func OpenAt(dir windows.Handle, name string, access, share, disposition, options uint32) (windows.Handle, error) {
	if len(name) > maxName {
		return 0, windows.ERROR_FILENAME_EXCED_RANGE
	}
	us, err := windows.NewNTUnicodeString(name)
	if err != nil {
		return 0, err
	}
	oa := windows.OBJECT_ATTRIBUTES{RootDirectory: dir, ObjectName: us, Attributes: windows.OBJ_CASE_INSENSITIVE}
	oa.Length = uint32(unsafe.Sizeof(oa))
	var h windows.Handle
	var iosb windows.IO_STATUS_BLOCK
	err = windows.NtCreateFile(&h, access|windows.SYNCHRONIZE, &oa, &iosb, nil, windows.FILE_ATTRIBUTE_NORMAL, share,
		disposition, options|windows.FILE_SYNCHRONOUS_IO_NONALERT, 0, 0)
	if err != nil {
		return 0, errno(err)
	}
	return h, nil
}

func errno(err error) error {
	if s, ok := err.(windows.NTStatus); ok {
		return s.Errno()
	}
	return err
}

// Stat describes the open file h.
func Stat(h windows.Handle) (Info, error) {
	var b windows.ByHandleFileInformation
	if err := windows.GetFileInformationByHandle(h, &b); err != nil {
		return Info{}, err
	}
	i := Info{Attributes: b.FileAttributes, Links: b.NumberOfLinks, Volume: b.VolumeSerialNumber,
		Index: uint64(b.FileIndexHigh)<<32 | uint64(b.FileIndexLow)}
	if i.Attributes&windows.FILE_ATTRIBUTE_REPARSE_POINT != 0 {
		var t struct{ Attributes, Tag uint32 }
		if err := windows.GetFileInformationByHandleEx(h, windows.FileAttributeTagInfo, (*byte)(unsafe.Pointer(&t)), uint32(unsafe.Sizeof(t))); err != nil {
			return Info{}, err
		}
		i.ReparseTag = t.Tag
	}
	return i, nil
}

// Owner is the owner of the open file h (opened with READ_CONTROL).
func Owner(h windows.Handle) (*windows.SID, error) {
	sd, err := windows.GetSecurityInfo(h, windows.SE_FILE_OBJECT, windows.OWNER_SECURITY_INFORMATION)
	if err != nil {
		return nil, err
	}
	o, _, err := sd.Owner()
	if err != nil {
		return nil, err
	}
	if o == nil {
		return nil, fmt.Errorf("no owner")
	}
	return o.Copy()
}

// FinalPath is where the open file h really is, as a plain path.
func FinalPath(h windows.Handle) (string, error) {
	var last error
	for _, flags := range []uint32{0 /* normalized, DOS volume name */, 0x8 /* FILE_NAME_OPENED */} {
		buf := make([]uint16, 512)
		n, err := windows.GetFinalPathNameByHandle(h, &buf[0], uint32(len(buf)), flags)
		if err == nil && int(n) >= len(buf) { // n is then the size that is needed
			buf = make([]uint16, n+1)
			n, err = windows.GetFinalPathNameByHandle(h, &buf[0], uint32(len(buf)), flags)
		}
		if err == nil && int(n) >= len(buf) { // renamed to something longer in between
			err = windows.ERROR_INSUFFICIENT_BUFFER
		}
		if err != nil {
			last = err
			continue
		}
		if p, ok := Plain(windows.UTF16ToString(buf[:n])); ok {
			return p, nil
		}
		last = fmt.Errorf("the final path has no drive letter")
	}
	return "", last
}

// Rename gives the open file h (opened with DELETE) the simple name `name` in the open folder dir; dir 0 = in the
// folder it is in now.
func Rename(h, dir windows.Handle, name string, replace bool) error {
	u, err := windows.UTF16FromString(name)
	if err != nil {
		return err
	}
	u = u[:len(u)-1]
	type renameInfo struct {
		Replace       uint32 // BOOLEAN ReplaceIfExists of class FileRenameInformation
		RootDirectory windows.Handle
		NameLength    uint32
		Name          [1]uint16
	}
	var hdr renameInfo
	off := unsafe.Offsetof(hdr.Name)
	buf := make([]uint64, (off+uintptr(len(u)+1)*2+unsafe.Sizeof(hdr)+7)/8) // uint64: the alignment of a HANDLE
	ri := (*renameInfo)(unsafe.Pointer(&buf[0]))
	if replace {
		ri.Replace = 1
	}
	ri.RootDirectory = dir
	ri.NameLength = uint32(len(u) * 2)
	copy(unsafe.Slice((*uint16)(unsafe.Add(unsafe.Pointer(&buf[0]), off)), len(u)), u)
	var iosb windows.IO_STATUS_BLOCK
	size := uint32(off) + uint32(len(u)*2)
	if min := uint32(unsafe.Sizeof(hdr)); size < min {
		size = min
	}
	if err := windows.NtSetInformationFile(h, &iosb, (*byte)(unsafe.Pointer(&buf[0])), size, windows.FileRenameInformation); err != nil {
		return errno(err)
	}
	return nil
}

// ClearAttributes leaves the open file h (opened with FILE_WRITE_ATTRIBUTES) no attribute such as read-only; its times
// stay.
func ClearAttributes(h windows.Handle) error {
	info := struct { // FILE_BASIC_INFO: a time of 0 is left as it is
		CreationTime, LastAccessTime, LastWriteTime, ChangeTime int64
		Attributes, _                                           uint32
	}{Attributes: windows.FILE_ATTRIBUTE_NORMAL}
	return windows.SetFileInformationByHandle(h, windows.FileBasicInfo, (*byte)(unsafe.Pointer(&info)), uint32(unsafe.Sizeof(info)))
}

// DeleteOnClose removes the open file h (opened with DELETE) when its last handle closes, whatever its name is by then.
func DeleteOnClose(h windows.Handle) error {
	del := [4]byte{1} // FILE_DISPOSITION_INFO.DeleteFile
	return windows.SetFileInformationByHandle(h, windows.FileDispositionInfo, &del[0], 1)
}
