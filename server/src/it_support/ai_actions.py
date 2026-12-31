# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""What the PC user reads about the AI's actions (PROTOCOL.md "AI actions"): the feature, the code of each tool, the field
``ai_action`` of a request, and the rules for the AI's note and for file names. The program on the PC applies the same text rules
(daemon/core/showntext), so both sides show the same text. Pure: no imports from the package (tunnel.py imports this module)."""
from __future__ import annotations

import re
import unicodedata

FEATURE = "ai_actions"  # hello feature of the installed service, and welcome feature
NOTE_MAX = 80  # code points of a shown note
NOTE_DIGITS_MAX = 6
FILE_MAX = 40  # code points of a shown file name

# every tool that needs an AI place -> the codes its request to the PC may carry; the PC words them
TOOL_CODES: dict[str, tuple[str, ...]] = {
    "support_exec": ("run_command",),
    "support_job_kill": ("stop_command",),
    "support_screenshot": ("screenshot",),
    "support_find_text": ("find_text",),
    "support_read_text": ("read_text",),
    "support_ui_find": ("list_windows", "find_control"),
    "support_ui_act": ("use_control",),
    "support_click": ("click",),
    "support_type": ("type_text",),
    "support_keys": ("press_keys",),
    "support_scroll": ("scroll",),
    "support_indicator_place": ("move_indicator",),
    "support_steps": ("click", "type_text", "press_keys"),  # one per step that sends input
    "support_file_list": ("list_files",),
    "support_file_push": ("send_file",),
    "support_file_pull": ("get_file",),
    "support_clipboard_get": ("read_clipboard",),
    "support_clipboard_set": ("write_clipboard",),
}

# why a note is not shown (the reason -> the rest of the answer's `note_not_shown`)
NOTE_WHY = {
    "empty": "nothing readable is left of the note",
    "too_long": f"the note is longer than {NOTE_MAX} characters",
    "email": "the note holds @, as an e-mail address does",
    "link": "the note holds what reads as a link, an address or a network path",
    "digits": f"the note holds more than {NOTE_DIGITS_MAX} digits",
    "pc_too_old": "the program on the PC is too old to show notes",
    "quick_pc": "a quick-support PC shows no notes",
}

_QUOTES = frozenset('"\u201c\u201d\u201e\u201f\u00ab\u00bb\u2033\uff02\u301d\u301e\u301f\u2039\u203a')
# marks, fillers and modifiers that are dropped although their category is kept
_DROPPED = ((0x034F, 0x034F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180D), (0x180F, 0x180F), (0x20E3, 0x20E3), (0x3164, 0x3164),
            (0xFFA0, 0xFFA0), (0xFE00, 0xFE0F), (0xE0100, 0xE01EF), (0x1F3FB, 0x1F3FF))
_WWW = re.compile(r"www\.", re.I | re.A)
# the full stop that ends a sentence does not hide an address; a fifth group of digits makes it none
_IPV4 = re.compile(r"(?<![0-9.])[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?!\.?[0-9])")
# "setup.exe" is a file, not a domain; zip, cab and com are left out on purpose, as they are also domains
_EXTENSIONS = frozenset("exe msi msix bat cmd ps1 psm1 vbs js dll sys inf cat log txt ini cfg conf xml json yaml yml csv md rtf doc docx "
                        "xls xlsx ppt pptx odt pdf htm html bmp png jpg jpeg gif tif tiff ico tmp bak old dat db sql reg lnk iso vhd vhdx "
                        "pst ost evtx dmp ttf".split())


def _shown_char(ch: str) -> str:
    """What `clean` makes of one code point: "" when it is dropped."""
    n = ord(ch)
    if 0xFF01 <= n <= 0xFF5E:  # full-width ASCII
        n -= 0xFEE0
        ch = chr(n)
    cat = unicodedata.category(ch)
    if 0x09 <= n <= 0x0D or n == 0x85 or cat in ("Zs", "Zl", "Zp"):
        return " "
    if ch in _QUOTES:  # the PC quotes the text, which must not close the quotes
        return "'"
    if any(lo <= n <= hi for lo, hi in _DROPPED) or (cat == "So" and n not in (0xB0, 0x2116)):  # the degree and numero signs stay
        return ""
    return ch if cat[0] in "LMNPS" else ""  # a positive list: a newer Unicode on the other side can only drop more


def clean(text: str) -> str:
    """``text`` as the PC user reads it: one line of visible characters, single spaces, no double quotes."""
    table = {ord(ch): _shown_char(ch) for ch in set(text)}  # once per distinct character: a huge argument stays cheap
    return " ".join(word for word in text.translate(table).split(" ") if word)


def _has_domain_dot(s: str) -> bool:
    """A dot after a letter or digit, then a word of two or more that starts with a letter and is not a known file extension,
    or is one with a path after it ("example.md/page")."""
    for i in range(1, len(s) - 1):
        if s[i] != "." or unicodedata.category(s[i - 1])[0] not in "LN" or unicodedata.category(s[i + 1])[0] != "L":
            continue
        j = i + 1
        while j < len(s) and (s[j] == "-" or unicodedata.category(s[j])[0] in "LN"):
            j += 1
        word = s[i + 1:j]
        if len(word) >= 2 and (s[j:j + 1] == "/" or not (word.isascii() and word.lower() in _EXTENSIONS)):
            return True
    return False


def check_note(text: str) -> tuple[str, str]:
    """(cleaned note, why it is not shown: "" when it is). The first rule that holds gives the reason."""
    c = clean(text)
    if not c:
        return c, "empty"
    if len(c) > NOTE_MAX:
        return c, "too_long"
    if "@" in c:
        return c, "email"
    if "//" in c or "\\\\" in c or _WWW.search(c) or _IPV4.search(c) or _has_domain_dot(c):
        return c, "link"
    if sum(unicodedata.category(ch) == "Nd" for ch in c) > NOTE_DIGITS_MAX:
        return c, "digits"
    return c, ""


def middle(s: str, max: int) -> str:
    """``s`` in at most ``max`` code points: its middle cut out with "…", a short extension kept whole."""
    if len(s) <= max:
        return s
    dot = s.rfind(".")
    stem, ext = (s[:dot], s[dot:]) if dot > 0 and len(s) - dot <= 10 else (s, "")
    room = max - 1 - len(ext)
    if room < 1:
        room = 1
    tail = room // 3
    return stem[:room - tail] + "…" + stem[len(stem) - tail:] + ext


def file_name(path: str, max: int = FILE_MAX) -> str:
    """The name the PC user reads for a path: its last component, cleaned and shortened; "" when nothing is left."""
    return middle(clean(path.replace("/", "\\").rpartition("\\")[2]), max)


def field(code: str, by: str, file: str = "", note: str = "") -> dict[str, str]:
    """The `ai_action` of one request: ``by`` is the participant id of the acting AI place."""
    return {"code": code, "by": by, **({"file": file} if file else {}), **({"note": note} if note else {})}
