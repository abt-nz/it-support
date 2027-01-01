# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Entering text by paste (PROTOCOL.md "Entering text by paste"): the feature, the words of the PC and the relay's texts for them.
The words are shared with the program on the PC. Nothing the PC words itself is taken, and no text of the paste is kept."""
from __future__ import annotations

import re

FEATURE = "paste_text"  # hello feature of a program that can enter a text through the clipboard
CODES = ("secure_desktop", "prompt_open", "own_window", "no_focus", "modifier_held", "clipboard_busy", "clipboard_not_text",
         "clipboard_failed", "keys_failed", "not_read", "busy")
CLIPBOARD = ("restored", "changed_by_other", "not_restored")  # what became of the user's clipboard
READERS = ("unverified",)  # of a success: the text was handed over to a program the PC could not tell
RETRIES = ("pending",)  # of a clipboard that was not put back: the PC goes on trying
REFUSED_EARLY = ("bad_request", "too_large", "no_session", "not_active", "unsupported")  # "<code>: <text>", nothing was entered

WHY = {
    "secure_desktop": "the PC shows the logon, lock or UAC screen, where paste does not work; nothing was entered. Use method=keys there",
    "prompt_open": "the PC user is being asked, nothing was entered. Repeat in a few seconds",
    "own_window": "the keyboard focus is in a window of this support program; nothing was entered. Click the field, then repeat",
    "no_focus": "no window on the PC has the keyboard focus; nothing was entered. Click the field, then repeat",
    "modifier_held": "a ctrl, shift, alt, win or V key is held down on the PC; nothing was entered. Repeat in a few seconds",
    "clipboard_busy": "another program holds the PC's clipboard open; nothing was entered. Repeat in a few seconds",
    "clipboard_not_text": "the PC's clipboard holds more than plain text, or a very large text (a picture, files or formatted text count), "
                          "which paste would not put back; "
                          "nothing was entered. support_clipboard_set replaces the user's clipboard, then repeat; or use method=keys",
    "clipboard_failed": "Windows refused a clipboard call; nothing was entered. Repeat, or use method=keys",
    "keys_failed": "ctrl+v could not be sent completely. Look at the screen before you repeat",
    "not_read": "the program with the keyboard focus did not read the text from the clipboard, so it was not entered. ctrl+v may not "
                "paste there: then use method=keys. A busy program may still paste what the clipboard holds now: look at the screen. An "
                "older program on the PC answers this in Chromium-based windows (Edge, Chrome, Electron programs); method=keys works there",
    "busy": "another clipboard action is running on the PC; nothing was entered. Repeat in a few seconds",
}
# added to a refusal that says what became of the clipboard (the PC sends the word only when it had changed it)
CLIPBOARD_WHY = {
    "restored": ". The user's clipboard is as before",
    "changed_by_other": ". Another program changed the clipboard meanwhile, its content was left there",
    "not_restored": ". The user's clipboard could not be put back; the text may still be on it: support_clipboard_set replaces it",
}
NOTE_NOT_RESTORED = "the user's clipboard could not be put back; the text of the paste may still be on it: support_clipboard_set replaces it"
NOTE_RETRY = ("the user's clipboard could not be put back yet, for example because the screen is locked. The PC goes on trying and puts "
              "the old text back when it can, for at most 30 minutes; it stops when the session ends or the PC's Windows session reconnects "
              "(the quick-support program: at the lock itself). Until then the text of the paste may "
              "still be on it: support_clipboard_set replaces it for good, but only once the clipboard can be opened (not while "
              "the screen is locked). Only an answer with confirmed=true proves that it was replaced, otherwise check with "
              "support_clipboard_get")
# in place of CLIPBOARD_WHY["not_restored"] in a refusal of a PC that goes on trying
RETRY_WHY = (". The user's clipboard could not be put back yet; the PC goes on trying, for at most 30 minutes; it stops when the session "
             "ends or the PC's Windows session reconnects (the quick-support program: at the lock itself). Until then the text may still be "
             "on it: support_clipboard_set replaces it for good, but only once the clipboard can be opened (not while the screen is "
             "locked). Only an answer with confirmed=true proves that it was replaced, otherwise check with support_clipboard_get")
NOTE_UNVERIFIED = ("the PC could not tell which program read the text, so it was only handed over: the field may be empty or hold "
                   "the user's previous clipboard text. Look at the screen before you go on")

# line breaks and control characters (Cc, the tab too): a pasted one can send a form, run a command or act as a key
REFUSED_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
LINE_BREAK = ("line_break: method=paste does not take a text with a line break or control character; nothing was entered. Enter the "
              "lines one by one, or use method=keys")
PC_TOO_OLD = "pc_too_old: the program on this PC cannot paste; nothing was entered. Update it, or use method=keys"
UNKNOWN = ("paste_unknown: the PC gave no usable answer about the paste: the text may or may not have been entered, and it may still be "
           "on the PC's clipboard. Look at the screen before you repeat")
