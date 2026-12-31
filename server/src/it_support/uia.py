# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""support_ui_find / support_ui_act, phase 1: UI Automation through a vetted PowerShell script run by the existing `exec` op
(run_as=user, so it sees the user's desktop). Pure functions, no relay state.

``build_command`` turns (op, args) into the exec command: ONE base64 JSON literal followed by the fixed script
(``uia/uia.ps1``, package data); nothing the model supplied is spliced into code. ``parse_output`` reads the single
``@@UIA@@<json>`` line the script prints. ``to_monitor`` turns a UI Automation rectangle into monitor pixels ready for
support_click (undoing the DPI virtualisation of a DPI-unaware powershell.exe when the script could not switch it off).
``script(op, action)`` is the part of the script that this op, and for act this action, needs.

The same script's ``check`` part is the field check of support_type (check=true) and support_steps: ``check_command``, ``parse_check`` and
``slow_hash``, by which the PC compares a field with a text it does not get. Its ``window`` part is the window check of support_click and
support_steps (``window``): ``window_command`` and ``parse_window``."""
from __future__ import annotations

import base64
import functools
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from . import pcjson
from .surrogates import replace_surrogates

MARKER = "@@UIA@@"
# find: the windows (no `window`) or the controls of one; check: the field check, and window: the window check, each with its own command
OPS = ("find", "act", "check", "window")
ACTIONS = ("invoke", "toggle", "select", "expand", "collapse", "focus", "activate")  # activate: the window itself, not a control
STATES = ("on", "off")
CONTROL_TYPE_MAX = 32  # an ASCII word (mcp_tools); cut here too, so that the longest command is a known one
ARG_STRING_MAX = 100  # window / name / automation_id (a Cyrillic char is 2 bytes of the JSON, 4/3 of that in base64)
ARG_KEYS = ("window", "name", "control_type", "automation_id", "limit", "timeout_s", "action", "state", "index", "hidden")

# powershell.exe gets the whole wrapper (the daemon's psWrap: prelude + try/catch around the command as one single-quoted literal)
# as UTF-16LE base64 on its command line; Windows takes 32767 characters. WRAP_OVERHEAD is deliberately below the
# wrapper's size: the 2767 characters above MAX_ENCODED cover the rest (the daemon keeps its wrapper under 1700 characters).
WRAP_OVERHEAD = 800
MAX_ENCODED = 30000

CAP_WINDOWS = 50
CAP_ELEMENTS = 100
CAP_LIST = 50  # any other list (titles, candidates, near, patterns)
CAP_STRING = 256
WALK_NODES = 3000  # of one walk in uia.ps1: no count of controls can be larger

# The words of System.Windows.Automation that uia.ps1 can print: an agent gets these as they are, any other word as "?".
CONTROL_TYPES = frozenset((
    "Button Calendar CheckBox ComboBox Custom DataGrid DataItem Document Edit Group Header HeaderItem Hyperlink Image List ListItem Menu MenuBar "
    "MenuItem Pane ProgressBar RadioButton ScrollBar Separator Slider Spinner SplitButton StatusBar Tab TabItem Table Text Thumb TitleBar ToolBar "
    "ToolTip Tree TreeItem Window").split())
WINDOW_STATES = frozenset(("normal", "maximized", "minimized"))
PATTERN_NAMES = frozenset((
    "Dock ExpandCollapse Grid GridItem Invoke ItemContainer MultipleView RangeValue Scroll ScrollItem Selection SelectionItem SynchronizedInput "
    "Table TableItem Text Toggle Transform Value VirtualizedItem Window").split())
ACTIVATE_HOW = frozenset(("already", "raised", "restored", "minimized_and_restored"))  # uia.ps1 `how`: the way the window came to the front
PAGE_STATES = frozenset(("woken", "not_visible"))  # uia.ps1 `page`: the web page of a Chromium window appeared during the call / did not appear

# -- the field check
CHECK_ARG_KEYS = ("x", "y", "vw", "name", "automation_id", "wait", "id", "salt", "rounds", "hash", "spaces")
CHECK_ROUNDS = 100000  # of PBKDF2: the largest count measured within 0.5 s (p95) in Windows PowerShell 5.1
# White space, removed on both sides before the comparison. The script gets this very pattern, so both sides use one text; not \s, which
# Python and .NET read differently
CHECK_SPACES = r"[\t\n\v\f\r \u0085\u00A0\u1680\u2000-\u200A\u2028\u2029\u202F\u205F\u3000]+"
CHECK_ID_RE = re.compile(r"-?[0-9]{1,10}(\.-?[0-9]{1,10}){0,31}/[0-9]{1,10}")  # a UI Automation runtime id and the process id
# what the script may answer before and after typing; the codes of _CHECK_WITH_ID carry the element's id before typing
CHECK_CODES = {
    "before": frozenset(("field password password_unknown elsewhere wrong_field read_only not_a_text_field no_info unavailable "
                         "failed").split()),
    "after": frozenset("yes no changed password password_unknown no_value elsewhere no_info unavailable failed".split()),
}
_CHECK_WITH_ID = frozenset(("field", "password", "password_unknown"))

# -- the window check
WINDOW_ARG_KEYS = ("when", "x", "y", "window", "own", "wait")
WINDOW_WHEN = ("point", "front")  # the window at a point of the screen; the window in front, waited for
WINDOW_CODES = frozenset("yes no own none no_scale unavailable failed".split())  # what the script may answer

_B64_RE = re.compile(r"^[A-Za-z0-9+/=]+$")


class UiaError(Exception):
    """A failure with a machine-readable code (the first word of the message): uia_failed, args_too_long, bad_args, or any
    error code the script reports (window_not_found, no_pattern, ...). ``data`` carries the script's extra fields."""

    def __init__(self, code: str, message: str = "", data: dict[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.data = data or {}


# a PowerShell string literal: '...' ('' is a quote) or "..." (a backtick escapes); uia.ps1 has no here-string and no multi-line literal
# (test_uia.py guards it), so a literal never spans a line and the minifier below can tell code from text line by line
_PS_LITERAL = re.compile(r"""'(?:[^']|'')*'|"(?:[^"`]|`.)*\"""")
_PS_TIGHT = re.compile(r"[ \t]*([;,{}=|])[ \t]*")  # whitespace around these separators never matters outside a literal


def minify(src: str) -> str:
    """What the PC gets for the repo's uia.ps1: whole-line ``#`` comments, blank lines and indentation dropped, and the spaces
    around ``; , { } = |`` outside string literals squeezed. The literals themselves are byte-identical. Every character costs
    ~2.7 characters of the -EncodedCommand line (UTF-16LE, base64), which is limited to 32767."""
    out = []
    for ln in src.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        parts, pos = [], 0
        for m in _PS_LITERAL.finditer(ln):
            parts.append(_PS_TIGHT.sub(r"\1", ln[pos:m.start()]))
            parts.append(m.group())
            pos = m.end()
        parts.append(_PS_TIGHT.sub(r"\1", ln[pos:]))
        out.append("".join(parts).strip(" \t"))
    return "\n".join(out) + "\n"


def _names(op: str, action: str = "") -> tuple[str, ...]:
    """The part names of one run. ``act`` marks what every action needs, an action's name what only that one needs (``expand`` serves
    collapse too). activate brings the window forward and needs no code for controls. ``act`` without an action names all of them: for a
    reader of the text, never sent."""
    if op != "act":
        return (op,)
    if action == "activate":
        return ("activate",)
    return ("act", *([a for a in ACTIONS if a != "collapse"] if not action else ["expand" if action == "collapse" else action]))


def _part(src: str, *names: str) -> str:
    """The source without the parts of others: a whole-line ``#[`` with one or more names (``#[find act``) opens a part for those, ``#]``
    ends it. Parts do not nest."""
    out, skip = [], False
    for ln in src.splitlines():
        t = ln.strip()
        if t.startswith("#["):
            skip = not set(names) & set(t[2:].split())
        elif t == "#]":
            skip = False
        elif not skip:
            out.append(ln)
    return "\n".join(out)


@functools.lru_cache(maxsize=None)
def script(op: str = "", action: str = "") -> str:
    """What the PC gets for one op, for act also of one action (``minify`` of its parts of uia/uia.ps1, so that it fits the command line);
    without ``op`` the whole script. The source with its comments and layout stays in the repo."""
    src = (Path(__file__).with_name("uia") / "uia.ps1").read_text(encoding="utf-8")
    return minify(_part(src, *_names(op, action)) if op else src)


def script_sha256(op: str, action: str = "") -> str:
    """The digest the journal records instead of the script body: of the script as sent for ``op`` (and ``action``)."""
    return hashlib.sha256(script(op, action).encode("utf-8")).hexdigest()


def ps_quote(s: str) -> str:
    """The daemon's psQuote: every character the PowerShell tokenizer treats as a single quote is doubled."""
    for ch in ("'", "‘", "’", "‚", "‛"):
        s = s.replace(ch, ch + ch)
    return s


def encoded_length(command: str) -> int:
    """Estimated length of the -EncodedCommand argument the daemon builds for ``command`` (quoted, wrapped, UTF-16LE, base64)."""
    units = len(ps_quote(command).encode("utf-16-le")) // 2 + WRAP_OVERHEAD
    return -(-units * 2 // 3) * 4


def _encode(op: str, payload: dict[str, Any], action: str = "") -> str:
    """The exec command of ``op`` with ``payload`` as its one base64 JSON literal. Raises UiaError(bad_args | args_too_long)."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    b64 = base64.b64encode(raw).decode("ascii")
    if not _B64_RE.match(b64):  # cannot happen; the literal is the only thing placed in code, so it is checked anyway
        raise UiaError("bad_args", "encoding failed")
    command = f"$uiaArgs='{b64}'\n{script(op, action)}"
    if encoded_length(command) > MAX_ENCODED:
        raise UiaError("args_too_long", "the arguments are too long for one command line; shorten window/name/automation_id")
    return command


def build_command(op: str, args: dict[str, Any]) -> str:
    """The exec command (PowerShell source) for one UI Automation op. ``args`` keys are limited to ARG_KEYS; the whole dict
    travels as one base64 JSON literal. Raises UiaError(bad_args | args_too_long)."""
    if op not in ("find", "act"):
        raise UiaError("bad_args", f"unknown op {op!r}")
    action = args.get("action") if op == "act" else ""
    if op == "act" and action not in ACTIONS:
        raise UiaError("bad_args", f"unknown action {action!r}")
    payload: dict[str, Any] = {"op": op}
    for k, v in args.items():
        if k not in ARG_KEYS:
            raise UiaError("bad_args", f"unknown argument {k!r}")
        if v is not None and v != "":
            payload[k] = v[:CONTROL_TYPE_MAX if k == "control_type" else ARG_STRING_MAX] if isinstance(v, str) else v
    return _encode(op, payload, action)


def check_command(when: str, args: dict[str, Any]) -> str:
    """The exec command of one run of the field check, ``when`` = before | after typing. As build_command, with keys of its own and no
    cut: the runtime id must arrive whole."""
    if when not in CHECK_CODES:
        raise UiaError("bad_args", f"unknown phase {when!r}")
    payload: dict[str, Any] = {"op": "check", "when": when}
    for k, v in args.items():
        if k not in CHECK_ARG_KEYS:
            raise UiaError("bad_args", f"unknown argument {k!r}")
        if v is not None and v != "":
            payload[k] = v
    return _encode("check", payload)


def window_command(args: dict[str, Any]) -> str:
    """The exec command of one window check. As build_command, with keys of its own and no cut."""
    if args.get("when") not in WINDOW_WHEN:
        raise UiaError("bad_args", f"unknown when {args.get('when')!r}")
    payload: dict[str, Any] = {"op": "window"}
    for k, v in args.items():
        if k not in WINDOW_ARG_KEYS:
            raise UiaError("bad_args", f"unknown argument {k!r}")
        if v is not None and v != "":
            payload[k] = v
    return _encode("window", payload)


def normal_title(text: str) -> str:
    """What of a part of a window title is left to compare (the script drops ``&`` and U+200B): empty = no usable title."""
    return re.sub("[&\u200b]", "", text).strip()


def has_text(text: str) -> bool:
    """Something is left of ``text`` without white space: else there is nothing to compare."""
    return bool(re.sub(CHECK_SPACES, "", text))


def slow_hash(text: str, salt: bytes, rounds: int) -> str:
    """base64 of PBKDF2-HMAC-SHA1 (20 bytes) of ``text`` without white space: what Rfc2898DeriveBytes computes in the script (SHA-1,
    because .NET Framework before 4.7.2 has no other there; what protects the text is the rounds and the salt)."""
    data = re.sub(CHECK_SPACES, "", text).encode("utf-8")
    return base64.b64encode(hashlib.pbkdf2_hmac("sha1", data, salt, rounds, 20)).decode("ascii")


# -- output

def _clean(v: Any, key: str | None = None, depth: int = 0) -> Any:
    """Cap what the PC sent: strings to 256 chars, windows to 50, elements to 100, any other list to 50; depth to 8."""
    if depth > 8:
        return None
    if isinstance(v, str):
        return v[:CAP_STRING]
    if isinstance(v, bool) or v is None or isinstance(v, (int, float)):
        return v
    if isinstance(v, list):
        cap = CAP_WINDOWS if key == "windows" else CAP_ELEMENTS if key == "elements" else CAP_LIST
        return [_clean(x, key, depth + 1) for x in v[:cap]]
    if isinstance(v, dict):
        return {str(k)[:64]: _clean(x, str(k), depth + 1) for k, x in list(v.items())[:64]}
    return None


def _marker_line(stdout: str) -> str | None:
    """What follows the marker in the LAST ``@@UIA@@`` line."""
    line = None
    for ln in str(stdout or "").splitlines():
        t = ln.strip().lstrip("\ufeff")
        if t.startswith(MARKER):
            line = t[len(MARKER):]
    return line


def _own_popup(obj: dict[str, Any]) -> None:
    """Drop the window's ``cv`` when what lies over its middle is a popup of its own program: of a process that also has a control in this
    answer (``cv`` false under the same ``by``: under another process's window the script says that only of that process's controls)."""
    window = obj.get("window")
    if not isinstance(window, dict) or window.get("cv") is not True or not isinstance(window.get("by"), str):
        return
    parts = [obj.get("element"), *(x for k in ("elements", "candidates") if isinstance(obj.get(k), list) for x in obj[k])]
    if any(isinstance(e, dict) and e.get("cv") is False and e.get("by") == window["by"] for e in parts):
        del window["cv"]


def parse_output(stdout: str) -> dict[str, Any]:
    """The JSON object of the LAST ``@@UIA@@`` line of the script's stdout, capped. No marker line, or JSON that is not an
    object -> UiaError(uia_failed). An error object of the script (``ok`` false / ``error``) raises UiaError(<its code>) with the
    whole object in ``.data``."""
    line = _marker_line(stdout)
    if line is None:
        raise UiaError("uia_failed", "the PC script printed no result")
    try:
        obj = replace_surrogates(pcjson.read(line))  # no size limit of its own: the exec output is bounded already
    except pcjson.Refused:
        raise UiaError("uia_failed", "the PC script printed an unreadable result") from None
    if not isinstance(obj, dict):
        raise UiaError("uia_failed", "the PC script printed an unreadable result")
    obj = _clean(obj)
    _own_popup(obj)
    if obj.get("ok") is False or (obj.get("error") and not obj.get("ok")):
        code = obj.get("error")
        code = code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,32}", code) else "uia_failed"
        detail = obj.get("detail") or obj.get("message")
        raise UiaError(code, detail if isinstance(detail, str) else "", obj)
    return obj


# Constrained Language Mode blocks the daemon's PowerShell wrapper before the script starts. Its messages are localised and arrive in the
# OEM code page (garbled), but the error ids are ASCII. The host cuts lines at the console width and may wrap each piece in CLIXML
# (<S S="Error">..._x000D__x000A_</S>), so an id can be split anywhere: tags, _xHHHH_ escapes and white space go first.
_CLM_NOISE = re.compile(r"</?(?:Objs|Obj|S)\b[^<>]*>|_x[0-9A-Fa-f]{4}_|\s+")
_CLM_ID = re.compile(r"(?:MethodInvocation|PropertySetter)NotSupportedInConstrainedLanguage")
CLM_SCAN_MAX = 262144


def clm_blocked(stdout: str, stderr: str) -> bool:
    """True when the script never started because PowerShell runs in Constrained Language Mode: no marker in stdout and a CLM error id in stderr."""
    if MARKER in str(stdout or ""):
        return False
    return _CLM_ID.search(_CLM_NOISE.sub("", str(stderr or "")[:CLM_SCAN_MAX])) is not None


def parse_check(stdout: str, stderr: str, when: str) -> tuple[str, str]:
    """(code, runtime id) of one run of the field check: the last marker line, only a code of ``when``, and before typing a code of a
    field only with an id of the right form. Anything else is ("failed", ""); Constrained Language Mode, where the script never starts,
    is "unavailable". Nothing else of the output is used."""
    line = _marker_line(stdout)
    if line is None:
        return ("unavailable" if clm_blocked(stdout, stderr) else "failed"), ""
    try:
        obj = pcjson.read(line)
    except pcjson.Refused:
        return "failed", ""
    code = obj.get("code") if isinstance(obj, dict) else None
    if not isinstance(code, str) or code not in CHECK_CODES[when]:
        return "failed", ""
    if when != "before" or code not in _CHECK_WITH_ID:
        return code, ""
    ident = obj.get("id")
    if not isinstance(ident, str) or not CHECK_ID_RE.fullmatch(ident):
        return "failed", ""
    return code, ident


def parse_window(stdout: str, stderr: str) -> tuple[str, str, str]:
    """(code, process, title) of one window check: the last marker line, only a code of WINDOW_CODES; process and title only with ``no``,
    the one answer that names another window. Anything else is ("failed", "", ""); Constrained Language Mode, where the script never
    starts, is "unavailable"."""
    line = _marker_line(stdout)
    if line is None:
        return ("unavailable" if clm_blocked(stdout, stderr) else "failed"), "", ""
    try:
        obj = pcjson.read(line)
    except pcjson.Refused:
        return "failed", "", ""
    code = obj.get("code") if isinstance(obj, dict) else None
    if not isinstance(code, str) or code not in WINDOW_CODES:
        return "failed", "", ""
    if code != "no":
        return code, "", ""
    process, title = (replace_surrogates(v)[:CAP_STRING] if isinstance(v, str) else "" for v in (obj.get("process"), obj.get("title")))
    return code, process, title


# -- the rows of an answer

_CAN = (("Invoke", "invoke"), ("Toggle", "toggle"), ("SelectionItem", "select"), ("ExpandCollapse", "expand"))  # pattern -> action of act
# What json.dumps leaves in a string and a row must not hold: the other line separators and control characters, the characters that turn the
# direction of the text, a lone surrogate (UTF-8 has none), and the start of an untrusted marker
_ROW_ESCAPE = re.compile(r"[\u007f-\u009f\u2028\u2029\u202a-\u202e\u2066-\u2069\ud800-\udfff]|<(?=/?untrusted)", re.IGNORECASE)


def _quoted(text: str) -> str:
    """``text`` as a JSON string on one line, plain where it can be; json.loads gives it back exactly."""
    return _ROW_ESCAPE.sub(lambda m: f"\\u{ord(m.group()):04x}", json.dumps(text, ensure_ascii=False))


def _row(n: int, e: dict[str, Any], own_monitor: bool) -> str:
    out = [str(n), e["type"], _quoted(e["name"])]
    if e["automation_id"]:
        out.append("id=" + _quoted(e["automation_id"]))
    can = [action for pattern, action in _CAN if pattern in e["patterns"]]
    if can:
        out.append("can=" + ",".join(can))
    if "toggle" in e:
        out.append("toggle=" + e["toggle"])
    if e.get("selected"):
        out.append("selected")
    if "selection" in e:
        out.append("selection=" + ("null" if e["selection"] is None else _quoted(e["selection"])))
    if not e["enabled"]:
        out.append("disabled")
    if e["offscreen"]:
        out.append("hidden")
    if e.get("covered"):
        out.append("covered")
    elif "click" in e and "covered" not in e:
        out.append("cover=?")
    if "box" in e:
        out.append("box=" + ",".join(str(e["box"][k]) for k in ("x", "y", "w", "h")))
        if own_monitor:
            out.append(f"monitor={e['monitor']}")
    if "click" in e:
        out.append(f"click={e['click']['x']},{e['click']['y']}")
    return " ".join(out)


def rows(elements: list[dict[str, Any]]) -> tuple[str, int | None]:
    """(one line for each control, numbered from 1; the monitor when it is one for all that have a place, else None and each row says its
    own). ``elements``: as mcp_tools._uia_el gives them with plain texts, so every word outside the quotes is the relay's. No text of the
    PC can end a line or its quotes."""
    monitors = {e["monitor"] for e in elements if "box" in e}
    text = "\n".join(_row(n, e, len(monitors) > 1) for n, e in enumerate(elements, 1))
    return text, monitors.pop() if len(monitors) == 1 else None


# -- geometry

def _rect(rect: Any) -> tuple[float, float, float, float] | None:
    """{x,y,w,h} (what the script prints) or [x,y,w,h] as four floats; None when it is neither or empty."""
    try:
        if isinstance(rect, dict):
            x, y, w, h = (float(rect[k]) for k in ("x", "y", "w", "h"))
        elif isinstance(rect, (list, tuple)) and len(rect) == 4:
            x, y, w, h = (float(v) for v in rect)
        else:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    if not all(abs(v) < 1e7 for v in (x, y, w, h)) or w <= 0 or h <= 0:
        return None
    return x, y, w, h


def _mon(m: dict[str, Any]) -> tuple[int, int, int, int, int] | None:
    try:
        i, x, y, w, h = int(m["i"]), int(m["x"]), int(m["y"]), int(m["w"]), int(m["h"])
    except (KeyError, TypeError, ValueError):
        return None
    return (i, x, y, w, h) if w > 0 and h > 0 else None


def estimate_scale(desktop: Any, monitors: list[dict[str, Any]]) -> float:
    """The factor from the script's coordinates to monitor pixels when the script could not become DPI aware: the width of the
    virtual desktop it sees (UI Automation root rectangle) against the one the hello monitors give. 1.0 when unknown or implausible."""
    r = _rect(desktop)
    mons = [m for m in (_mon(x) for x in monitors or []) if m]
    if r is None or not mons:
        return 1.0
    total_w = max(m[1] + m[3] for m in mons) - min(m[1] for m in mons)
    scale = total_w / r[2]
    if not 0.5 <= scale <= 4.0 or abs(scale - 1.0) < 0.02:
        return 1.0
    return round(scale, 3)


def desktop_point(monitors: list[dict[str, Any]], monitor: int, x: int, y: int) -> tuple[int, int, int] | None:
    """A point of one monitor in the pixels of the virtual desktop: (x, y, width of all monitors, by which the script finds its own
    scale). None when the monitors do not say."""
    mons = [m for m in (_mon(q) for q in monitors or []) if m]
    for i, mx, my, _w, _h in mons:
        if i == monitor:
            return mx + x, my + y, max(m[1] + m[3] for m in mons) - min(m[1] for m in mons)
    return None


def to_monitor(rect: Any, monitors: list[dict[str, Any]], scale: float = 1.0) -> dict[str, Any] | None:
    """{x,y,w,h, monitor, click {x,y}, middle} in monitor pixels for a UI Automation rectangle {x,y,w,h} (``scale`` undoes DPI
    virtualisation). The monitor is the one the rectangle overlaps most; x,y,w,h is the visible part there, relative to the
    monitor's origin (so it is also a valid support_find_text region), and ``click`` its centre. ``middle``: that is the very point
    whose window uia.ps1 looks up (Pc: the middle of the whole rectangle); false over the edge of a monitor and on a scaled one. None when
    the rectangle is empty or on no monitor (minimised)."""
    r = _rect(rect)
    if r is None:
        return None
    x, y, w, h = (v * scale for v in r)
    best: tuple[float, tuple[int, int, int, int, int], tuple[float, float, float, float]] | None = None
    for m in (_mon(q) for q in monitors or []):
        if m is None:
            continue
        _i, mx, my, mw, mh = m
        ix0, iy0 = max(x, mx), max(y, my)
        ix1, iy1 = min(x + w, mx + mw), min(y + h, my + mh)
        if ix1 - ix0 < 1 or iy1 - iy0 < 1:
            continue
        area = (ix1 - ix0) * (iy1 - iy0)
        if best is None or area > best[0]:
            best = (area, m, (ix0, iy0, ix1, iy1))
    if best is None:
        return None
    _a, (i, mx, my, mw, mh), (ix0, iy0, ix1, iy1) = best
    bx, by = round(ix0) - mx, round(iy0) - my
    bw, bh = max(1, round(ix1) - round(ix0)), max(1, round(iy1) - round(iy0))
    cx, cy = min(max(bx + bw // 2, 0), mw - 1), min(max(by + bh // 2, 0), mh - 1)
    middle = scale == 1.0 and (mx + cx, my + cy) == (r[0] + r[2] // 2, r[1] + r[3] // 2)
    return {"x": bx, "y": by, "w": bw, "h": bh, "monitor": i, "click": {"x": cx, "y": cy}, "middle": middle}
