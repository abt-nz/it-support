# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Per-operator path scope enforcement for the relay's file storage.

A single canonical check any tool can call before honouring a user-supplied
path.

Three prefixes are user-scoped:

  INBOX_PREFIX  = ("storage", "inbox")
  OUTBOX_PREFIX = ("storage", "outbox")
  TMP_PREFIX    = ("storage", "tmp")

Layout under each prefix:

  /projects/<N>/storage/inbox/<user_uuid>/<file>                — read path
  /projects/<N>/storage/outbox/<user_uuid>/<task_id>/<file>     — write path

The outbox carries a ``<task_id>`` segment so two parallel tasks of the same
operator cannot collide on the same filename, and per-task cleanup is a
single ``rm -rf`` on the task directory.

``storage/files/`` (``FILES_PREFIX``) is the content-addressed file store: no
tool may read, write, promote or echo a path under it — see
``enforce_user_scoped_prefix`` / ``file_map_allows``.

``enforce_user_scoped_prefix`` is independent of the mount being read-only or
read-write — it only validates that the resolved path is inside the
expected per-operator (and optionally per-task) subtree. The caller's identity
is passed directly as ``user_id`` (a canonical UUID string).
"""
from __future__ import annotations

import hashlib
import os
import posixpath
import re
import unicodedata
from pathlib import Path
from typing import Any, Sequence
from uuid import UUID

from . import safe_fs


def _canonical_uuid(value: str) -> str | None:
    """Return the canonical lowercased UUID string or None if invalid.

    ``uuid.UUID`` parses strictly — rejects loose matches like 36 hyphens
    that a naive ``[0-9a-f-]{36}`` regex would accept.
    """
    try:
        return str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None

INBOX_PREFIX: tuple[str, ...] = ("storage", "inbox")
OUTBOX_PREFIX: tuple[str, ...] = ("storage", "outbox")
# Ephemeral artefacts written by one tool and consumed by another. Per-user
# isolation; a sweeper reaps files older than 1 h. Layout:
#   /projects/<N>/storage/tmp/<user_uuid>/<uuid>.<ext>
TMP_PREFIX: tuple[str, ...] = ("storage", "tmp")

# The content-addressed file store (blobs + ``.staging``) — NOT user-scoped and
# NOT reachable by any tool: a blob path is never a user-facing address.
# Deliberately absent from USER_SCOPED_PREFIXES / READABLE_PREFIXES.
FILES_PREFIX: tuple[str, ...] = ("storage", "files")

# Document templates: `storage/doc_templates/<queue>/…`. Shared, not owned by
# an operator — there is no ``<user_id>`` segment — so it does
# NOT belong in ``USER_SCOPED_PREFIXES`` (``_check_no_cross_user_scope`` would
# demand a UUID second segment and reject every path under it).
DOC_TEMPLATES_PREFIX: tuple[str, ...] = ("storage", "doc_templates")

# All per-operator scoped prefixes in the project tree. Any path that
# lands under one of these for a *different* operator must be rejected
# even when the current call's nominal ``prefix=`` argument is some
# other prefix (typically INBOX_PREFIX). This closes a cross-user
# read leak: reader tools called with ``prefix=INBOX_PREFIX, must_be_under_prefix=False``
# previously fell through unconditionally for any non-inbox path,
# including ``storage/outbox/<other_user>/...``.
USER_SCOPED_PREFIXES: tuple[tuple[str, ...], ...] = (INBOX_PREFIX, OUTBOX_PREFIX, TMP_PREFIX)

# Where a READER tool may read FROM.
# Superset of USER_SCOPED_PREFIXES (per-operator isolation still applies to
# those three) plus the shared doc_templates tree.
# Writers keep using USER_SCOPED_PREFIXES / OUTBOX_PREFIX directly — this list
# is read-only semantics, never passed as `prefix=` to an outbox write.
READABLE_PREFIXES: tuple[tuple[str, ...], ...] = USER_SCOPED_PREFIXES + (DOC_TEMPLATES_PREFIX,)


def under_readable_prefix(rel_parts: Sequence[str]) -> bool:
    """True when ``rel_parts`` (a resolved path's parts relative to the
    project root) falls under one of ``READABLE_PREFIXES``."""
    rel_parts = tuple(rel_parts)
    return any(rel_parts[: len(p)] == p for p in READABLE_PREFIXES)


def _is_files_parts(parts: Sequence[str]) -> bool:
    """True when ``parts`` (project-root-relative) starts with ``FILES_PREFIX``.

    NFC + casefold on the compared segments: on Linux the real path is
    case-sensitive, but a host on a case-insensitive filesystem (or an
    NFC/NFD alias) must not turn ``storage/Files`` into a bypass — fail closed
    costs nothing, no legitimate path lives under a casefolded ``storage/files``.
    """
    head = tuple(parts[: len(FILES_PREFIX)])
    if len(head) < len(FILES_PREFIX):
        return False
    return tuple(unicodedata.normalize("NFC", str(p)).casefold() for p in head) == FILES_PREFIX


def file_map_allows(user_id: str | None, resolved: Path) -> bool:
    """Hook: may this caller read ``resolved`` under ``storage/files/``?

    ALWAYS ``False``: the blob store is closed to every tool — fail closed.
    The single place a future signed-map check could plug in; callers must not
    grow a second door.
    """
    return False


def enforce_files_prefix_denied(resolved: Path, project_root: Path, user_id: str | None) -> None:
    """Raise ``ValueError`` if ``resolved`` lies under ``storage/files/`` (the
    content-addressed store, incl. ``.staging``) and ``file_map_allows`` does not admit it.

    ``resolved`` MUST be a real path (``resolve()`` already followed symlinks)
    so a symlink in inbox/tmp pointing into the store is judged by its target.
    A path outside ``project_root`` is not this check's business (the caller's
    containment check owns it) and returns silently.
    ``storage/files`` itself (a directory listing) is refused too.
    """
    try:
        rel_parts = resolved.relative_to(project_root).parts
    except ValueError:
        return
    if ".." in rel_parts:  # defence in depth for a not-yet-resolved path
        rel_parts = tuple(posixpath.normpath("/".join(rel_parts)).split("/"))
    if _is_files_parts(rel_parts) and not file_map_allows(user_id, resolved):
        raise ValueError(
            f"path under {'/'.join(FILES_PREFIX)}/ is not accessible"
        )


def _check_no_cross_user_scope(
    rel_parts: tuple[str, ...],
    user_id: str | None,
) -> None:
    """Reject ``rel_parts`` if it falls under another user's slot in any
    of the platform-wide ``USER_SCOPED_PREFIXES``.

    Called from ``enforce_user_scoped_prefix`` for paths that don't
    match the caller's nominal ``prefix=`` but might still cross into a
    user-scoped neighbour (the cross-user leak vector).
    """
    uid_raw = (user_id or "").strip()
    uid = _canonical_uuid(uid_raw) if uid_raw else None
    for scoped in USER_SCOPED_PREFIXES:
        if rel_parts[: len(scoped)] != scoped:
            continue
        if len(rel_parts) <= len(scoped):
            # Bare ``storage/outbox`` with no user_id segment — shouldn't
            # be reachable after ``resolve(strict=True)`` but ignore
            # safely if it ever happens.
            continue
        path_uid = rel_parts[len(scoped)].lower()
        if uid is None:
            # Access to a user-scoped subtree requires identity. No
            # identity is itself a denial — anonymous access to
            # operator-only space is never legitimate.
            raise ValueError(
                f"path under {'/'.join(scoped)}/<user_id>/ requires a user id"
            )
        if path_uid != uid:
            raise ValueError(
                f"path is outside operator {'/'.join(scoped)} scope"
            )


def enforce_user_scoped_prefix(
    resolved: Path,
    project_root: Path,
    user_id: str | None,
    *,
    prefix: Sequence[str],
    require_task_id: bool = False,
    must_be_under_prefix: bool = False,
) -> None:
    """Raise ``ValueError`` if ``resolved`` violates per-operator isolation.

    Read-path semantics (default): paths OUTSIDE ``prefix`` are still
    checked against ``USER_SCOPED_PREFIXES`` to block cross-user
    leaks (a reader called with ``prefix=INBOX_PREFIX`` must not silently
    let through ``storage/outbox/<other_user>/...``). Paths outside ALL
    user-scoped prefixes (e.g. ``runtime/foo`` or ``shared/templates/x``)
    return silently.

    Write-path semantics: pass ``must_be_under_prefix=True`` to also reject
    any path that does NOT live under ``prefix``. Use this for write tools
    that must land their output strictly in ``OUTBOX_PREFIX``.

    ``storage/files/`` (the content-addressed store, incl. ``.staging``) is refused
    unconditionally — see :func:`enforce_files_prefix_denied`.

    Inside the prefix:

      * ``user_id`` MUST be a valid UUID.
      * The first path segment AFTER the prefix MUST equal that UUID.
      * If ``require_task_id`` is True, the second segment AFTER the prefix
        MUST exist and be non-empty (a real ``<task_id>``); the third+
        segments are the ``<filename>`` (may include subdirectories).
    """
    prefix_parts = tuple(prefix)
    # storage/files/ is closed to every tool whatever ``prefix`` /
    # ``must_be_under_prefix`` say — checked FIRST so no branch below can let a
    # blob path through.
    enforce_files_prefix_denied(resolved, project_root, user_id)
    try:
        rel_parts = resolved.relative_to(project_root).parts
    except ValueError:
        if must_be_under_prefix:
            raise ValueError(
                f"path is outside project root; expected under "
                f"{'/'.join(prefix_parts)}/<user_id>/"
            )
        return
    if rel_parts[: len(prefix_parts)] != prefix_parts:
        # Not under the nominal prefix — but may still cross another
        # user's slot. The cross-user check raises on mismatch and
        # returns silently for paths outside every scoped prefix.
        _check_no_cross_user_scope(rel_parts, user_id)
        if must_be_under_prefix:
            raise ValueError(
                f"path is outside operator {'/'.join(prefix_parts)} scope"
            )
        return
    uid_raw = (user_id or "").strip()
    if not uid_raw:
        raise ValueError(
            f"a user id is required for {'/'.join(prefix_parts)}-scoped paths"
        )
    uid = _canonical_uuid(uid_raw)
    if uid is None:
        raise ValueError("user id is not a valid UUID")
    if len(rel_parts) <= len(prefix_parts):
        raise ValueError(
            f"path under {'/'.join(prefix_parts)}/ must include operator user_id segment"
        )
    path_uid = rel_parts[len(prefix_parts)].lower()
    if path_uid != uid:
        raise ValueError(
            f"path is outside operator {'/'.join(prefix_parts)} scope"
        )
    if require_task_id:
        task_pos = len(prefix_parts) + 1
        if len(rel_parts) <= task_pos:
            raise ValueError(
                f"path under {'/'.join(prefix_parts)}/<user_id>/ must include "
                f"a <task_id> segment"
            )
        if not rel_parts[task_pos].strip():
            raise ValueError(
                f"<task_id> segment under {'/'.join(prefix_parts)}/<user_id>/ "
                f"must be non-empty"
            )
        if len(rel_parts) <= task_pos + 1:
            raise ValueError(
                f"path under {'/'.join(prefix_parts)}/<user_id>/<task_id>/ "
                f"must include a filename"
            )


_DEFAULT_TMP_EXT_ALLOWLIST: frozenset[str] = frozenset({
    "pdf",
    "doc", "docx", "rtf", "odt",
    "xls", "xlsx", "ods", "csv",
    "ppt", "pptx", "odp",
    "png", "jpg", "jpeg", "webp", "heic", "tif", "tiff", "gif", "bmp",
    "txt", "md", "json", "xml", "vtt",
})


def save_tmp_bytes(
    *,
    content: bytes,
    ext: str,
    instance: str,
    user_id: str,
    projects_root: Path,
    allowlist: frozenset[str] | None = None,
) -> Path:
    """Write ``content`` to a per-user ephemeral tmp slot, return path.

    Layout: ``<projects_root>/<instance>/storage/tmp/<user_uuid>/<uuid>.<ext>``.

    The file is sweeper-managed. Caller MUST NOT rely on the file existing past
    the chain that consumes it.

    Inputs (all validated):
      * ``instance`` — digits only.
      * ``user_id`` — canonical UUID.
      * ``ext`` — lowercased, alnum only, member of ``allowlist`` (default
        ``_DEFAULT_TMP_EXT_ALLOWLIST``). The LLM does NOT supply the filename
        stem; that's a UUID.

    Returns ``Path`` to the written file (caller can pass as ``file_path``
    to a format tool). Raises ``ValueError`` on any validation failure.
    """
    project_num_raw = (instance or "").strip()
    if not project_num_raw.isdigit() or not (1 <= len(project_num_raw) <= 10):
        raise ValueError("instance is required (digits only)")
    user_uuid = _canonical_uuid((user_id or "").strip())
    if user_uuid is None:
        raise ValueError("user_id is required (canonical UUID)")
    ext_clean = (ext or "").strip().lower().lstrip(".")
    if not ext_clean or not ext_clean.isalnum():
        raise ValueError("ext must be a non-empty alphanumeric string")
    if ext_clean not in (allowlist or _DEFAULT_TMP_EXT_ALLOWLIST):
        raise ValueError(f"ext {ext_clean!r} is not in the tmp allowlist")
    from uuid import uuid4
    # ``projects_root/<N>`` is the trusted mount; everything below it is walked ``O_NOFOLLOW`` by fd. ``storage/tmp`` is
    # writable by the dedicated runner uid (it can swap ``tmp/<user>`` for a link at any moment), and a by-path
    # ``write_bytes`` after a ``resolve()`` + containment check follows that link into another instance's tree.
    project_root = (projects_root / project_num_raw).resolve()
    project_root.mkdir(parents=True, exist_ok=True)  # the trusted mount (root-owned levels), never a runner-writable one
    name = f"{uuid4().hex}.{ext_clean}"
    try:
        safe_fs.write_atomic_beneath(project_root, *TMP_PREFIX, user_uuid, name, data=content)
    except OSError as exc:
        raise ValueError(f"cannot write the tmp slot ({exc.__class__.__name__})") from None
    return project_root.joinpath(*TMP_PREFIX, user_uuid, name)


def _inside_path(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# No-follow reads of a user-supplied project path (tools that see the whole ``/projects`` mount).
#
# ``resolve(strict=True)`` + ``enforce_*`` on the resolved path + a LATER ``read_bytes()`` of that path checks one walk
# and reads another: the dedicated runner uid can rewrite ``storage/{tmp,outbox,files}`` and swap a parent directory for
# a link between the two (the bytes then go to a chosen mail recipient / SFTP host / Drive, e.g. another instance's
# ``.env``). The fix is one shape for every reader: PARSE the path into project-relative literal components
# (:func:`parse_project_parts`, no ``resolve``), enforce scope on those components (``enforce_user_scoped_prefix`` /
# ``under_readable_prefix`` are lexical), and read through ``safe_fs`` (every component ``O_NOFOLLOW``, one fd).
# A link anywhere on the way is refused, never followed.
# ---------------------------------------------------------------------------


def parse_project_parts(file_path: str, *, bases: Sequence[Path]) -> tuple[str, ...]:
    """Project-relative literal components of *file_path*, lexically. An absolute path must start with one of *bases*
    (each spelling of the project root, as written, in that order); a
    relative one is project-relative. ``..`` and the project root itself are refused. Raises ``ValueError`` when no
    base contains it. No filesystem access."""
    raw = str(file_path)
    if os.path.isabs(raw):
        for base in bases:
            try:
                return safe_fs.split_beneath(base, raw)
            except ValueError:
                continue
        raise ValueError("path is outside the project")
    return safe_fs.split_beneath(Path("/"), "/" + raw)


class ScopedFile:
    """A validated regular file inside a project: ``project_root`` (trusted mount) plus literal ``parts``. Every
    :meth:`stat` / :meth:`read_bytes` walks the parts with ``O_NOFOLLOW`` (``safe_fs.open_file_beneath``) and works on the
    fd, so a link planted after validation is refused instead of followed. Duck-types the bits of ``Path`` the readers
    use (``name`` / ``suffix`` / ``stat`` / ``read_bytes`` / ``relative_to`` / ``str``).

    Deliberately NOT ``os.PathLike`` (no ``__fspath__``): ``open(scoped)``, ``shutil.copy(scoped, ...)`` or a library
    call would re-open the literal path and bring the check-then-use race back; they fail loudly with ``TypeError``
    instead. Read through :meth:`read_bytes` / :meth:`stat`, or an fd from ``safe_fs.open_file_beneath``."""

    __slots__ = ("project_root", "parts")

    def __init__(self, project_root: Path, parts: Sequence[str]) -> None:
        self.project_root = Path(project_root)
        self.parts = safe_fs.check_parts(parts)

    @property
    def path(self) -> Path:
        """The LITERAL path (display / logging / lexical scope checks only; never open it)."""
        return self.project_root.joinpath(*self.parts)

    @property
    def name(self) -> str:
        return self.parts[-1]

    @property
    def suffix(self) -> str:
        return Path(self.parts[-1]).suffix

    def relative_to(self, base: Any) -> Path:
        return self.path.relative_to(base)

    def __str__(self) -> str:
        return str(self.path)

    def __repr__(self) -> str:
        return f"ScopedFile({str(self.path)!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, ScopedFile):
            return self.path == other.path
        if isinstance(other, Path):
            return self.path == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.path)

    def _open(self) -> int:
        return safe_fs.open_file_beneath(self.project_root, *self.parts)

    def verify(self) -> "ScopedFile":
        """The file exists and is a regular file reached through no link. Raises ``FileNotFoundError`` (missing) or
        ``ValueError`` (a link on the way, a directory, a special file). Returns *self*."""
        try:
            fd = self._open()
        except FileNotFoundError:
            raise
        except OSError as exc:
            import errno as _errno

            if exc.errno in (_errno.ELOOP, _errno.ENOTDIR, _errno.EINVAL, _errno.EISDIR):
                raise ValueError("must point to a regular file reached through no symlink") from None
            raise
        os.close(fd)
        return self

    def is_file(self) -> bool:
        """True when the file is still there as a regular file reached through no link (opens and closes it)."""
        try:
            self.verify()
        except (OSError, ValueError):
            return False
        return True

    def exists(self) -> bool:
        return self.is_file()

    def stat(self) -> os.stat_result:
        fd = self._open()
        try:
            return os.fstat(fd)
        finally:
            os.close(fd)

    def open(self, mode: str = "rb") -> Any:
        """A binary file object over ONE no-follow fd (``with sf.open() as fh``). Read-only."""
        if mode != "rb":
            raise ValueError("ScopedFile is read-only: mode must be 'rb'")
        return os.fdopen(self._open(), "rb")

    def read_bytes(self, *, max_bytes: int | None = None) -> bytes:
        """The bytes, through ONE no-follow fd. *max_bytes*: a larger file raises ``ValueError`` (the cap is enforced on
        the bytes read, not on an earlier ``stat``: the size can change in between)."""
        fd = self._open()
        try:
            try:
                return safe_fs.read_fd(fd, max_bytes=max_bytes)
            except OSError as exc:
                import errno as _errno

                if exc.errno == _errno.EFBIG:
                    raise ValueError(f"file is larger than {max_bytes} bytes") from None
                raise
        finally:
            os.close(fd)


# ---------------------------------------------------------------------------
# Promote a tool-produced ephemeral file (tmp slot) into the per-task
# outbox so a client can attach it. Only attachments from
# ``<storage_root>/outbox/<user>/<task>/...`` are served (re-validated on send).
# ---------------------------------------------------------------------------

# Leading-byte signatures for the allowed media families. Stdlib-only (no
# libmagic dep: python-magic is the upgrade path if this
# allowlist grows). A declared MIME from the producing tool is NOT
# trusted for a security decision; the file's own bytes are sniffed here.
_MAGIC_FAMILIES: tuple[tuple[bytes, str], ...] = (
    (b"%PDF", "pdf"),
    (b"\x89PNG\r\n\x1a\n", "image"),
    (b"\xff\xd8\xff", "image"),          # JPEG
    (b"GIF87a", "image"), (b"GIF89a", "image"),
    (b"RIFF", "riff"),                    # WAV / AVI / WEBP — disambiguated below
    (b"II*\x00", "image"), (b"MM\x00*", "image"),  # TIFF (BMP handled separately — 2-byte 'BM' is too weak)
    (b"PK\x03\x04", "office"),            # ZIP / OOXML (docx/xlsx/pptx)
    (b"ID3", "audio"),                    # MP3 w/ ID3v2 (raw frame-sync handled below)
    (b"OggS", "audio"),                   # OGG
    (b"fLaC", "audio"),                   # FLAC
    (b"\x1a\x45\xdf\xa3", "video"),       # Matroska / WebM
)

# Families a client is allowed to forward. `riff` resolves to image/audio/video.
_ALLOWED_FAMILIES = frozenset({"pdf", "image", "audio", "video", "office", "text"})

# Extensions treated as text (no magic header) — accepted iff the first chunk
# decodes as UTF-8.
_TEXT_EXTS = frozenset({"txt", "log", "md", "csv", "tsv", "json", "yaml", "yml", "xml", "html", "htm"})

# Extension → EXPECTED media family. The byte-sniffed family must MATCH the
# extension's expected family (anti-spoofing: ZIP bytes named report.pdf are
# rejected, not silently delivered). OOXML/ZIP all share the PK header and
# cannot be told apart by leading bytes, so doc(x)/xls(x)/ppt(x)/odt/ods/odp
# all map to one "office" equivalence class. Unknown extensions fall back to
# pure family-membership (see promote_to_outbox).
_FAMILY_BY_EXT: dict[str, str] = {
    "pdf": "pdf",
    "png": "image", "jpg": "image", "jpeg": "image", "gif": "image",
    "webp": "image", "bmp": "image", "tif": "image", "tiff": "image", "heic": "image",
    "mp3": "audio", "wav": "audio", "ogg": "audio", "flac": "audio", "m4a": "audio", "aac": "audio",
    "mp4": "video", "webm": "video", "mkv": "video", "avi": "video", "mov": "video", "m4v": "video",
    "doc": "office", "docx": "office", "xls": "office", "xlsx": "office",
    "ppt": "office", "pptx": "office", "odt": "office", "ods": "office", "odp": "office",
    "txt": "text", "log": "text", "md": "text", "csv": "text", "tsv": "text",
    "json": "text", "yaml": "text", "yml": "text", "xml": "text", "html": "text", "htm": "text",
}

_PROMOTE_CHUNK = 256 * 1024


def _sniff_family(head: bytes, *, ext: str, src_size: int) -> str | None:
    """Best-effort media family from leading bytes (+ extension for text /
    RIFF disambiguation). Returns a family in ``_ALLOWED_FAMILIES`` or None."""
    # BMP — the bare 2-byte 'BM' admits any text starting "BM…", so validate the
    # little-endian file-size field at offset 2 against the real size.
    if head.startswith(b"BM"):
        if len(head) >= 6:
            import struct
            declared = struct.unpack_from("<I", head, 2)[0]
            if declared == src_size:
                return "image"
        return None
    for sig, fam in _MAGIC_FAMILIES:
        if head.startswith(sig):
            if fam == "riff":
                # RIFF container: bytes 8..12 tag tells WAVE/AVI/WEBP.
                tag = head[8:12]
                if tag == b"WAVE":
                    return "audio"
                if tag == b"AVI ":
                    return "video"
                if tag == b"WEBP":
                    return "image"
                return None
            return fam
    # MPEG-audio frame sync: 0xFF followed by 0b111xxxxx (top 3 bits set) —
    # covers ID3-less MP3 streams across ALL layers/versions, incl. MPEG-2/2.5
    # telephony recordings whose first frame is e.g. 0xFF 0xE3 (the literal
    # bytes a live Asterisk out-…mp3 starts with). JPEG's 0xFF 0xD8 fails the
    # mask (0xD8 & 0xE0 == 0xC0), so no collision with the image check above.
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return "audio"
    # ISO-BMFF (MP4 / M4A / MOV): '....ftyp' with size prefix.
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand[:3] in (b"M4A", b"M4B"):
            return "audio"
        return "video"
    # Text fallback — no binary signature; accept only declared text extensions
    # that decode as UTF-8. An INCREMENTAL decoder (final=False) tolerates a
    # multibyte codepoint split across the 64-byte head boundary (common on a
    # Cyrillic-heavy content) while still rejecting genuinely invalid bytes.
    if ext in _TEXT_EXTS:
        import codecs
        try:
            codecs.getincrementaldecoder("utf-8")().decode(head, final=False)
            return "text"
        except UnicodeDecodeError:
            return None
    return None


def _safe_outbox_filename(name: str, *, content_hash8: str, fallback: str = "file") -> str:
    """Sanitise an arbitrary (operator/remote-origin) filename into a single
    outbox segment, appending an 8-hex content hash to avoid same-name
    collisions within one task. Unicode is NFC-normalised then path-separators,
    control chars and leading dots are stripped (Path(...).name + joinpath at
    the call site make traversal impossible regardless)."""
    raw = unicodedata.normalize("NFC", str(name or "")).replace("\\", "/")
    base = Path(raw).name  # drop any directory components
    base = "".join(ch for ch in base if ch.isprintable() and ch not in "/\x00")
    base = base.strip().strip(".")
    if not base:
        base = fallback
    stem = Path(base).stem or fallback
    ext = Path(base).suffix
    ext = re.sub(r"[^.0-9A-Za-z]+", "", ext)[:16]
    return f"{stem[:100]}_{content_hash8}{ext}"


def _rel_under_storage(src: str) -> str | None:
    """Extract the ``<sub>/<user>/<file>`` tail under a ``storage/`` marker, so
    a path from another container's mount (``/projects/<N>/storage/tmp/...``)
    rebases onto this process's ``storage_root``. Returns None if no marker."""
    norm = posixpath.normpath(str(src or "").strip().replace("\\", "/"))
    marker = "storage/"
    idx = norm.rfind("/" + marker)
    if idx >= 0:
        return norm[idx + 1 + len(marker):]
    if norm.startswith(marker):
        return norm[len(marker):]
    return None


