#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Known vulnerabilities in our dependencies (.github/workflows/dependency-scan.yml; docs/ci.md, "Dependency scan").

    vuln_scan.py go | python | image <ref> | published-image <ref> | exceptions

The script runs the scanner itself, so nothing raw reaches the log: only advisory ids, packages and versions. Before
each scan the same scanner must report a known vulnerable input (the canary). `exceptions` only validates the file.
Exit status: 0 clean or skipped, 1 vulnerability found or an expired exception, 2 could not check (usage errors too).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
EXCEPTIONS = HERE / "vuln-exceptions.toml"
CHECK_PUBLIC = HERE / "check-public-image.sh"
LOCKS = ("server/requirements.lock.txt", "server/requirements-test.lock.txt", "server/requirements-build.lock.txt")

# seconds: the pauses before the second and the third attempt, then the limit of one attempt
PAUSES = (20, 60)
OSV_TIMEOUT = 240
GO_CANARY_TIMEOUT = 300
GO_TIMEOUT = 420
CANARY_BUILD_TIMEOUT = 120
PUBLIC_TIMEOUT = 300
PULL_TIMEOUT = 300

# command: number of arguments
COMMANDS = {"go": 0, "python": 0, "image": 1, "published-image": 1, "exceptions": 0}
SCANS = ("go", "python", "image")
MIN_IMAGE_PACKAGES = 50
MAX_DAYS = 90
MAX_REASON = 200

# The canary inputs are written at run time: committed manifests would be read as ours by the dependency graph.
GO_CANARY_ADVISORY = "GO-2021-0113"
GO_CANARY_MOD = "module canary\n\ngo 1.21\n\nrequire golang.org/x/text v0.3.5\n"
GO_CANARY_MAIN = """package main

import (
	"os"

	"golang.org/x/text/language"
)

func main() {
	language.Parse(os.Args[0])
}
"""
PYTHON_CANARY_ADVISORY = "GHSA-3f63-hfp8-52jq"
PYTHON_CANARY_LOCK = "pillow==10.0.0\n"
IMAGE_CANARY_ADVISORY = "DEBIAN-CVE-2025-64505"
IMAGE_CANARY_FILES = {
    "Dockerfile": "FROM scratch\nCOPY os-release /etc/os-release\nCOPY status /var/lib/dpkg/status\n",
    "os-release": 'ID=debian\nVERSION_ID="13"\n',
    "status": (
        "Package: libpng16-16t64\nStatus: install ok installed\nSource: libpng1.6\n"
        "Version: 1.6.48-1\nArchitecture: amd64\n\n"
    ),
}


class CouldNotCheck(Exception):
    """No verdict. The message holds only our own words; `retry` says whether another attempt can help."""

    def __init__(self, message: str, retry: bool = True):
        super().__init__(message)
        self.retry = retry


@dataclass
class Hit:
    id: str
    aliases: tuple[str, ...]
    package: str
    version: str
    red: bool


@dataclass
class Exc:
    scan: str
    id: str
    package: str
    reason: str
    expires: date


@dataclass
class Verdict:
    red: list[Hit]
    excepted: list[Hit]
    listed: list[Hit]
    expired: list[Exc]
    unused: list[Exc]


# ---- reading scanner output ---------------------------------------------------------------------------------------


def need(obj: object, key: str, kind: type, what: str):
    """obj[key], which must exist and have this type; a string must not be empty."""
    if not isinstance(obj, dict) or not isinstance(obj.get(key), kind) or (kind is str and not obj[key]):
        raise CouldNotCheck(f"{what}: `{key}` is missing or has a wrong type")
    return obj[key]


