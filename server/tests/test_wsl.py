# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""`support_exec shell=wsl` (PROTOCOL.md "Bash in WSL"): the source the relay builds (wsl.py), and the tool against the fake daemon. The
agent's script is what the journal, the job and the answers show; the built PowerShell source is only what goes to the PC.
The source is run by a real PowerShell in test_wsl_run.py."""
from __future__ import annotations

import base64
import hashlib
import re

import pytest

from conftest import run
from fake_daemon import DEFAULT_FEATURES
from it_support import mcp_tools, uia, wsl
from it_support.journal import quote_value
from test_ai_actions import FEATURES, ai_session
from test_jobs import job_of, journal_lines, until
from test_quick import launch, live_session, qenv  # noqa: F401  (qenv: fixture)
from test_tools import session

NONCE = "0123456789abcdef"
NONCE_RE = re.compile(r"@@WSL@@([0-9a-f]{16}):")
LONGEST_DISTRIBUTION, LONGEST_USER = "A" + "b" * 63, "a" + "b" * 31
# two lines, every kind of quote, what PowerShell and bash would expand, and Cyrillic
SCRIPT = 'echo "one two" \'three\' $HOME `id -u`\nprintf "\u041f\u0440\u0438\u0432\u0435\u0442"; exit 0'

WHY = {
    "not_installed": "wsl_not_installed: this PC has no WSL",
    "no_distribution": "wsl_no_distribution: WSL has no distribution for this Windows user",
    "distribution_not_found": "wsl_distribution_not_found: the PC user has no WSL distribution of this name; "
                              "list them with shell=powershell run_as=user: wsl -l -q",
    "cannot_start": "wsl_cannot_start: the distribution did not start a script "
                    "(unknown linux_user, no bash, timeout or base64 in it, or WSL itself failed)",
}
USER_ONLY = "wsl_user_only: WSL belongs to the logged-on user; leave run_as out or pass user"
NAMES_NEED_WSL = "bad_request: distribution and linux_user need shell=wsl"


def b64(script: str) -> str:
    return base64.b64encode(script.encode()).decode()


def build(script: str = "true", distribution: str = "", user: str = "", inner_s: int = 60) -> str:
    return wsl.build_command(script, distribution, user, inner_s, NONCE)


def nonce_of(command: str) -> str:
    return NONCE_RE.search(command).group(1)


def inner_of(command: str) -> int:
    """The seconds of the Linux `timeout` that runs the script."""
    return int(re.search(r"--exec timeout -k 5 (\d+) bash ", command).group(1))


def as_written(script: str) -> str:
    """The end of an AI_EXEC start line: length, hash and text of the script as the agent sent it."""
    shown = script.replace("\r\n", "\\n").replace("\n", "\\n")
    return f"command_length={len(script)} command_sha256={hashlib.sha256(script.encode()).hexdigest()} command={shown}"


def start_line(env, *words: str) -> str:
    (line,) = [ln for ln in journal_lines(env, "AI_EXEC") if "phase=start" in ln and all(w in ln for w in words)]
    return line


def sent_nothing(env, d) -> None:
    assert [m for m in d.received if m["t"] in ("exec", "job_start")] == []
    assert "AI_EXEC" not in env.journal() and not env.relay.jobs.by_id, env.journal()


def job_starts(d) -> list[dict]:
    return [m for m in d.job_requests if m["t"] == "job_start"]


async def execute(env, sid: str, command: str = SCRIPT, **args) -> dict:
    r = await env.tool("support_exec", {"session_id": sid, "command": command, "shell": "wsl", **args})
    assert not r["isError"], r["text"]
    return r["data"]


def pc_says(d, code: str, stderr: str = "") -> None:
    """The PC answers an exec as the built source does when WSL does not run the script."""
    send = type(d)._res  # the class's own: a second call replaces the first answer

    async def res(req, ok=True, **fields):
        if req["t"] == "exec":
            fields.update(exit_code=1, stdout=f"@@WSL@@{nonce_of(req['command'])}:{code}\r\n", stderr=stderr)
        await send(d, req, ok, **fields)

    d._res = res


# ------------------------------------------------------------------ wsl.py

def test_the_fixed_values():
    assert (wsl.SCRIPT_MAX, wsl.GRACE_S, wsl.MARKER) == (7000, 15, "@@WSL@@")
    assert wsl.CODES == ("not_installed", "no_distribution", "distribution_not_found", "cannot_start")
    assert issubclass(wsl.WslError, ValueError)


@pytest.mark.parametrize("char", ["x", "\u00e9", "\u20ac", "\U0001f600"], ids=["1_byte", "2_bytes", "3_bytes", "4_bytes"])
def test_the_longest_script_fits_the_command_line_and_one_byte_more_is_refused(char):
    size = len(char.encode())
    script = char * (7000 // size) + "x" * (7000 % size)
    assert len(script.encode()) == 7000
    built = build(script, LONGEST_DISTRIBUTION, LONGEST_USER, 7185)
    assert uia.encoded_length(built) <= uia.MAX_ENCODED
    assert b64(script) in built
    with pytest.raises(wsl.WslError, match="^script_too_long: the WSL script is 7001 bytes of UTF-8, at most 7000: "
                                           "write it to a file in parts, then run the file$"):
        build(script + "x", LONGEST_DISTRIBUTION, LONGEST_USER, 7185)


def test_the_script_is_in_the_source_only_as_base64():
    pieces = ['say "double"', "say 'single'", "$HOME/x", "`whoami`", "Q1'@Q2", 'Q3"; exit"', "\u041f\u0440\u0438\u0432\u0435\u0442"]
    script = "\n".join(pieces)
    built = build(script)
    assert built.isascii()
    for piece in pieces:
        assert piece not in built, piece
    assert base64.b64decode(re.search(r" wsl ([A-Za-z0-9+/=]+)", built).group(1)) == script.encode()


def test_crlf_becomes_lf_before_the_size_is_counted():
    assert build("echo a\r\necho b\r\n") == build("echo a\necho b\n")
    assert b64("echo a\necho b\n") in build("echo a\r\necho b\r\n")
    script = ("x" * 6 + "\r\n") * 1000  # 8000 bytes as sent, 7000 after
    assert b64(script.replace("\r\n", "\n")) in build(script)


def test_no_native_argument_holds_a_double_quote():
    """Windows PowerShell 5.1 loses a double quote inside an argument of a program."""
    built = build('echo "x"', "Ubuntu", "dev")
    calls = [ln for ln in built.splitlines() if "& $w" in ln]
    assert len(calls) == 3, built  # the list, the trial start, the script
    assert all('"' not in ln for ln in calls), calls


def test_the_names_are_in_the_source_only_when_given():
    built = build(distribution="Ubuntu-24.04", user="dev_user")
    assert all(word in built for word in ("'-d'", "'Ubuntu-24.04'", "'-u'", "'dev_user'")), built
    built = build(distribution="Ubuntu-24.04")
    assert "'-d'" in built and "'-u'" not in built
    built = build(user="dev_user")
    assert "'-u'" in built and "'-d'" not in built
    built = build()
    assert "'-d'" not in built and "'-u'" not in built


BAD_EITHER = ["-x", "a b", "a'b", "a;b", "a\n", 'a"b', "a$b"]
BAD_DISTRIBUTIONS = [*BAD_EITHER, ".a", "_a", "a" * 65]
BAD_USERS = [*BAD_EITHER, "Dev", "1a", "a.b", "a" * 33]


def test_the_name_patterns():
    for name in ("Ubuntu", "Ubuntu-24.04", "openSUSE_Leap.15", "2204", LONGEST_DISTRIBUTION):
        assert re.fullmatch(wsl.DISTRIBUTION_RE, name), name
        assert name in build(distribution=name)
    for name in ("root", "_svc", "a-b_1", LONGEST_USER):
        assert re.fullmatch(wsl.USER_RE, name), name
        assert name in build(user=name)
    for name in BAD_DISTRIBUTIONS:
        assert not re.fullmatch(wsl.DISTRIBUTION_RE, name), name
        with pytest.raises(wsl.WslError):
            build(distribution=name)
    for name in BAD_USERS:
        assert not re.fullmatch(wsl.USER_RE, name), name
        with pytest.raises(wsl.WslError):
            build(user=name)


@pytest.mark.parametrize("code", list(WHY))
def test_a_failure_line_with_this_calls_nonce(code):
    for end in ("", "\n", "\r\n"):
        assert wsl.failure(f"@@WSL@@{NONCE}:{code}{end}", NONCE) == code


@pytest.mark.parametrize("stdout", [
    "", "ok\n", "not_installed\n", "@@WSL@@:not_installed\n", "@@WSL@@ffffffffffffffff:not_installed\n",
    f"@@WSL@@{NONCE}:other\n", f"@@WSL@@{NONCE}:not_installed_x\n", f"@@WSL@@{NONCE}:\n",
], ids=["empty", "output", "bare_code", "no_nonce", "another_nonce", "unknown_code", "longer_code", "no_code"])
def test_what_is_not_a_failure_line(stdout):
    assert wsl.failure(stdout, NONCE) == ""


def test_a_call_without_a_nonce_has_no_failure_line():
    """powershell and cmd have none: their output is never read as a WSL failure."""
    assert wsl.failure("@@WSL@@:not_installed\n", "") == ""


# ------------------------------------------------------------------ the tool texts

@pytest.mark.parametrize("tools", [mcp_tools.TOOLS, mcp_tools.TOOLS_CONSENT], ids=["default", "consent"])
def test_the_texts_of_support_exec(tools):
    tool = next(t for t in tools if t["name"] == "support_exec")
    paragraph = ("shell=wsl: command is a bash script for the PC user's WSL, passed as it is: no quoting, at most 7000 bytes of UTF-8 "
                 "(longer: write it to a file in parts). UTF-8 output; no stdin; starts in the Linux home; needs bash, timeout and base64 "
                 "there. Always runs as the logged-on user. exit_code 124 = timeout_s passed. support_job_kill, the end of the session and "
                 "Abort may not reach processes inside WSL. ")
    assert paragraph in tool["description"]
    assert tool["description"].index("Write the script itself") < tool["description"].index(paragraph)
    props = tool["inputSchema"]["properties"]
    assert props["shell"]["enum"] == ["powershell", "cmd", "wsl"]
    assert props["command"]["description"] == ("PowerShell source (shell=powershell), a cmd line (shell=cmd) or a bash script (shell=wsl); "
                                               "no nested powershell -Command")
    assert props["distribution"]["description"] == "shell=wsl: the WSL distribution (default: WSL's own default)"
    assert props["distribution"]["pattern"] == "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
    assert props["linux_user"]["description"] == "shell=wsl: the Linux user (default: the distribution's own)"
    assert props["linux_user"]["pattern"] == "^[a-z_][a-z0-9_-]{0,31}$"
    assert props["run_as"]["description"] == "system (default; not with shell=wsl) or the logged-on user"
    assert not {"distribution", "linux_user"} & set(tool["inputSchema"]["required"])


# ------------------------------------------------------------------ the tool: what is sent, what is shown

def test_the_pc_gets_powershell_and_the_journal_and_the_answer_keep_the_script(env):
    async def go():
        d, pc_id, sid = await session(env)
        r = await env.tool("support_exec", {"session_id": sid, "command": SCRIPT, "shell": "wsl"})
        assert not r["isError"], r["text"]
        sent = d.last_exec
        assert (sent["shell"], sent["run_as"], sent["timeout_s"]) == ("powershell", "user", 75)
        assert sent["command"] != SCRIPT and b64(SCRIPT) in sent["command"] and inner_of(sent["command"]) == 60
        assert "'-d'" not in sent["command"] and "'-u'" not in sent["command"]
        data = r["data"]
        assert (data["exit_code"], data["duration_ms"], data["truncated"]) == (0, 7, False) and "ok" in data["stdout"]
        assert "@@WSL@@" not in r["text"] and b64(SCRIPT) not in r["text"]
        line = start_line(env)
        assert line.endswith(f"phase=start shell=wsl run_as=user timeout_s=60 {as_written(SCRIPT)}"), line
        journal = env.journal()
        assert "@@WSL@@" not in journal and b64(SCRIPT) not in journal and "wsl.exe" not in journal
        (end,) = [ln for ln in journal_lines(env, "AI_EXEC") if "phase=end" in ln]
        assert "phase=end exit_code=0 " in end and "error=" not in end
        await execute(env, sid)
        assert nonce_of(d.last_exec["command"]) != nonce_of(sent["command"])  # each call has its own
        await d.close()
    run(go())


@pytest.mark.parametrize("names,journaled", [
    ({"distribution": "Ubuntu-24.04", "linux_user": "dev_user-1"}, " distribution=Ubuntu-24.04 linux_user=dev_user-1"),
    ({"distribution": "Ubuntu-24.04"}, " distribution=Ubuntu-24.04"),
    ({"linux_user": "dev_user-1"}, " linux_user=dev_user-1"),
    ({"distribution": None, "linux_user": None}, ""),
], ids=["both", "distribution", "user", "null"])
def test_the_distribution_and_the_linux_user(env, names, journaled):
    async def go():
        d, pc_id, sid = await session(env)
        await execute(env, sid, run_as="user", **names)
        command = d.last_exec["command"]
        for key, flag in (("distribution", "'-d'"), ("linux_user", "'-u'")):
            if names.get(key):
                assert flag in command and f"'{names[key]}'" in command, command
            else:
                assert flag not in command, command
        line = start_line(env)
        assert line.endswith(f"phase=start shell=wsl run_as=user{journaled} timeout_s=60 {as_written(SCRIPT)}"), line
        await d.close()
    run(go())


@pytest.mark.parametrize("shell", ["powershell", "cmd"])
def test_the_other_shells_send_what_was_written(env, shell):
    async def go():
        d, pc_id, sid = await session(env)
        r = await env.tool("support_exec", {"session_id": sid, "command": "hostname", "shell": shell,
                                            "distribution": None, "linux_user": None})
        assert not r["isError"], r["text"]
        sent = d.last_exec
        assert (sent["command"], sent["shell"], sent["run_as"], sent["timeout_s"]) == ("hostname", shell, "system", 60)
        line = start_line(env)
        assert line.endswith(f"phase=start shell={shell} run_as=system timeout_s=60 {as_written('hostname')}"), line
        await d.close()
    run(go())


def test_scripts_at_the_limit_and_one_that_looks_like_nested_powershell(env):
    async def go():
        d, pc_id, sid = await session(env)
        crlf = ("x" * 6 + "\r\n") * 1000  # 8000 characters, 7000 bytes of UTF-8 after CRLF -> LF
        for script, names in (("\u00e9" * 3500, {}),
                              ("\U0001f600" * 1750, {"distribution": LONGEST_DISTRIBUTION, "linux_user": LONGEST_USER}),
                              (crlf, {}),
                              ('pwsh -c "$a = 2; $a"', {})):  # refused for shell=powershell only
            await execute(env, sid, script, **names)
            command = d.last_exec["command"]
            assert b64(script.replace("\r\n", "\n")) in command
            assert uia.encoded_length(command) <= uia.MAX_ENCODED
        assert any(ln.endswith(as_written(crlf)) for ln in journal_lines(env, "AI_EXEC"))  # length and hash of the original
        await d.close()
    run(go())


REFUSED = [
    ({"distribution": "Ubuntu"}, NAMES_NEED_WSL),
    ({"linux_user": "dev", "shell": "cmd"}, NAMES_NEED_WSL),
    ({"distribution": "Ubuntu", "shell": "powershell"}, NAMES_NEED_WSL),
    ({"shell": "wsl", "run_as": "system"}, USER_ONLY),
    ({"shell": "wsl", "command": "\u00e9" * 3501}, "script_too_long: the WSL script is 7002 bytes of UTF-8, at most 7000: "
                                                   "write it to a file in parts, then run the file"),
    ({"shell": "wsl", "command": "x" * 8001}, "8000"),
]


@pytest.mark.parametrize("background", [False, True], ids=["sync", "background"])
def test_a_refused_call_is_neither_journaled_nor_sent(env, background):
    async def go():
        d, pc_id, sid = await session(env)
        for args, why in REFUSED:
            r = await env.tool("support_exec", {"session_id": sid, "command": "true", "background": background, **args})
            assert r["isError"] and why in r["text"], (sorted(args), r["text"])
            sent_nothing(env, d)
        await d.close()
    run(go())


@pytest.mark.parametrize("background", [False, True], ids=["sync", "background"])
def test_a_bad_name_is_refused(env, background):
    """Also a trailing newline, which `$` of the schema's pattern lets through."""
    async def go():
        d, pc_id, sid = await session(env)
        for key, names in (("distribution", BAD_DISTRIBUTIONS), ("linux_user", BAD_USERS)):
            for name in names:
                r = await env.tool("support_exec", {"session_id": sid, "command": "true", "shell": "wsl",
                                                    "background": background, key: name})
                assert r["isError"] and key in r["text"], (key, name, r["text"])
                sent_nothing(env, d)
        await d.close()
    run(go())


