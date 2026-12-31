"""Temporary probe, never merged: wall time of find and act of uia.ps1 in Windows PowerShell 5.1, old (main), new and new with exit 0 also
when pending, against the window of the permanent act check."""
import importlib.util
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("check_uia_field", ROOT / "tools" / "ci" / "check-uia-field.py")
chk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chk)
uia = chk.uia

RUNS = 7
PENDING_EXIT = "if($res.pending){[Environment]::Exit(0)}; "
NEW = (ROOT / "server" / "src" / "it_support" / "uia" / "uia.ps1").read_text(encoding="utf-8")
OLD = (ROOT / ".github" / "probe" / "uia-old.ps1").read_text(encoding="utf-8")
assert NEW.count(PENDING_EXIT) == 1 and OLD != NEW
SOURCES = {"old": OLD, "new": NEW, "exit0": NEW.replace(PENDING_EXIT, "")}
CASES = {  # name: (op, arguments)
    "find": ("find", {}),
    "focus": ("act", {"action": "focus", "automation_id": "plain", "control_type": "Edit"}),
    "invoke": ("act", {"action": "invoke", "name": "Send", "control_type": "Button"}),
    "modal": ("act", {"action": "invoke", "name": "Open", "control_type": "Button"}),
}
results = {}


def command(variant: str, case: str) -> str:
    op, more = CASES[case]
    sent = uia.build_command(op, {"window": "act check", "limit": 100, "timeout_s": 20, **more})
    head, body = sent.split("\n", 1)
    text = uia.minify(uia._part(SOURCES[variant], op))
    assert variant != "new" or text == body
    return f"{head}\n{text}"


def run(folder: Path, variant: str, case: str) -> None:
    path = folder / "ui.ps1"
    path.write_text(command(variant, case), encoding="ascii")
    hung, code, out = False, None, b""
    start = time.perf_counter()
    try:
        p = subprocess.run([*chk.SHELL, "-File", str(path)], capture_output=True, timeout=60, stdin=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        code, out = p.returncode, p.stdout
    except subprocess.TimeoutExpired as e:
        hung, out = True, e.stdout or b""
    ms = round((time.perf_counter() - start) * 1000)
    text = out.decode("utf-8", "replace")
    try:
        got = uia.parse_output(text)
        answer = "pending" if got.get("pending") else "ok" if got.get("ok") else "not_ok"
    except uia.UiaError as e:
        answer = e.code if hasattr(e, "code") else "error"
    r = results.setdefault(case, {}).setdefault(variant, {"ms": [], "exit": [], "answer": [], "lines": [], "hung": 0})
    r["ms"].append(ms)
    r["exit"].append(code)
    r["answer"].append(answer)
    r["lines"].append(text.count(uia.MARKER))
    r["hung"] += hung
    print(f"{case} {variant}: {ms} ms, exit {code}, {answer}{', HUNG' if hung else ''}", flush=True)


def order(i: int, variants: list) -> list:
    k = i % len(variants)
    return variants[k:] + variants[:k]


def returning(folder: Path, _, host) -> None:
    for i in range(RUNS):
        for case in ("find", "focus", "invoke"):
            for variant in order(i, ["old", "new"]):
                run(folder, variant, case)


def modal() -> None:
    for i in range(RUNS):
        for variant in order(i, ["old", "new", "exit0"]):
            def one(folder, _, host, variant=variant):
                run(folder, variant, "modal")
                chk.read_points(folder / "act.json.dialog", host)  # the dialog did open

            chk.with_window(chk.ACT_FORM, "act", one)


def main() -> None:
    try:
        chk.with_window(chk.ACT_FORM, "act", returning)
        modal()
    finally:
        for variants in results.values():
            for r in variants.values():
                r.update(median=statistics.median(r["ms"]), min=min(r["ms"]), max=max(r["ms"]))
        print("PROBE_JSON " + json.dumps({"permanent_check": os.environ.get("CHECK_OUTCOME"), "cases": results},
                                         separators=(",", ":")), flush=True)


if __name__ == "__main__":
    sys.exit(main())
