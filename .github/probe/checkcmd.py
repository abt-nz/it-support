# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Temporary probe (card led_459bfc945f8b), never merged: the field check's command and answer as the relay makes and reads them."""
import base64
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server" / "src"))

from it_support import uia  # noqa: E402


def main() -> None:
    op = sys.argv[1]
    if op == "before":
        x, y, vw = map(int, sys.argv[2:5])
        args = {"x": x, "y": y, "vw": vw, "name": "", "automation_id": "", "wait": 2.0}
        sys.stdout.write(uia.check_command("before", args))
    elif op == "after":  # the typed text comes on stdin
        text = sys.stdin.buffer.read().decode("utf-8")
        salt = os.urandom(16)
        args = {"id": sys.argv[2], "salt": base64.b64encode(salt).decode("ascii"), "rounds": uia.CHECK_ROUNDS,
                "hash": uia.slow_hash(text, salt, uia.CHECK_ROUNDS), "spaces": uia.CHECK_SPACES, "wait": 2.5}
        sys.stdout.write(uia.check_command("after", args))
    elif op == "parse":  # the script's stdout comes on stdin
        code, ident = uia.parse_check(sys.stdin.buffer.read().decode("utf-8", "replace"), "", sys.argv[2])
        sys.stdout.write(code + "\n" + ident)


main()