def strings(value: object, what: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise CouldNotCheck(f"{what}: expected a list of strings")
    return value


def normalise(name: str) -> str:
    """A Python package name as PyPI compares it."""
    return re.sub(r"[-_.]+", "-", name).lower()


def merge(hits: list[Hit]) -> list[Hit]:
    """One hit per (id, package, version); red wins."""
    merged: dict[tuple[str, str, str], Hit] = {}
    for hit in hits:
        key = (hit.id, hit.package, hit.version)
        old = merged.get(key)
        if old is None:
            merged[key] = hit
        else:
            old.red = old.red or hit.red
            old.aliases = tuple(sorted(set(old.aliases) | set(hit.aliases)))
    return [merged[key] for key in sorted(merged)]


def go_directives(text: str) -> dict[str, str]:
    """The `module`, `go` and `toolchain` lines of a go.mod."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        words = line.split("//")[0].split()
        if len(words) == 2 and words[0] in ("module", "go", "toolchain"):
            found[words[0]] = words[1].strip('"')
    if "module" not in found or "go" not in found:
        raise CouldNotCheck("go.mod: no `module` or `go` line", retry=False)
    return found


def go_version_matches(found: str, directives: dict[str, str]) -> bool:
    if "toolchain" in directives:
        return found == directives["toolchain"]
    wanted = directives["go"]
    if re.fullmatch(r"\d+\.\d+", wanted):
        return re.fullmatch(rf"go{re.escape(wanted)}(\.\d+)?", found) is not None
    return found == f"go{wanted}"


def decode_stream(text: str) -> list[object]:
    """Concatenated JSON values, all of the text."""
    decoder = json.JSONDecoder()
    space = re.compile(r"\s*")
    values: list[object] = []
    position = space.match(text).end()
    while position < len(text):
        try:
            value, position = decoder.raw_decode(text, position)
        except (ValueError, RecursionError):
            raise CouldNotCheck("govulncheck output is not a complete JSON stream") from None
        values.append(value)
        position = space.match(text, position).end()
    return values


def parse_govulncheck(text: str, go_mod_text: str) -> list[Hit]:
    what = "govulncheck output"
    directives = go_directives(go_mod_text)
    messages: list[tuple[str, dict]] = []
    for message in decode_stream(text):
        if not isinstance(message, dict) or len(message) != 1:
            raise CouldNotCheck(f"{what}: a message with an unknown shape")
        ((kind, body),) = message.items()
        if kind not in ("config", "SBOM", "progress", "osv", "finding") or not isinstance(body, dict):
            raise CouldNotCheck(f"{what}: a message with an unknown shape")
        messages.append((kind, body))
    if not messages or messages[0][0] != "config":
        raise CouldNotCheck(f"{what}: it does not start with `config`")

    config = messages[0][1]
    if need(config, "scan_mode", str, what) != "source" or need(config, "scan_level", str, what) != "symbol":
        raise CouldNotCheck(f"{what}: not a source scan at symbol level")
    if not go_version_matches(need(config, "go_version", str, what), directives):
        raise CouldNotCheck("govulncheck did not analyse with the Go version of daemon/go.mod", retry=False)

    loaded = False
    aliases: dict[str, list[str]] = {}
    for kind, body in messages:
        if kind == "SBOM":
            loaded = directives["module"] in strings(need(body, "roots", list, what), what) or loaded
        elif kind == "osv":
            aliases[need(body, "id", str, what)] = strings(body["aliases"], what) if "aliases" in body else []
    if not loaded:
        raise CouldNotCheck(f"{what}: the main package of the module was not loaded")

    hits = []
    for kind, body in messages:
        if kind != "finding":
            continue
        advisory = need(body, "osv", str, what)
        trace = need(body, "trace", list, what)
        if advisory not in aliases or not trace:
            raise CouldNotCheck(f"{what}: a finding without its advisory or its trace")
        module = need(trace[0], "module", str, what)
        version = need(trace[0], "version", str, what)
        function = trace[0].get("function", "")
        if not isinstance(function, str):
            raise CouldNotCheck(f"{what}: `function` has a wrong type")
        hits.append(Hit(advisory, tuple(aliases[advisory]), module, version, bool(function)))
    return merge(hits)


def has_fix(vulnerability: dict, ecosystem: str, name: str) -> bool:
    """Whether the advisory names a fixed version of this package in this Debian release."""
    what = "osv-scanner output"
    found = fixed = False
    for affected in need(vulnerability, "affected", list, what):
        if not isinstance(affected, dict):
            raise CouldNotCheck(f"{what}: `affected` has a wrong type")
        package = affected.get("package")
        if not isinstance(package, dict) or package.get("ecosystem") != ecosystem or package.get("name") != name:
            continue
        found = True
        for span in need(affected, "ranges", list, what):
            for event in need(span, "events", list, what):
                if not isinstance(event, dict):
                    raise CouldNotCheck(f"{what}: `events` has a wrong type")
                fixed = fixed or "fixed" in event
    if not found:
        raise CouldNotCheck(f"{what}: an advisory without an entry for the package and its release")
    return fixed


def parse_osv(text: str, kind: str, expected) -> list[Hit]:
    """`expected` proves the coverage. python: {lock file path: {(name, version)}}; image: the least package count."""
    what = "osv-scanner output"
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise CouldNotCheck(f"{what}: not valid JSON") from None
    results = need(data, "results", list, what)
    if not results:
        raise CouldNotCheck(f"{what}: nothing was scanned")

    hits: list[Hit] = []
    reported: dict[str, set[tuple[str, str]]] = {}
    count = 0
    for result in results:
        path = os.path.normpath(need(need(result, "source", dict, what), "path", str, what))
        for entry in need(result, "packages", list, what):
            package = need(entry, "package", dict, what)
            name = need(package, "name", str, what)
            version = need(package, "version", str, what)
            ecosystem = need(package, "ecosystem", str, what)
            if kind == "image" and not re.fullmatch(r"Debian:\d+", ecosystem):
                raise CouldNotCheck(f"{what}: a package that is not of a Debian release")
            count += 1
            reported.setdefault(path, set()).add((normalise(name), version))
            if "vulnerabilities" not in entry and not entry.get("groups"):
                continue
            groups = []
            for group in need(entry, "groups", list, what):
                ids = strings(need(group, "ids", list, what), what)
                groups.append((ids, strings(need(group, "aliases", list, what), what)))
            for vulnerability in need(entry, "vulnerabilities", list, what):
                advisory = need(vulnerability, "id", str, what)
                aliases = set(strings(vulnerability["aliases"], what) if "aliases" in vulnerability else [])
                for ids, group_aliases in groups:
                    if advisory in ids:
                        aliases.update(group_aliases)
                aliases.discard(advisory)
                red = has_fix(vulnerability, ecosystem, name) if kind == "image" else True
                hits.append(Hit(advisory, tuple(sorted(aliases)), name, version, red))

    if kind == "python":
        if not expected or not all(expected.values()):
            raise CouldNotCheck("no package was read from a lock file", retry=False)
        for lock, wanted in expected.items():
            missing = wanted - reported.get(os.path.normpath(str(lock)), set())
            if missing:
                raise CouldNotCheck(f"{what}: {len(missing)} entries of a lock file are missing")
    elif kind == "image":
        if count < expected:
            raise CouldNotCheck(f"{what}: only {count} packages, at least {expected} expected")
    else:
        raise CouldNotCheck("unknown kind of scan", retry=False)
    return merge(hits)


def lock_entries(text: str) -> set[tuple[str, str]]:
    """(normalised name, version) of every requirement. A line of any other form is refused, not left out: the scanner
    may skip it without a word, and the dependency would not be scanned."""
    found = re.findall(r"^([A-Za-z0-9._-]+)==([^\s;\\]+)", text, re.MULTILINE)
    # every line that is not blank, a comment or a continuation holds one requirement
    unread = len(re.findall(r"^[^#\s]", text, re.MULTILINE)) - len(found)
    if unread:
        raise CouldNotCheck(f"{unread} line(s) of a lock file cannot be read", retry=False)
    return {(normalise(name), version) for name, version in found}


# ---- exceptions and verdict ----------------------------------------------------------------------------------------


def load_exceptions(text: str, today: date) -> list[Exc]:
    def bad(why: str) -> CouldNotCheck:
        return CouldNotCheck(f"vuln-exceptions.toml: {why}", retry=False)

    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise bad(f"not valid TOML: {' '.join(str(exc).split())}") from None
    entries = data.pop("exception", [])
    if data or not isinstance(entries, list):
        raise bad("only [[exception]] tables are allowed")

    keys = ("scan", "id", "package", "reason", "expires")
    exceptions: list[Exc] = []
    seen = set()
    for number, entry in enumerate(entries, 1):
        if not isinstance(entry, dict) or set(entry) != set(keys):
            raise bad(f"entry {number}: the keys must be exactly {', '.join(keys)}")
        for key in keys[:4]:
            value = entry[key]
            if not isinstance(value, str) or not value.strip() or value.splitlines() != [value]:
                raise bad(f"entry {number}: `{key}` must be one non-empty line")
        if entry["scan"] not in SCANS:
            raise bad(f"entry {number}: `scan` must be one of {', '.join(SCANS)}")
        if len(entry["reason"]) > MAX_REASON:
            raise bad(f"entry {number}: `reason` is longer than {MAX_REASON} characters")
        expires = entry["expires"]
        # a TOML date-time is a subclass of date: refuse it too
        if type(expires) is not date:
            raise bad(f"entry {number}: `expires` must be a date, YYYY-MM-DD")
        if expires > today + timedelta(days=MAX_DAYS):
            raise bad(f"entry {number}: `expires` is more than {MAX_DAYS} days ahead")
        identity = (entry["scan"], entry["id"], entry["package"])
        if identity in seen:
            raise bad(f"entry {number}: the same scan, id and package as an earlier entry")
        seen.add(identity)
        exceptions.append(Exc(**entry))
    return exceptions


def judge(hits: list[Hit], exceptions: list[Exc], scan: str, today: date) -> Verdict:
    name = normalise if scan == "python" else str
    mine = [exc for exc in exceptions if exc.scan == scan]
    verdict = Verdict([], [], [], [exc for exc in mine if exc.expires < today], [])
    used = set()
    for hit in hits:
        if not hit.red:
            verdict.listed.append(hit)
            continue
        matching = [
            number
            for number, exc in enumerate(mine)
            if name(exc.package) == name(hit.package) and (exc.id == hit.id or exc.id in hit.aliases)
        ]
        used.update(matching)
        # `expires` is the last valid day
        hidden = any(mine[number].expires >= today for number in matching)
        (verdict.excepted if hidden else verdict.red).append(hit)
    verdict.unused = [exc for number, exc in enumerate(mine) if number not in used]
    return verdict


# ---- running the scanners ------------------------------------------------------------------------------------------


def run(step: str, argv: list[str], timeout: float, **options) -> subprocess.CompletedProcess:
    """Run a command with its output captured: none of it is ever printed."""
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, **options)
    except subprocess.TimeoutExpired:
        raise CouldNotCheck(f"{step}: no answer within {timeout} s") from None
    except OSError:
        raise CouldNotCheck(f"{step}: cannot start {argv[0]}") from None


def failed(step: str, result: subprocess.CompletedProcess) -> CouldNotCheck:
    errors = result.stderr.decode("utf-8", "replace")
    message = f"{step}: exit {result.returncode}, {len(errors.splitlines())} line(s) on stderr"
    plugin = re.search(r"^Error running ([a-z0-9/_-]+) ", errors, re.MULTILINE)
    if plugin:
        message += f", plugin {plugin.group(1)}"
    return CouldNotCheck(message)


def attempts(action):
    for number in range(len(PAUSES) + 1):
        try:
            return action()
        except CouldNotCheck as exc:
            if not exc.retry or number == len(PAUSES):
                raise
            print(f"attempt {number + 1} of {len(PAUSES) + 1} failed: {exc}", flush=True)
            time.sleep(PAUSES[number])


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise CouldNotCheck(f"cannot read {path.name}", retry=False) from None


def expect_red(hits: list[Hit], advisory: str) -> None:
    if not any(hit.red and (hit.id == advisory or advisory in hit.aliases) for hit in hits):
        raise CouldNotCheck(f"canary: {advisory} was not reported")


def govulncheck(step: str, directory: Path, timeout: float, **extra: str) -> str:
    env = {key: value for key, value in os.environ.items() if key not in ("GOVERSION", "GOFLAGS")}
    env.update(GOOS="windows", GOARCH="amd64", CGO_ENABLED="0", GOTOOLCHAIN="local", GOWORK="off", **extra)
    result = run(step, ["govulncheck", "-format", "json", "./..."], timeout, cwd=directory, env=env)
    if result.returncode != 0:
        raise failed(step, result)
    return result.stdout.decode("utf-8", "replace")


def go_canary(daemon: dict[str, str]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        (directory / "go.mod").write_text(GO_CANARY_MOD, encoding="utf-8")
        (directory / "main.go").write_text(GO_CANARY_MAIN, encoding="utf-8")
        output = govulncheck("canary", directory, GO_CANARY_TIMEOUT, GOFLAGS="-mod=mod")
    # the canary module, judged by the Go version the daemon is judged by
    go_mod = "module canary\n" + "".join(f"{key} {daemon[key]}\n" for key in ("go", "toolchain") if key in daemon)
    expect_red(parse_govulncheck(output, go_mod), GO_CANARY_ADVISORY)


def scan_go() -> list[Hit]:
    directory = ROOT / "daemon"
    go_mod = read(directory / "go.mod")
    daemon = go_directives(go_mod)
    attempts(lambda: go_canary(daemon))
    return attempts(lambda: parse_govulncheck(govulncheck("go scan", directory, GO_TIMEOUT), go_mod))


def osv_scanner(step: str, options: list[str], targets: list[str]) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / "result.json"
        # in place of any osv-scanner.toml the scanner would find: only vuln-exceptions.toml may hide a hit
        config = Path(tmp) / "osv-scanner.toml"
        config.write_text("", encoding="utf-8")
        argv = ["osv-scanner", "scan", *options, "--all-packages", "--verbosity", "error", "--format", "json"]
        argv += ["--config", str(config)]
        result = run(step, [*argv, "--output-file", str(output), *targets], OSV_TIMEOUT)
        # 1 can come with partial results after an error: anything on stderr means the scan is not complete
        if result.returncode not in (0, 1) or result.stderr:
            raise failed(step, result)
        try:
            return output.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise CouldNotCheck(f"{step}: osv-scanner wrote no readable output") from None


def python_once(step: str, expected: dict[str, set[tuple[str, str]]]) -> list[Hit]:
    targets = [word for lock in expected for word in ("-L", f"requirements.txt:{lock}")]
    return parse_osv(osv_scanner(step, ["source", "--no-resolve"], targets), "python", expected)


def python_canary() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        lock = Path(tmp).resolve() / "requirements.txt"
        lock.write_text(PYTHON_CANARY_LOCK, encoding="utf-8")
        hits = python_once("canary", {str(lock): lock_entries(PYTHON_CANARY_LOCK)})
    expect_red(hits, PYTHON_CANARY_ADVISORY)


def scan_python() -> list[Hit]:
    expected = {str(ROOT / name): lock_entries(read(ROOT / name)) for name in LOCKS}
    attempts(python_canary)
    return attempts(lambda: python_once("python scan", expected))


def image_once(step: str, ref: str, least: int) -> list[Hit]:
    options = ["image", "--x-no-default-plugins", "--x-plugins", "os/dpkg"]
    return parse_osv(osv_scanner(step, options, [ref]), "image", least)


def image_canary() -> None:
    tag = f"it-support-scan-canary:{os.getpid()}"
    with tempfile.TemporaryDirectory() as tmp:
        for name, content in IMAGE_CANARY_FILES.items():
            (Path(tmp) / name).write_text(content, encoding="utf-8")
        result = run("canary image build", ["docker", "build", "--quiet", "-t", tag, tmp], CANARY_BUILD_TIMEOUT)
        if result.returncode != 0:
            raise failed("canary image build", result)
    try:
        expect_red(image_once("canary", tag, 1), IMAGE_CANARY_ADVISORY)
    finally:
        # a failed removal does not change the verdict
        with contextlib.suppress(CouldNotCheck):
            run("canary image removal", ["docker", "rmi", "-f", tag], 60)


def scan_image(ref: str) -> list[Hit]:
    attempts(image_canary)
    return attempts(lambda: image_once("image scan", ref, MIN_IMAGE_PACKAGES))


def is_public(ref: str) -> bool:
    result = run("public image check", ["bash", str(CHECK_PUBLIC), ref], PUBLIC_TIMEOUT)
    # check-public-image.sh: 0 public, 1 not public, anything else not known
    if result.returncode not in (0, 1):
        raise failed("public image check", result)
    return result.returncode == 0


def pull(ref: str) -> None:
    result = run("docker pull", ["docker", "pull", "--quiet", ref], PULL_TIMEOUT)
    if result.returncode != 0:
        raise failed("docker pull", result)


# ---- output --------------------------------------------------------------------------------------------------------


def clean(value: str) -> str:
    """A value from outside, made unable to start a workflow command or a new line."""
    return re.sub(r"[^A-Za-z0-9._:+~@/-]", "?", value)[:120]


def report(command: str, verdict: Verdict) -> int:
    def line(hit: Hit) -> str:
        return f"{clean(hit.id)} {clean(hit.package)} {clean(hit.version)}"

    for hit in verdict.red:
        print(f"VULNERABLE {line(hit)}")
    for hit in verdict.excepted:
        print(f"excepted {line(hit)}")
    if verdict.listed:
        print(f"::group::listed, not failing ({len(verdict.listed)})")
        for hit in verdict.listed:
            print(f"listed {line(hit)}")
        print("::endgroup::")
    for exc in verdict.expired:
        print(f"expired exception {clean(exc.id)} {clean(exc.package)} (valid until {exc.expires.isoformat()})")
    for exc in verdict.unused:
        print(f"note: unused exception {clean(exc.id)} {clean(exc.package)}")

    # one annotation per run: scripts/session-snapshot.sh reads its title
    if verdict.red:
        number = len({hit.id for hit in verdict.red})
        noun = "advisory" if number == 1 else "advisories"
        print(f"::error title=Vulnerability found::{command}: {number} {noun}")
        return 1
    if verdict.expired:
        print(f"::error title=Exception expired::{command}: {len(verdict.expired)} to renew or remove")
        return 1
    print("nothing to fail on")
    return 0


def check(command: str, args: list[str]) -> int:
    print(f"dependency scan: {command}", flush=True)
    today = datetime.now(timezone.utc).date()
    exceptions = load_exceptions(read(EXCEPTIONS), today)
    if command == "exceptions":
        # an expired entry only gets a note here: a date must not turn a required check red
        for exc in exceptions:
            if exc.expires < today:
                print(f"note: expired exception {clean(exc.id)} {clean(exc.package)}")
        print(f"{len(exceptions)} exception(s), well formed")
        return 0
    if command == "go":
        hits = scan_go()
    elif command == "python":
        hits = scan_python()
    else:
        ref = args[0]
        if command == "published-image":
            if not attempts(lambda: is_public(ref)):
                print(f"::notice title=Published image not scanned::{clean(ref)} cannot be pulled without credentials")
                return 0
            attempts(lambda: pull(ref))
        hits = scan_image(ref)
    scan = "image" if command == "published-image" else command
    return report(command, judge(hits, exceptions, scan, today))


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or COMMANDS.get(argv[0]) != len(argv) - 1 or any(word.startswith("-") for word in argv[1:]):
        print("usage: vuln_scan.py go | python | image <ref> | published-image <ref> | exceptions", file=sys.stderr)
        return 2
    command = argv[0]
    try:
        return check(command, argv[1:])
    except CouldNotCheck as exc:
        message = str(exc)
    except BaseException as exc:  # a traceback could quote scanner text, and its exit 1 would mean "vulnerable"
        message = f"internal error ({type(exc).__name__})"
    print(f"::error title=Could not check::{command}: {message}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
