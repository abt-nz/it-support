# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The protected folder of support_file_push without dest_path (PROTOCOL.md "Protected upload folder"): the PowerShell command that prepares it
on the PC, and the relay's judgement of what the PC reports. Pure functions, no relay state; only the standard library (the Windows test of
the script imports this module without the server's dependencies)."""
from __future__ import annotations

import functools
import hashlib
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from . import uia

EXEC_TIMEOUT_S = 90  # the script starts no deletion after 20 s of cleaning
ROOT_SUFFIX = " Uploads"
NAME_RE = re.compile(r"u_[0-9a-f]{16}")
ROOT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()-]{0,71}")
# No part ends in a dot or a space, so none is `.` or `..`: the text is the folder it names. prepare.ps1 checks the same pattern.
PROGRAMS_RE = re.compile(r"[A-Za-z]:(?:\\[A-Za-z0-9 ()._-]{0,63}[A-Za-z0-9()_-]){1,4}")
# The Program Files an agent sees plain, the whole value. Any other path the PC reports, with what is below it, is marked as the PC's word.
USUAL_PROGRAMS_RE = re.compile(r"[A-Za-z]:\\Program Files(?: \(x86\))?")
MAX_SDDL = 4096
MAX_ACES = 64
FILE_NAME_MAX = 200  # UTF-16 units; the agent adds 19 characters while it writes, NTFS takes 255
# How an agent unpacks a zip that it pushed here, as SYSTEM through support_exec. The text of support_file_push has it and the Windows test
# (daemon/core/ops/protected_folder_unpack_windows_test.go) runs it as it is, with <path> replaced. New-Item stops the command when the folder
# is there already, so the catch removes only a folder this run made. rd does not enter links (as in protected_folder/prepare.ps1).
UNPACK_COMMAND = (
    "$z='<path>'; $d=\"$z.d\"; $s=\"$env:SystemRoot\\System32\"; $null=New-Item -ItemType Directory $d -ea Stop; "
    "try{& \"$s\\tar.exe\" -xf $z -C $d; if($LASTEXITCODE -ne 0){throw \"tar $LASTEXITCODE\"}; "
    "if(Get-ChildItem -LiteralPath $d -Recurse -Force | Where-Object {[int]$_.Attributes -band 1024}){throw 'link'}}"
    "catch{& \"$s\\cmd.exe\" /d /c rd /s /q $d; throw}; $d")

ATTR_DIRECTORY, ATTR_REPARSE = 0x10, 0x400
SYSTEM, ADMINISTRATORS = "S-1-5-18", "S-1-5-32-544"
TRUSTED_INSTALLER = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
CREATOR_OWNER = "S-1-3-0"
_SID_ALIAS = {"SY": SYSTEM, "BA": ADMINISTRATORS, "CO": CREATOR_OWNER}  # any other alias stays as it is: nobody we trust
FULL = 0x1F01FF
READ_EXECUTE = 0x1200A9
_RIGHTS = {"GA": FULL, "GR": 0x120089, "GW": 0x120116, "GX": 0x1200A0, "FA": FULL, "FR": 0x120089, "FW": 0x120116, "FX": 0x1200A0,
           "RC": 0x20000, "SD": 0x10000, "WD": 0x40000, "WO": 0x80000, "CC": 0x1, "DC": 0x2, "LC": 0x4, "SW": 0x8, "RP": 0x10, "WP": 0x20,
           "DT": 0x40, "LO": 0x80, "CR": 0x100}
_GENERIC = ((0x10000000, FULL), (0x80000000, 0x120089), (0x40000000, 0x120116), (0x20000000, 0x1200A0))
_ACE_FLAGS = {"OI", "CI", "NP", "IO", "ID"}
_SID = r"(?:[A-Z]{2}|S-1-[0-9]{1,15}(?:-[0-9]{1,10}){1,15})"
_SDDL_RE = re.compile(rf"O:({_SID})G:({_SID})D:((?:P|AI|AR)*)((?:\([^()]*\))*)")
_ACE_RE = re.compile(rf"(A|D);((?:[A-Z]{{2}})*);((?:[A-Z]{{2}})+|0x[0-9a-fA-F]{{1,8}});;;({_SID})")
_LINE1_RE = re.compile(r"@@PF1@@(.*?)@@", re.S)
_LINE2_RE = re.compile(r"@@PF2@@([0-9a-fu_,\r\n]*?)@@")


