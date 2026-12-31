# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""A fake PC for the field check of support_type and support_steps: it answers the two runs of the check script over ``exec``
and keeps what the focused field holds after the ``input`` frames. The script itself runs in test_uia_run.py."""
from __future__ import annotations

import base64
import json
import re

from it_support import uia

IDENT = "42.197.7/4321"  # a UI Automation runtime id and the process id
SILENT = object()  # a run that the PC never answers
WITH_ID = ("field", "password", "password_unknown")


def check_args(command: str) -> dict:
    """The arguments of one run of the check: the base64 JSON literal of its command."""
    for m in re.finditer(r"[A-Za-z0-9+/]{16,}={0,2}", command):
        try:
            data = json.loads(base64.b64decode(m.group(0), validate=True).decode("utf-8"))
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("op") == "check":
            return data
    raise AssertionError("not a command of the field check")


def answer(code: str, ident: str = "", *, stderr: str = "", more: dict | None = None) -> dict:
    """The res fields of one run: the marker line of the script."""
    line = uia.MARKER + json.dumps({"ok": True, "code": code, "id": ident, **(more or {})})
    return {"exit_code": 0, "stdout": line + "\n", "stderr": stderr, "truncated": False, "duration_ms": 600}


def typed(d) -> list[str]:
    """The texts that reached the PC."""
    return [e["s"] for e in d.inputs if e["k"] == "text"]


def presses(d, code: str) -> int:
    return sum(1 for e in d.inputs if e["k"] == "key" and e["code"] == code and e["down"])


class FieldPC:
    """``before`` / ``after``: what the runs answer: a code (``after`` None: compare as the script does), the res fields, SILENT, or a
    list with one of these for each run. ``on[phase]``: a coroutine function run before that answer. ``held``: what a field already
    holds when it is clicked."""

    def __init__(self, d) -> None:
        self.d = d
        self.held = ""
        self.before: object = "field"
        self.after: object = None
        self.on: dict = {}
        self.commands: list[str] = []
        self.runs: list[dict] = []  # the arguments of each run
        self.requests: list[dict] = []  # the exec frames
        d.exec_result = self

    def field(self) -> str:
        """What the field clicked last holds."""
        text = ""
        for e in self.d.inputs:
            if e["k"] == "down":
                text = ""
            elif e["k"] == "text":
                text += e["s"]
        return self.held + text

    async def __call__(self, m: dict):
        args = check_args(m["command"])
        self.commands.append(m["command"])
        self.requests.append(m)
        self.runs.append(args)
        when = args["when"]
        if when in self.on:
            await self.on[when]()
        plan = self.before if when == "before" else self.after
        if isinstance(plan, list):
            plan = plan.pop(0)
        if plan is SILENT:
            return None
        if isinstance(plan, dict):
            return plan
        if when == "before":
            return answer(plan, IDENT if plan in WITH_ID else "")
        if plan is None:
            same = uia.slow_hash(self.field(), base64.b64decode(args["salt"]), args["rounds"]) == args["hash"]
            plan = "yes" if same else "no"
        return answer(plan)