# ------------------------------------------------------------------ timeouts

@pytest.mark.parametrize("asked,inner,outer", [(None, 60, 75), (1, 1, 16), (585, 585, 600), (586, 585, 600), (600, 585, 600)])
def test_the_timeouts_of_a_command(env, asked, inner, outer):
    async def go():
        d, pc_id, sid = await session(env)
        await execute(env, sid, **({} if asked is None else {"timeout_s": asked}))
        assert (inner_of(d.last_exec["command"]), d.last_exec["timeout_s"]) == (inner, outer)
        assert f" timeout_s={60 if asked is None else asked} command_length=" in start_line(env)
        await d.close()
    run(go())


@pytest.mark.parametrize("asked,inner,outer", [(None, 1800, 1815), (600, 600, 615), (7185, 7185, 7200), (7200, 7185, 7200)])
def test_the_timeouts_of_a_background_command(env, asked, inner, outer):
    async def go():
        d, pc_id, sid = await session(env)
        d.job_script = {"hold": True}
        data = await execute(env, sid, background=True, **({} if asked is None else {"timeout_s": asked}))
        (sent,) = job_starts(d)
        assert (inner_of(sent["command"]), sent["timeout_s"]) == (inner, outer)
        assert data["timeout_s"] == job_of(env, data["job_id"]).timeout_s == (1800 if asked is None else asked)
        await d.close()
    run(go())