def _src_touches_files(rel: str, abs_src: Path | None, storage_root: Path) -> bool:
    """True when a delivery source names or resolves into the content-addressed store.

    ``rel`` is the tail after the ``storage/`` marker; ``abs_src`` the real
    path (when already resolved). Both are judged so neither a literal
    ``files/ab/cd/<sha>.pdf`` nor a symlink that lands there gets through —
    the model must not be able to deliver another user's blob by guessing a sha.
    """
    if _is_files_parts(("storage", *rel.split("/"))):
        return True
    if abs_src is None:
        return False
    try:
        tail = abs_src.relative_to(Path(storage_root).resolve()).parts
    except (OSError, RuntimeError, ValueError):
        return False
    return _is_files_parts(("storage", *tail))


def _media_family_reason(head: bytes, *, ext: str, size: int) -> str | None:
    """``None`` when the leading bytes sniff to a family may be forwarded AND
    the extension (when it maps to one) agrees. Otherwise the refusal reason.

    Anti-spoofing: ZIP bytes named ``report.pdf`` are rejected, not silently
    delivered. Unknown extensions fall back to pure family membership.

    Shared by :func:`promote_to_outbox` (post-copy bytes) and
    :func:`adopt_outbox_file` (eager head read) so both delivery doors apply ONE
    media policy — a second copy is how a family ends up accepted at one door
    and refused at the other.
    """
    family = _sniff_family(head, ext=ext, src_size=size)
    if family not in _ALLOWED_FAMILIES:
        return f"content family not allowed (sniffed={family!r}, ext={ext!r})"
    expected = _FAMILY_BY_EXT.get(ext)
    if expected is not None and family != expected:
        return (
            f"content family {family!r} does not match extension .{ext} "
            f"(expected {expected!r})"
        )
    return None