class FolderError(Exception):
    """``code``: protected_folder_refused | protected_folder_failed | protected_folder_timeout. ``path`` and ``sddl``: what was refused (journal).
    ``removed_field``: the journal's ``removed=`` value (``removed_field``).
    ``detail``: the PC's words in the text, between ``message`` and ``tail`` (``agent_message``)."""

    removed_field = "unknown"  # judge sets it from the script's output

    def __init__(self, code: str, message: str, *, reason: str, path: str = "", sddl: str = "", detail: str = "", tail: str = "") -> None:
        super().__init__(f"{code}: {message}{detail}{tail}")
        self.code, self.reason, self.path, self.sddl = code, reason, path, sddl
        self._around = (f"{code}: {message}", detail, tail)

    def agent_message(self, mark: Callable[[str], str]) -> str:
        """The text for an agent: ``str(self)`` with ``mark(detail)`` in place of the detail."""
        head, detail, tail = self._around
        return head + (mark(detail) if detail else "") + tail


@dataclass(frozen=True)
class Names:
    root: str  # the folder below Program Files
    temp: str  # the closed folder the root is made in, before it gets its name
    folder: str  # the session's folder in it


@dataclass(frozen=True)
class Folder:
    path: str
    mode: str  # the language mode PowerShell ran in
    removed: tuple[str, ...]  # old folders the cleaning deleted
    removed_field: str  # the same for the journal, with what the relay does not know


@dataclass(frozen=True)
class Ace:
    allow: bool
    flags: frozenset[str]
    mask: int
    sid: str


def root_name(product: str) -> str:
    """``<brand product> Uploads``. The settings bound the product to ROOT_RE's characters; a trailing dot or space would not survive in Windows.
    The MSI uses it too (msi.py)."""
    return product.rstrip(" .") + ROOT_SUFFIX


def new_names(product: str) -> Names:
    root = root_name(product)
    return Names(root=root, temp=f"{root}.{secrets.token_hex(8)}.tmp", folder=f"u_{secrets.token_hex(8)}")


@functools.lru_cache(maxsize=1)
def script() -> str:
    return uia.minify((Path(__file__).with_name("protected_folder") / "prepare.ps1").read_text(encoding="utf-8"))


def script_sha256() -> str:
    return hashlib.sha256(script().encode("utf-8")).hexdigest()


def build_command(names: Names, live: Iterable[str]) -> str:
    """One line of literals the relay made, each checked, then the fixed script. Nothing from the caller or the PC is in it."""
    live = sorted(set(live))
    if not (ROOT_RE.fullmatch(names.root) and names.root[-1] not in " ." and names.temp.startswith(names.root + ".")
            and re.fullmatch(r"\.[0-9a-f]{16}\.tmp", names.temp[len(names.root):]) and all(NAME_RE.fullmatch(n) for n in (names.folder, *live))):
        raise ValueError("bad folder name")
    quoted = ",".join(f"'{n}'" for n in live)
    command = f"$rn='{names.root}';$tn='{names.temp}';$sn='{names.folder}';$live=@({quoted})\n{script()}"
    if uia.encoded_length(command) > uia.MAX_ENCODED:
        raise ValueError("the command is too long")
    return command


# -- the judgement

def _mask(text: str) -> int | None:
    if text.startswith("0x"):
        mask = int(text, 16)
        for bit, rights in _GENERIC:
            if mask & bit:
                mask = mask & ~bit | rights
        return mask
    mask = 0
    for i in range(0, len(text), 2):
        if text[i:i + 2] not in _RIGHTS:
            return None
        mask |= _RIGHTS[text[i:i + 2]]
    return mask


def parse_sddl(text: str) -> tuple[str, bool, list[Ace]] | None:
    """(owner, protected from inheritance, entries), or None for anything outside the small grammar used here: no DACL, a null DACL, a SACL,
    object, conditional and audit entries, unknown flags or rights."""
    m = _SDDL_RE.fullmatch(text) if len(text) <= MAX_SDDL else None
    if m is None:
        return None
    aces = []
    for raw in re.findall(r"\(([^()]*)\)", m.group(4)):
        a = _ACE_RE.fullmatch(raw)
        if a is None or len(aces) >= MAX_ACES:
            return None
        flags = [a.group(2)[i:i + 2] for i in range(0, len(a.group(2)), 2)]
        mask = _mask(a.group(3))
        if mask is None or not set(flags) <= _ACE_FLAGS or len(set(flags)) != len(flags):
            return None
        aces.append(Ace(a.group(1) == "A", frozenset(flags), mask, _SID_ALIAS.get(a.group(4), a.group(4))))
    return _SID_ALIAS.get(m.group(1), m.group(1)), "P" in m.group(3), aces