def test_a_job_maximum_below_the_grace(env_factory):
    env = env_factory(settings={"job_max_timeout_s": 10, "job_default_timeout_s": 5})

    async def go():
        d, pc_id, sid = await session(env)
        d.job_script = {"hold": True}
        await execute(env, sid, background=True, timeout_s=10)
        (sent,) = job_starts(d)
        assert (inner_of(sent["command"]), sent["timeout_s"]) == (1, 10)
        await d.close()
    run(go())


# ------------------------------------------------------------------ a WSL failure and the script's own exit code

@pytest.mark.parametrize("code", list(WHY))
def test_a_wsl_failure_is_an_error(env, code):
    async def go():
        d, pc_id, sid = await session(env)
        pc_says(d, code, stderr="what wsl.exe said")
        r = await env.tool("support_exec", {"session_id": sid, "command": SCRIPT, "shell": "wsl"})
        assert r["isError"] and WHY[code] in r["text"], r["text"]
        assert "@@WSL@@" not in r["text"]
        assert ("what wsl.exe said" in r["text"]) == (code == "cannot_start"), r["text"]
        (end,) = [ln for ln in journal_lines(env, "AI_EXEC") if "phase=end" in ln]
        assert end.endswith(f"phase=end error=wsl_{code}"), end
        await d.close()
    run(go())


