# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The source that `support_exec shell=wsl` sends (wsl.py), run by a real PowerShell with a stand-in for wsl.exe that records its arguments
and plays the failures. The CI job `python` runs it in PowerShell 7 on Linux, where the stand-in can also run the script in the runner's
bash; the job `windows` runs it in Windows PowerShell 5.1 (IT_SUPPORT_TEST_POWERSHELL, `--noconftest`: only it_support is imported).
A real WSL is not run."""
from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from it_support import uia, wsl

SHELL = os.environ.get("IT_SUPPORT_TEST_POWERSHELL") or shutil.which("pwsh")
pytestmark = pytest.mark.skipif(not SHELL, reason="no PowerShell")
WINDOWS = os.name == "nt"
NONCE = "0123456789abcdef"
LIST = "Ubuntu-24.04\r\nDebian\r\n"
CLM = "$ExecutionContext.SessionState.LanguageMode='ConstrainedLanguage'\n"

# The stand-in: one line per call in WSLSTUB_LOG (base64 of WSL_UTF8 and of each argument), then what WSLSTUB_* ask for.
PY_STUB = r"""
import base64, os, sys
env, args = os.environ, sys.argv[1:]
with open(env["WSLSTUB_LOG"], "a") as log:
    log.write(" ".join(base64.b64encode(a.encode()).decode() for a in [env.get("WSL_UTF8", ""), *args]) + "\n")
if args[-2:] == ["-l", "-q"]:
    sys.stdout.buffer.write(env.get("WSLSTUB_LIST", "").encode("utf-16-le" if env.get("WSLSTUB_UTF16") else "utf-8"))
    sys.exit(int(env.get("WSLSTUB_LIST_EXIT", "0")))
if env.get("WSLSTUB_CANNOT_START"):
    sys.stderr.write("wsl: there is no such user\n")
    sys.exit(1)
rest = args[args.index("--exec") + 1:]
if env.get("WSLSTUB_BASH"):
    env["HOME"] = env["WSLSTUB_HOME"]
    os.execvp(rest[0], rest)
if "exit 42" in rest[-1]:
    sys.exit(42)
print("ran")
sys.exit(int(env.get("WSLSTUB_EXIT", "0")))
"""

# The same for Windows, C# 5 (Windows PowerShell 5.1); it runs no bash.
CS_STUB = r"""
using System;
using System.IO;
using System.Text;