def promote_to_outbox(
    *,
    src: str | Path,
    storage_root: Path,
    user_id: str,
    task_id: str,
    max_bytes: int,
    original_name: str | None = None,
    declared_sha256: str | None = None,
) -> dict[str, Any]:
    """Copy a tool-produced tmp file into the per-task outbox. Mount-agnostic.

    ``storage_root`` directly contains ``tmp/`` and ``outbox/`` (a caller
    inside a container passes ``/storage``; a server would pass ``/projects/<N>/storage``).
    ``src`` may carry another container's prefix (``/projects/<N>/storage/tmp/
    <user>/<f>``) — it is rebased under ``storage_root`` via the ``storage/``
    marker. ``user_id`` / ``task_id`` are SERVER-side identity (never the LLM's).

    Security (fail-closed → returns ``ok=False`` + ``reason``, never raises for
    an expected rejection so the caller degrades to a text-only reply):
      - user_id canonical UUID; task_id a single non-empty segment.
      - resolved src under ``<storage_root>/tmp/<user_id>/`` (resolve(strict=
        True) + is_relative_to closes symlink / ``..`` / cross-user).
      - manual chunked copy to ``<dest>.part`` then ``os.replace`` (atomic; a
        fresh inode — never a hardlink that a still-running writer could rewrite
        post-validation = TOCTOU).
      - size in (0, max_bytes]; 0-byte skipped (an empty attachment is useless).
      - leading bytes sniff to an allowed media family (declared MIME untrusted).
      - if ``declared_sha256`` given, the COPY's sha256 must match — catches a
        torn read if the source was swapped mid-copy.

    Returns ``{ok, outbox_path|None, reason}``. ``outbox_path`` is the actual
    filesystem path under ``storage_root`` (== the canonical ``/storage/
    outbox/<user>/<task>/<file>`` form when storage_root is ``/storage``).
    """
    def _fail(reason: str) -> dict[str, Any]:
        return {"ok": False, "outbox_path": None, "reason": reason}

    user_uuid = _canonical_uuid(str(user_id or ""))
    if user_uuid is None:
        return _fail("user_id is not a canonical UUID")
    tid = str(task_id or "").strip()
    if not tid or "/" in tid or tid in (".", "..") or "\x00" in tid:
        return _fail("task_id must be a single non-empty path segment")

    rel = _rel_under_storage(str(src))
    if not rel:
        return _fail(
            "src is not a storage path; a file on a remote host cannot be sent "
            "- download it to storage first or include its content in the reply"
        )
    storage_root = Path(storage_root)
    if _src_touches_files(rel, None, storage_root):
        return _fail("src is under storage/files (content-addressed file store)")
    tmp_user_root = (storage_root / "tmp" / user_uuid)
    try:
        abs_src = (storage_root / rel).resolve(strict=True)
        tmp_user_root_r = tmp_user_root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        return _fail(f"src does not resolve: {exc}")
    if _src_touches_files(rel, abs_src, storage_root):
        return _fail("src is under storage/files (content-addressed file store)")
    if not _inside_path(abs_src, tmp_user_root_r):
        return _fail("src escapes the operator's tmp slot")
    if not abs_src.is_file():
        return _fail("src is not a regular file")

    try:
        src_size = abs_src.stat().st_size
    except OSError as exc:
        return _fail(f"cannot stat src: {exc}")
    if src_size == 0:
        return _fail("src is a 0-byte file")
    if src_size > max_bytes:
        return _fail(f"src exceeds max_bytes={max_bytes}")

    ext = abs_src.suffix.lower().lstrip(".")
    outbox_dir = storage_root / "outbox" / user_uuid / tid
    try:
        outbox_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _fail(f"cannot create outbox dir: {exc}")

    # Manual chunked copy to a .part sidecar: computes the content hash (for
    # the collision-safe name AND the torn-read check) and breaks the inode.
    digest = hashlib.sha256()
    written = 0
    head = b""
    part = outbox_dir / f".promote-{user_uuid}-{os.getpid()}.part"
    try:
        with open(abs_src, "rb") as rf, open(part, "wb") as wf:
            while True:
                chunk = rf.read(_PROMOTE_CHUNK)
                if not chunk:
                    break
                if not head:
                    head = chunk[:64]
                written += len(chunk)
                if written > max_bytes:
                    raise ValueError("src grew past max_bytes during copy")
                digest.update(chunk)
                wf.write(chunk)
    except (OSError, ValueError) as exc:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        return _fail(f"copy failed: {exc}")

    if written == 0:
        part.unlink(missing_ok=True)
        return _fail("src became empty during copy")

    media_reason = _media_family_reason(head, ext=ext, size=written)
    if media_reason is not None:
        part.unlink(missing_ok=True)
        return _fail(media_reason)

    hexdigest = digest.hexdigest()
    if declared_sha256 and hexdigest.lower() != str(declared_sha256).lower():
        part.unlink(missing_ok=True)
        return _fail("post-copy sha256 mismatch (torn read or swapped source)")

    safe_name = _safe_outbox_filename(
        original_name or abs_src.name, content_hash8=hexdigest[:8]
    )
    dest = outbox_dir / safe_name
    try:
        os.replace(part, dest)  # atomic within the same dir
    except OSError as exc:
        part.unlink(missing_ok=True)
        return _fail(f"atomic rename failed: {exc}")

    return {"ok": True, "outbox_path": str(dest), "reason": ""}