def _kind(attributes: int) -> str | None:
    if attributes & ATTR_REPARSE:
        return "link"
    return None if attributes & ATTR_DIRECTORY else "not_a_folder"


def folder_fault(attributes: int, sddl: str) -> str | None:
    """Why the root or the session's folder is not as expected, else None: a real folder, owner SYSTEM or Administrators, inheritance off,
    and exactly two entries: full access for SYSTEM and for Administrators, for the folder, its folders and its files."""
    if why := _kind(attributes):
        return why
    parsed = parse_sddl(sddl)
    if parsed is None:
        return "rights_unreadable"
    owner, protected, aces = parsed
    if owner not in (SYSTEM, ADMINISTRATORS):
        return "owner"
    ok = (protected and len(aces) == 2 and {a.sid for a in aces} == {SYSTEM, ADMINISTRATORS}
          and all(a.allow and a.flags == {"OI", "CI"} and a.mask == FULL for a in aces))
    return None if ok else "rights"


def programs_fault(attributes: int, sddl: str) -> str | None:
    """Why Program Files itself is not as expected, else None. SYSTEM, Administrators and TrustedInstaller may hold any rights; CREATOR OWNER only in
    an inherit-only entry; everybody else at most read and execute, also in an entry that only children inherit. Deny entries take rights away."""
    if why := _kind(attributes):
        return why
    parsed = parse_sddl(sddl)
    if parsed is None:
        return "rights_unreadable"
    owner, _protected, aces = parsed
    trusted = (SYSTEM, ADMINISTRATORS, TRUSTED_INSTALLER)
    if owner not in trusted:
        return "owner"
    for a in aces:
        if not a.allow or a.sid in trusted or (a.sid == CREATOR_OWNER and "IO" in a.flags):
            continue
        if a.mask & ~READ_EXECUTE:
            return "foreign_writer"
    return None


_FAULTS = {"link": "is a link", "not_a_folder": "is not a folder", "owner": "has an unexpected owner", "rights": "has unexpected access rights",
           "rights_unreadable": "has access rights that the relay does not know",
           "foreign_writer": "can be changed by others than SYSTEM, Administrators and Windows itself"}


def usual_folder(folder: str) -> bool:
    """Whether an agent sees the prepared ``folder`` (``<Program Files>\\<root>\\<name>``) plain."""
    return USUAL_PROGRAMS_RE.fullmatch(folder.rsplit("\\", 2)[0]) is not None


def _refused(programs: str, path: str, fault: str, sddl: str) -> FolderError:
    rest = f" on the PC {_FAULTS[fault]}. The file was not uploaded. An administrator should look at that folder; or pass dest_path to choose a folder yourself"
    plain = USUAL_PROGRAMS_RE.fullmatch(programs) is not None  # else the path is the detail, which agent_message marks
    return FolderError("protected_folder_refused", path + rest if plain else "", reason=fault, path=path, sddl=sddl,
                       detail="" if plain else path, tail="" if plain else rest)


def judge(stdout: str, stderr: str, timed_out: bool, names: Names) -> Folder:
    """The prepared folder, or FolderError. Only the shape checked here is taken from the PC. A result line that came before a timeout counts:
    the cleaning runs after it."""
    try:
        return _judge(stdout, stderr, timed_out, names)
    except FolderError as exc:
        exc.removed_field = removed_field(stdout)
        raise