def test_the_stderr_of_a_start_that_failed_is_wrapped_and_cut(env):
    async def go():
        d, pc_id, sid = await session(env)
        pc_says(d, "cannot_start", stderr="e" * 299 + "!" + "#" * 100)
        r = await env.tool("support_exec", {"session_id": sid, "command": SCRIPT, "shell": "wsl"})
        assert r["isError"] and f"{WHY['cannot_start']}; stderr: " in r["text"], r["text"]
        assert "<untrusted:support" in r["text"] and "e" * 299 + "!" in r["text"] and "#" not in r["text"]
        pc_says(d, "cannot_start")
        r = await env.tool("support_exec", {"session_id": sid, "command": SCRIPT, "shell": "wsl"})
        assert r["isError"] and WHY["cannot_start"] in r["text"] and "stderr:" not in r["text"], r["text"]
        await d.close()
    run(go())


def test_what_the_script_returns_is_its_result(env):
    async def go():
        d, pc_id, sid = await session(env)
        for exit_code, stdout in ((1, "no\n"), (124, ""), (137, ""), (1, "@@WSL@@ffffffffffffffff:not_installed\n"),
                                  (0, "@@WSL@@:cannot_start\n")):
            d.exec_result = {"exit_code": exit_code, "stdout": stdout, "stderr": "", "truncated": False, "duration_ms": 7}
            data = await execute(env, sid)
            assert data["exit_code"] == exit_code and stdout in data["stdout"], data
        assert "error=wsl_" not in env.journal()
        d.exec_result = {"exit_code": 0, "stdout": "@@WSL@@:not_installed\n", "stderr": "", "truncated": False, "duration_ms": 7}
        r = await env.tool("support_exec", {"session_id": sid, "command": "hostname"})
        assert not r["isError"] and "@@WSL@@:not_installed" in r["data"]["stdout"], r["text"]
        await d.close()
    run(go())


