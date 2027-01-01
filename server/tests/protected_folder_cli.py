# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The relay's side of the protected upload folder for the Windows tests of the agent (daemon/core/ops/protected_folder_windows_test.go and
protected_folder_unpack_windows_test.go): one JSON request on stdin, one JSON answer on stdout. The Go tests get the real commands and the
real judgement from here, so there is no copy of any of them."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from it_support import protected_folder as pf  # noqa: E402

req = json.load(sys.stdin)
if req["op"] == "command":
    names = pf.new_names(req["product"])
    out = {"root": names.root, "temp": names.temp, "folder": names.folder, "command": pf.build_command(names, [names.folder, *(req.get("live") or [])])}
elif req["op"] == "unpack":
    out = {"command": pf.UNPACK_COMMAND.replace("<path>", req["path"])}
else:
    try:
        f = pf.judge(req["stdout"], req["stderr"], req["timed_out"], pf.Names(req["root"], req["temp"], req["folder"]))
        out = {"ok": True, "path": f.path, "mode": f.mode, "removed": list(f.removed), "removed_field": f.removed_field}
    except pf.FolderError as exc:
        out = {"ok": False, "code": exc.code, "reason": exc.reason, "message": str(exc), "removed_field": exc.removed_field}
print(json.dumps(out))