def _judge(stdout: str, stderr: str, timed_out: bool, names: Names) -> Folder:
    m = _LINE1_RE.search(str(stdout or ""))
    if m is None:
        if timed_out:
            raise FolderError("protected_folder_timeout", "the PC did not prepare the protected folder in time. The file was not uploaded", reason="timeout")
        why = " (PowerShell on the PC is restricted and its agent is too old for that)" if uia.clm_blocked(stdout, stderr) else ""
        raise FolderError("protected_folder_failed", f"the PC gave no result for the protected folder{why}. The file was not uploaded; pass dest_path to "
                          "choose a folder yourself", reason="no_result")
    parts = m.group(1).replace("\r", "").replace("\n", "").split("|")
    if len(parts) == 3 and parts[0] == "fail" and re.fullmatch(r"program_files|root|folder", parts[1]) and re.fullmatch(r"[A-Za-z0-9_.,]{0,200}", parts[2]):
        raise FolderError("protected_folder_failed", f"the PC could not prepare the protected folder (step {parts[1]}: {'' if parts[2] else 'unknown'}",
                          reason=f"{parts[1]}:{parts[2]}", detail=parts[2], tail="). The file was not uploaded; pass dest_path to choose a folder yourself")
    bad = FolderError("protected_folder_failed", "the PC sent an unreadable result for the protected folder. The file was not uploaded; pass dest_path to "
                      "choose a folder yourself", reason="bad_result")
    if len(parts) != 9 or parts[0] != "ok" or not re.fullmatch(r"[A-Za-z]{1,32}", parts[1]) or not PROGRAMS_RE.fullmatch(parts[2]):
        raise bad
    programs, root = parts[2], f"{parts[2]}\\{names.root}"
    folder = f"{root}\\{names.folder}"
    for path, check, attributes, sddl in ((programs, programs_fault, parts[3], parts[4]), (root, folder_fault, parts[5], parts[6]),
                                          (folder, folder_fault, parts[7], parts[8])):
        if not re.fullmatch(r"[0-9]{1,10}", attributes):  # '-': the script stopped although the relay sees no fault before this folder
            raise bad
        if fault := check(int(attributes), sddl):
            raise _refused(programs, path, fault, sddl)
    return Folder(folder, parts[1], removed(stdout), removed_field(stdout))


def _report(stdout: str) -> list[str] | None:
    """The entries of the script's removal report, unfiltered; None when there is no readable report."""
    m = _LINE2_RE.search(str(stdout or ""))
    if m is None:
        return None
    text = m.group(1).replace("\r", "").replace("\n", "")
    return text.split(",") if text else []


def removed(stdout: str) -> tuple[str, ...]:
    return tuple(n for n in _report(stdout) or () if NAME_RE.fullmatch(n))[:20]


def removed_field(stdout: str) -> str:
    """``none``, the names, the names and ``unknown`` when the relay left an entry out, or ``unknown`` alone."""
    report = _report(stdout)
    if report is None:
        return "unknown"
    names = removed(stdout)
    return ",".join(names if len(names) == len(report) else (*names, "unknown")) or "none"


# -- the file in the folder

_NAME_BAD = re.compile(r'[<>:"/\\|?*]')
_RESERVED = re.compile(r"(?:con|prn|aux|nul|conin\$|conout\$|com[0-9\u00b9\u00b2\u00b3]|lpt[0-9\u00b9\u00b2\u00b3])\s*(?:\..*)?", re.I | re.S)


def _units(s: str) -> int:
    return len(s.encode("utf-16-le", "surrogatepass")) // 2


def file_name(name: str) -> str:
    """``name`` as one Windows file name: other letters are kept (a program finds its DLLs by name), what Windows does not take becomes ``_``."""
    out = "".join(ch if ch.isprintable() and not _NAME_BAD.match(ch) else "_" for ch in name).strip(" ").rstrip(" .")
    if _units(out) > FILE_NAME_MAX:
        stem, dot, ext = out.rpartition(".")
        ext = dot + ext if dot and stem and _units(ext) <= 16 else ""
        stem = stem if ext else out
        while _units(stem) + _units(ext) > FILE_NAME_MAX:
            stem = stem[:-1]
        out = (stem + ext).rstrip(" .")
    if not out:
        return "upload.bin"
    return "_" + out if _RESERVED.fullmatch(out) else out


def is_inside(folder: str | None, path: str | None) -> bool:
    """Whether ``path``, as the PC answered it, is a file directly in ``folder``. The agent opens exactly the path it answers (cleaned of `.`, `..` and
    `/`), so an equal text is the same folder. Another spelling, a link elsewhere, a short name or a subfolder is not counted."""
    if not folder or not path or not path.startswith(folder + "\\"):
        return False
    leaf = path[len(folder) + 1:]
    return leaf == file_name(leaf)