def test_nobody_logged_on_is_said_as_for_any_command_of_the_user(env):
    async def go():
        d, pc_id, sid = await session(env)
        d.exec_result = {"ok": False, "error": "no_user"}  # no text of the PC: nothing random in the answer
        wsl_answer = await env.tool("support_exec", {"session_id": sid, "command": "true", "shell": "wsl"})
        ps_answer = await env.tool("support_exec", {"session_id": sid, "command": "hostname", "run_as": "user"})
        assert wsl_answer["isError"] and "no_user" in wsl_answer["text"] and wsl_answer["text"] == ps_answer["text"]
        await d.close()
    run(go())


def test_a_quick_pc(qenv):  # noqa: F811
    async def go():
        d, pc_id, _link = await launch(qenv, dkw={"features": DEFAULT_FEATURES, "quick": True})
        await live_session(qenv, pc_id)
        r = await qenv.tool("support_session_open", {"pc": pc_id, "purpose": "quick wsl", "kind": "ai"})
        assert not r["isError"], r["text"]
        sid = r["data"]["session_id"]
        r = await qenv.tool("support_exec", {"session_id": sid, "command": SCRIPT, "shell": "wsl", "run_as": "system"})
        assert r["isError"], r["text"]
        assert not [m for m in d.received if m["t"] == "exec"] and "AI_EXEC" not in qenv.journal()
        await execute(qenv, sid)
        assert (d.last_exec["shell"], d.last_exec["run_as"]) == ("powershell", "user")
        assert " shell=wsl run_as=user " in qenv.journal()
        await d.close()
    run(go())