# ---------------------------------------------------------------------------
# Adopt a file a tool ALREADY wrote into the operator's outbox as a delivery,
# without a second copy. The tmp→outbox promote above cannot serve that case:
# its ``src`` must be under ``tmp/<user>/``, so a file a writer tool put into the
# outbox would be refused with "src escapes the operator's tmp slot".
# ---------------------------------------------------------------------------


def claims_outbox_scope(src: str | Path) -> bool:
    """True when *src* presents itself as a path under a ``storage/outbox/``
    segment — the routing question a delivery door asks BEFORE validating:
    promote it from tmp, or adopt it in place? Says nothing about ownership or
    existence; :func:`adopt_outbox_file` decides those.
    """
    rel = _rel_under_storage(str(src))
    return bool(rel) and rel.split("/", 1)[0] == OUTBOX_PREFIX[1]


def adopt_outbox_file(
    *,
    src: str | Path,
    storage_root: Path,
    user_id: str,
    max_bytes: int,
) -> dict[str, Any]:
    """Accept a file already inside the operator's outbox as a delivery.

    Same ``{ok, outbox_path, reason}`` contract as :func:`promote_to_outbox`
    and the same fail-closed style (an expected rejection returns, never
    raises). Mount-agnostic in the same way: ``src`` may carry another
    container's prefix (``/projects/<N>/storage/outbox/...``) and is rebased
    under ``storage_root`` through the ``storage/`` marker.

    Checks: canonical ``user_id``; ``resolve(strict=True)`` inside
    ``<storage_root>/outbox/<user_id>/`` (closes symlink / ``..`` /
    cross-user); the canonical ``<user>/<task>/<file>`` depth; a regular file;
    size in ``(0, max_bytes]``; and the SAME media policy as the promote path
    via an eager read of the leading bytes.

    NO copy: the file is already the canonical artefact a client serves, and a
    copy would only orphan a second one under a hashed name. The TOCTOU
    reasoning differs from promote's accordingly — there is no fresh inode
    here, but the file sits in the run owner's OWN outbox and the client
    re-opens + re-validates it against that same operator scope before
    sending, so the worst a swapped source can do is deliver the operator's
    own other bytes to the operator.

    Scoped to the operator, NOT to one ``task_id``, deliberately: the outbox
    ``<task>`` segment is whatever task id the WRITING tool saw, and that id
    comes from more than one namespace. A task equality check would refuse
    legitimate files and secure nothing the user check does not already.
    """
    def _fail(reason: str) -> dict[str, Any]:
        return {"ok": False, "outbox_path": None, "reason": reason}

    user_uuid = _canonical_uuid(str(user_id or ""))
    if user_uuid is None:
        return _fail("user_id is not a canonical UUID")

    rel = _rel_under_storage(str(src))
    if not rel:
        return _fail(
            "src is not a storage path; a file on a remote host cannot be sent "
            "- download it to storage first or include its content in the reply"
        )
    storage_root = Path(storage_root)
    if _src_touches_files(rel, None, storage_root):
        return _fail("src is under storage/files (content-addressed file store)")
    outbox_user_root = storage_root / "outbox" / user_uuid
    try:
        abs_src = (storage_root / rel).resolve(strict=True)
        outbox_user_root_r = outbox_user_root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        return _fail(f"src does not resolve: {exc}")
    if _src_touches_files(rel, abs_src, storage_root):
        return _fail("src is under storage/files (content-addressed file store)")
    if not _inside_path(abs_src, outbox_user_root_r):
        return _fail("src escapes the operator's outbox slot")
    tail = abs_src.relative_to(outbox_user_root_r).parts
    if len(tail) < 2:
        return _fail("src is not an outbox <user>/<task>/<file> path")
    if not abs_src.is_file():
        return _fail("src is not a regular file")

    try:
        size = abs_src.stat().st_size
    except OSError as exc:
        return _fail(f"cannot stat src: {exc}")
    if size == 0:
        return _fail("src is a 0-byte file")
    if size > max_bytes:
        return _fail(f"src exceeds max_bytes={max_bytes}")

    try:
        with open(abs_src, "rb") as rf:
            head = rf.read(_PROMOTE_CHUNK)[:64]
    except OSError as exc:
        return _fail(f"cannot read src: {exc}")

    media_reason = _media_family_reason(
        head, ext=abs_src.suffix.lower().lstrip("."), size=size
    )
    if media_reason is not None:
        return _fail(media_reason)

    return {"ok": True, "outbox_path": str(abs_src), "reason": ""}