public static class Stub {
  static string E(string s) { return Convert.ToBase64String(Encoding.UTF8.GetBytes(s)); }
  static string V(string n) { return Environment.GetEnvironmentVariable(n) ?? ""; }
  static int N(string n) { int v; return int.TryParse(V(n), out v) ? v : 0; }
  public static int Main(string[] args) {
    StringBuilder line = new StringBuilder(E(V("WSL_UTF8")));
    foreach (string a in args) line.Append(' ').Append(E(a));
    File.AppendAllText(V("WSLSTUB_LOG"), line.ToString() + "\n");
    int n = args.Length;
    if (n >= 2 && args[n - 2] == "-l" && args[n - 1] == "-q") {
      Encoding enc = V("WSLSTUB_UTF16") != "" ? (Encoding)new UnicodeEncoding(false, false) : new UTF8Encoding(false);
      byte[] b = enc.GetBytes(V("WSLSTUB_LIST"));
      using (Stream o = Console.OpenStandardOutput()) o.Write(b, 0, b.Length);
      return N("WSLSTUB_LIST_EXIT");
    }
    if (V("WSLSTUB_CANNOT_START") != "") { Console.Error.WriteLine("wsl: there is no such user"); return 1; }
    if (args[n - 1].Contains("exit 42")) return 42;
    Console.WriteLine("ran");
    return N("WSLSTUB_EXIT");
  }
}
"""


@pytest.fixture(scope="module", autouse=True)
def own_pwsh_cache(tmp_path_factory):
    """pwsh processes share ~/.cache/powershell, and starts at the same moment in two xdist workers can crash it
    (PowerShell/PowerShell#26528): each worker gets a cache of its own. Windows PowerShell 5.1 ignores the variable."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("pwsh-cache")))
        yield


def not_crashed(p) -> None:
    """Fails the test when pwsh itself crashed at start (it can still exit with code 0)."""
    out = p.stdout.decode("utf-8", "replace")
    if "The PowerShell process will exit" in out:
        pytest.fail(f"pwsh itself crashed at start, the script did not run (exit code {p.returncode}); its output:\n"
                    f"{out[-2000:]}\n{p.stderr.decode('utf-8', 'replace')[-2000:]}")


@pytest.fixture(scope="module")
def stub(tmp_path_factory):
    folder = tmp_path_factory.mktemp("stub")
    exe = folder / "wsl.exe"
    if not WINDOWS:
        exe.write_text(f"#!{sys.executable}\n{PY_STUB}", encoding="ascii")
        exe.chmod(0o755)
        return exe
    source = folder / "wsl.cs"
    source.write_text(CS_STUB, encoding="ascii")
    build = (f"Add-Type -TypeDefinition (Get-Content -Raw -LiteralPath '{uia.ps_quote(str(source))}') "
             f"-OutputAssembly '{uia.ps_quote(str(exe))}' -OutputType ConsoleApplication")
    p = subprocess.run([SHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", build], capture_output=True, timeout=120)
    not_crashed(p)
    assert p.returncode == 0 and exe.is_file(), p.stderr.decode("utf-8", "replace")[-2000:]
    return exe


@pytest.fixture
def pc(tmp_path, stub):
    """Runs a source in PowerShell with SystemRoot at a folder of the test, so that wsl.exe is the stand-in (or is not there)."""
    def go(source: str, *, installed: bool = True, clm: bool = False, **stand_in: str):
        root, log = tmp_path / "windows", tmp_path / "calls.log"
        (root / "System32").mkdir(parents=True, exist_ok=True)
        log.write_bytes(b"")
        if installed:
            shutil.copy(stub, root / "System32" / "wsl.exe")
        inner, outer = tmp_path / "source.ps1", tmp_path / "run.ps1"
        inner.write_text(source, encoding="ascii")
        # a script called after the change of the language mode runs in that mode
        outer.write_text(f"$env:SystemRoot='{uia.ps_quote(str(root))}'\n{CLM if clm else ''}& '{uia.ps_quote(str(inner))}'\n"
                         "exit $LASTEXITCODE\n", encoding="ascii")
        env = {k: v for k, v in os.environ.items() if k != "WSL_UTF8" and not k.startswith("WSLSTUB_")}
        env.update({"TERM": "dumb", "NO_COLOR": "1", "POWERSHELL_TELEMETRY_OPTOUT": "1", "POWERSHELL_UPDATECHECK": "Off",
                    "WSLSTUB_LOG": str(log), "WSLSTUB_LIST": LIST, **{f"WSLSTUB_{k.upper()}": v for k, v in stand_in.items()}})
        p = subprocess.run([SHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(outer)],
                           capture_output=True, stdin=subprocess.DEVNULL, timeout=120, env=env)
        not_crashed(p)
        stdout, stderr = p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
        calls = [[base64.b64decode(word).decode() for word in ln.split(" ")] for ln in log.read_text().splitlines()]
        return SimpleNamespace(code=p.returncode, stdout=stdout, stderr=stderr, failure=wsl.failure(stdout, NONCE),
                               utf8=[c[0] for c in calls], calls=[c[1:] for c in calls], seen=(p.returncode, stdout[-2000:], stderr[-2000:]))
    return go


def source(script: str = "true", distribution: str = "", user: str = "", inner_s: int = 60) -> str:
    return wsl.build_command(script, distribution, user, inner_s, NONCE)


def b64(script: str) -> str:
    return base64.b64encode(script.encode()).decode()


def ran(r, script: str, names: list[str], inner_s: int = 60) -> None:
    """The three calls of wsl.exe, each argument whole."""
    assert r.failure == "" and len(r.calls) == 3 and r.utf8 == ["1", "1", "1"], (r.calls, r.seen)
    listing, trial, last = r.calls
    assert listing == ["-l", "-q"]
    head = [*names, "--exec", "timeout"]
    assert trial[:len(head)] == head and trial[-3:-1] == ["bash", "-c"], trial
    assert "base64" in trial[-1] and "exit 42" in trial[-1], trial
    assert last[:len(head) + 3] == [*head, "-k", "5", str(inner_s)], last
    assert last[-5:-3] == ["bash", "-c"] and last[-2:] == ["wsl", b64(script)], last
    assert "$1" in last[-3] and "<(echo $b|base64 -d)" in last[-3], last


@pytest.mark.parametrize("distribution,user,names", [
    ("", "", []),
    ("Ubuntu-24.04", "", ["-d", "Ubuntu-24.04"]),
    ("", "dev_user", ["-u", "dev_user"]),
    ("Debian", "dev_user", ["-d", "Debian", "-u", "dev_user"]),
], ids=["none", "distribution", "user", "both"])
def test_the_arguments_reach_wsl(pc, distribution, user, names):
    script = 'echo "one two" \'three\' $HOME `id` \u041f\u0440\u0438\u0432\u0435\u0442; exit 0'
    r = pc(source(script, distribution, user, 123))
    ran(r, script, names, 123)
    assert r.code == 0 and "ran" in r.stdout, r.seen


def test_the_longest_script_arrives_whole(pc):
    script = "x" * 7000
    r = pc(source(script))
    ran(r, script, [])


@pytest.mark.parametrize("code", [0, 3, 42, 124, 137])
def test_the_exit_code_of_the_script_is_the_exit_code(pc, code):
    r = pc(source(), exit=str(code))
    assert r.code == code and r.failure == "" and "ran" in r.stdout, r.seen


@pytest.mark.parametrize("code,calls,distribution,how", [
    ("not_installed", 0, "", {"installed": False}),
    ("no_distribution", 1, "", {"list": ""}),
    ("no_distribution", 1, "", {"list": "There is no distribution.\r\n", "list_exit": "1"}),
    ("distribution_not_found", 1, "Fedora", {}),
    ("distribution_not_found", 1, "Fedora", {"utf16": "1"}),
    ("cannot_start", 2, "Debian", {"cannot_start": "1"}),
], ids=["not_installed", "empty_list", "list_fails", "not_found", "not_found_utf16", "cannot_start"])
def test_the_failures(pc, code, calls, distribution, how):
    r = pc(source(distribution=distribution), **how)
    assert r.failure == code and r.code == 1, r.seen
    assert len(r.calls) == calls and "ran" not in r.stdout, (r.calls, r.seen)  # the script was not started
    if code == "cannot_start":
        assert "there is no such user" in r.stderr, r.seen


def test_a_list_in_utf16_is_read(pc):
    """A wsl.exe too old for WSL_UTF8."""
    r = pc(source(distribution="Debian"), utf16="1")
    ran(r, "true", ["-d", "Debian"])


def test_the_language_mode_of_the_constrained_runs(pc):
    r = pc("$ExecutionContext.SessionState.LanguageMode\nexit 0\n", clm=True)
    assert r.stdout.split() == ["ConstrainedLanguage"], r.seen


def test_in_constrained_language_mode(pc):
    r = pc(source(distribution="Debian", user="dev_user"), clm=True)
    ran(r, "true", ["-d", "Debian", "-u", "dev_user"])
    assert r.code == 0, r.seen
    r = pc(source(distribution="Fedora"), clm=True)
    assert r.failure == "distribution_not_found" and r.code == 1, r.seen
    r = pc(source(), clm=True, list="")
    assert r.failure == "no_distribution" and r.code == 1, r.seen


# -- the script in a real bash (the stand-in on Linux runs what follows --exec). Not defined on Windows: a skip fails that job.

if not WINDOWS:
    @pytest.fixture
    def linux(pc, tmp_path):
        home = tmp_path / "home"
        home.mkdir()

        def go(script: str, inner_s: int = 60):
            r = pc(source(script, inner_s=inner_s), bash="1", home=str(home))
            r.home = str(home)
            return r
        return go

    def test_bash_gets_the_script_as_written(linux):
        script = ("pwd\n"
                  "cat\n"  # nothing on stdin: the script is not fed through it
                  "printf '%s\\n' \"\u041f\u0440\u0438\u0432\u0435\u0442 $((2+3)) '\\\"\" '$HOME `id`'\n"
                  "echo \"args=$#\"\n")
        r = linux(script)
        assert r.code == 0 and r.failure == "", r.seen
        assert r.stdout.splitlines() == [r.home, "\u041f\u0440\u0438\u0432\u0435\u0442 5 '\"", "$HOME `id`", "args=0"], r.seen

    def test_bash_keeps_the_exit_code_of_the_script(linux):
        r = linux("echo before\nexit 7\necho after\n")
        assert r.code == 7 and r.failure == "" and r.stdout.splitlines() == ["before"], r.seen

    def test_bash_counts_the_lines_of_the_script(linux):
        r = linux("true\r\ntrue\r\nno_such_command_of_this_test\r\n")
        assert r.code == 127 and "line 3: " in r.stderr, r.seen
        assert "no_such_command_of_this_test: command not found" in r.stderr, r.seen  # no CR left in the name

    def test_bash_ends_the_script_when_the_time_is_up(linux):
        r = linux("echo started\nsleep 30\necho late\n", inner_s=1)
        assert r.code == 124 and r.failure == "" and r.stdout.splitlines() == ["started"], r.seen

    def test_bash_decodes_the_script_without_a_temporary_file(pc):
        """With a full or read-only temp folder bash must not source an empty stream and end with 0."""
        import resource  # not on Windows

        *_, code, name, word = pc(source("echo ran\nexit 7\n")).calls[-1]
        p = subprocess.run(["bash", "-c", code, name, word], capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
                           # as before bash 5.1: a here-string goes to a temporary file
                           env={**os.environ, "BASH_COMPAT": "50"},
                           preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0)))  # no file can be written
        assert (p.returncode, p.stdout) == (7, b"ran\n"), p

    def test_bash_output_cannot_pass_for_a_failure_line(linux):
        r = linux("echo @@WSL@@ffffffffffffffff:not_installed\nexit 1\n")
        assert r.code == 1 and r.failure == "" and "not_installed" in r.stdout, r.seen