# ------------------------------------------------------------------ the note and ai_action

def test_the_note_and_the_action_of_a_wsl_command(env):
    async def go():
        d, pc_id, sid, pid = await ai_session(env, features=FEATURES)
        note = "Lists the Linux files"
        data = await execute(env, sid, note=note)
        assert "note_not_shown" not in data
        assert d.last_exec["ai_action"] == {"code": "run_command", "by": pid, "note": note}
        assert start_line(env).endswith(f" timeout_s=60 note={quote_value(note, limit=200)} {as_written(SCRIPT)}")
        data = await execute(env, sid, note="see https://example.com")
        assert data["note_not_shown"].startswith("link: ")
        assert d.last_exec["ai_action"] == {"code": "run_command", "by": pid}
        assert " timeout_s=60 note_not_shown=link note=" in env.journal()
        await d.close()
    run(go())


def test_the_note_and_the_action_of_a_wsl_job(env):
    async def go():
        d, pc_id, sid, pid = await ai_session(env, features=FEATURES)
        d.job_script = {"hold": True}
        note = "Builds in Linux"
        await execute(env, sid, note=note, background=True)
        (sent,) = job_starts(d)
        assert sent["ai_action"] == {"code": "run_command", "by": pid, "note": note}
        line = start_line(env, "background=true")
        assert line.endswith(f" timeout_s=1800 note={quote_value(note, limit=200)} {as_written(SCRIPT)}"), line
        await d.close()
    run(go())


# ------------------------------------------------------------------ background jobs