__all__ = [
    "INBOX_PREFIX",
    "OUTBOX_PREFIX",
    "TMP_PREFIX",
    "FILES_PREFIX",
    "DOC_TEMPLATES_PREFIX",
    "USER_SCOPED_PREFIXES",
    "READABLE_PREFIXES",
    "USER_ID_HEADER",
    "under_readable_prefix",
    "enforce_user_scoped_prefix",
    "enforce_files_prefix_denied",
    "file_map_allows",
    "save_tmp_bytes",
    "promote_to_outbox",
    "adopt_outbox_file",
    "claims_outbox_scope",
    "ABS_STORAGE_ROOT",
    "remap_storage_root_path",
]


# Container mount of <project>/storage (./storage:/storage). Clients spell paths
# this way; the server sees the same tree as <project_root>/storage.
ABS_STORAGE_ROOT = "/storage"


def remap_storage_root_path(raw: str) -> str:
    """``/storage/outbox/u/t/f.pdf`` (absolute spelling) ->
    ``storage/outbox/u/t/f.pdf`` (project-relative).

    Only an ABSOLUTE path whose first segment is exactly ``storage`` matches;
    ``/storagefoo/x``, a bare ``/storage``, relative and other absolute paths
    come back unchanged. ``..`` is deliberately NOT normalised: the caller joins
    the result to ``project_root`` and still runs ``resolve(strict)`` +
    ``_inside`` + ``enforce_user_scoped_prefix``, so this adds no reach.
    """
    if not isinstance(raw, str):
        return raw
    s = raw.strip()
    if s.startswith(ABS_STORAGE_ROOT + "/"):
        return s[1:]
    return raw