def test_a_wsl_job_shows_the_script_and_sends_the_source(env):
    async def go():
        d, pc_id, sid = await session(env)
        d.job_script = {"hold": True}
        data = await execute(env, sid, background=True, distribution="Debian")
        jid = data["job_id"]
        assert data["state"] == "running" and data["timeout_s"] == 1800
        (sent,) = job_starts(d)
        assert (sent["shell"], sent["run_as"], sent["timeout_s"]) == ("powershell", "user", 1815)
        assert b64(SCRIPT) in sent["command"] and "'Debian'" in sent["command"]
        line = start_line(env, "background=true")
        assert line.endswith(f"phase=start background=true job_id={jid} shell=wsl run_as=user distribution=Debian timeout_s=1800 "
                             f"{as_written(SCRIPT)}"), line

        def as_the_agent_wrote(doc: dict) -> None:
            assert (doc["shell"], doc["run_as"], doc["timeout_s"]) == ("wsl", "user", 1800), doc
            assert doc["command"] == SCRIPT.replace("\n", " ") and "wsl_error" not in doc, doc

        r = await env.tool("support_job_status", {"job_id": jid})
        assert not r["isError"], r["text"]
        as_the_agent_wrote(r["data"])
        r = await env.tool("support_job_list", {"session_id": sid})
        (row,) = r["data"]["jobs"]
        as_the_agent_wrote(row)
        r = await env.tool("support_job_kill", {"job_id": jid})
        assert not r["isError"], r["text"]
        as_the_agent_wrote(r["data"])
        assert "@@WSL@@" not in env.journal() and b64(SCRIPT) not in env.journal()
        await d.close()
    run(go())


async def ended(env, jid: str) -> str:
    """Waits for the journal's end line of a job."""
    def lines() -> list[str]:
        return [ln for ln in journal_lines(env, "AI_EXEC") if f"phase=end job_id={jid}" in ln]
    await until(lines)
    return lines()[0]


@pytest.mark.parametrize("code", list(WHY))
def test_a_wsl_failure_of_a_job(env, code):
    async def go():
        d, pc_id, sid = await session(env)
        printed = []

        def script(m: dict) -> dict:
            printed.append(f"@@WSL@@{nonce_of(m['command'])}:{code}\r\n")
            return {"stdout": printed[-1], "exit_code": 1}

        d.job_script = script
        jid = (await execute(env, sid, background=True))["job_id"]
        end = await ended(env, jid)
        assert f" wsl_error={code}" in end, end
        st = (await env.tool("support_job_status", {"job_id": jid}))["data"]
        assert (st["state"], st["exit_code"], st["wsl_error"], st["shell"]) == ("exited", 1, code, "wsl"), st
        (row,) = (await env.tool("support_job_list", {"session_id": sid}))["data"]["jobs"]
        assert row["wsl_error"] == code
        out = (await env.tool("support_job_output", {"job_id": jid}))["data"]  # not changed: offsets stay true
        assert printed[0].strip() in out["data"] and st["stdout_total"] == len(printed[0])
        await d.close()
    run(go())


@pytest.mark.parametrize("shell,stdout,exit_code", [
    ("wsl", "done\n", 0),
    ("wsl", "", 124),  # timeout_s passed: the Linux `timeout` ended the script, the job exited
    ("wsl", "@@WSL@@ffffffffffffffff:not_installed\n", 1),
    ("powershell", "@@WSL@@:not_installed\n", 1),
], ids=["done", "timeout", "another_nonce", "powershell"])
def test_a_job_without_a_wsl_failure(env, shell, stdout, exit_code):
    async def go():
        d, pc_id, sid = await session(env)
        d.job_script = {"stdout": stdout, "exit_code": exit_code}
        r = await env.tool("support_exec", {"session_id": sid, "command": "true", "shell": shell, "background": True})
        assert not r["isError"], r["text"]
        jid = r["data"]["job_id"]
        assert "wsl_error" not in await ended(env, jid)
        st = (await env.tool("support_job_status", {"job_id": jid}))["data"]
        assert (st["state"], st["exit_code"], st["shell"]) == ("exited", exit_code, shell), st
        assert "wsl_error" not in st
        await d.close()
    run(go())
