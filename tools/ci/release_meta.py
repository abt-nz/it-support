#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Release metadata: consistency check, release notes and the `latest` decision (pr.yml and release.yml).

    release_meta.py [--root DIR] check [--tag vX.Y.Z] [--main-ref REF]
    release_meta.py [--root DIR] notes X.Y.Z
    release_meta.py is-latest X.Y.Z        (stdin: `git ls-remote --tags` output)

`check` verifies that server.json, server/pyproject.toml, the image label in server/Dockerfile, APP_VERSION in
server/src/it_support/app.py and CHANGELOG.md agree.
`--tag` also requires a final tag vX.Y.Z of that same version; `--main-ref` requires HEAD to be an ancestor of REF.
It prints `version=X.Y.Z` (GITHUB_OUTPUT format) on stdout. Messages go to stderr.
Exit status: 0 ok, 1 a check failed, 2 usage.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

IMAGE_REPO = "ghcr.io/abt-nz/it-support"
LABEL = "io.modelcontextprotocol.server.name"
NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION_RE = re.compile(rf"{NUMBER}\.{NUMBER}\.{NUMBER}")
# the registry refuses these on an OCI package: the version is part of `identifier`
OCI_FORBIDDEN = ("version", "registryBaseUrl", "fileSha256")


class Failure(Exception):
    """A file that cannot be read or does not have the expected shape."""


def read(root: Path, name: str) -> str:
    try:
        return (root / name).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Failure(f"cannot read {name}: {exc}") from None


def changelog_section(text: str, version: str) -> str:
    """The body of the `## [version]` section, without its heading; "" when there is none."""
    body: list[str] = []
    inside = False
    for line in text.splitlines():
        if line.startswith("## "):
            if inside:
                break
            inside = re.match(rf"## \[{re.escape(version)}\](\s|$)", line) is not None
        elif inside:
            body.append(line)
    return "\n".join(body).strip()


def image_label(dockerfile: str) -> str | None:
    """The value of the server-name label (one `LABEL name="value"` line; the last one wins, as in docker)."""
    found = re.findall(rf'^LABEL[ \t]+{re.escape(LABEL)}="([^"]*)"[ \t]*$', dockerfile, re.MULTILINE)
    return found[-1] if found else None


def app_version(source: str) -> str | None:
    """The value of the one `APP_VERSION = "X.Y.Z"` line; None when there is no such line or more than one."""
    lines = re.findall(r"^APP_VERSION\b.*$", source, re.MULTILINE)
    if len(lines) != 1:
        return None
    found = re.fullmatch(rf'APP_VERSION = "({VERSION_RE.pattern})"[ \t]*', lines[0])
    return found[1] if found else None


def consistency(root: Path) -> tuple[str, list[str]]:
    """(version of server/pyproject.toml, list of disagreements)."""
    try:
        version = tomllib.loads(read(root, "server/pyproject.toml"))["project"]["version"]
    except (tomllib.TOMLDecodeError, KeyError, TypeError) as exc:
        raise Failure(f"server/pyproject.toml has no [project] version: {exc}") from None
    try:
        server = json.loads(read(root, "server.json"))
    except json.JSONDecodeError as exc:
        raise Failure(f"server.json is not valid JSON: {exc}") from None
    if not isinstance(server, dict):
        raise Failure("server.json is not a JSON object")

    errors: list[str] = []
    if server.get("version") != version:
        errors.append(f"server.json version is {server.get('version')!r}, server/pyproject.toml has {version!r}")
    description = server.get("description")
    if not isinstance(description, str) or not 1 <= len(description) <= 100:
        errors.append("server.json description must be 1 to 100 characters (the registry's limit)")

    packages = server.get("packages")
    if not isinstance(packages, list) or len(packages) != 1 or not isinstance(packages[0], dict):
        errors.append("server.json must list exactly one package")
    else:
        package = packages[0]
        if package.get("registryType") != "oci":
            errors.append(f"server.json package registryType is {package.get('registryType')!r}, expected 'oci'")
        expected = f"{IMAGE_REPO}:{version}"
        if package.get("identifier") != expected:
            errors.append(f"server.json package identifier is {package.get('identifier')!r}, expected {expected!r}")
        transport = package.get("transport")
        if not isinstance(transport, dict) or transport.get("type") != "streamable-http":
            errors.append("server.json package transport type must be 'streamable-http'")
        for key in OCI_FORBIDDEN:
            if key in package:
                errors.append(f"server.json package must not have {key!r} (an OCI package carries it in 'identifier')")

    label = image_label(read(root, "server/Dockerfile"))
    if label is None:
        errors.append(f'server/Dockerfile has no line LABEL {LABEL}="..."')
    elif label != server.get("name"):
        errors.append(f"server/Dockerfile label {LABEL} is {label!r}, server.json name is {server.get('name')!r}")

    app = app_version(read(root, "server/src/it_support/app.py"))
    if app is None:
        errors.append('server/src/it_support/app.py must have exactly one line APP_VERSION = "X.Y.Z"')
    elif app != version:
        errors.append(f"server/src/it_support/app.py APP_VERSION is {app!r}, server/pyproject.toml has {version!r}")

    if not changelog_section(read(root, "CHANGELOG.md"), str(version)):
        errors.append(f"CHANGELOG.md has no non-empty '## [{version}]' section")
    return str(version), errors


def tag_errors(tag: str, version: str) -> list[str]:
    if not tag.startswith("v") or not VERSION_RE.fullmatch(tag[1:]):
        return [f"tag {tag!r} is not a final version tag vX.Y.Z"]
    if tag[1:] != version:
        return [f"tag {tag!r} disagrees with the version {version!r} of server/pyproject.toml"]
    return []


def ancestry_errors(root: Path, ref: str) -> list[str]:
    result = subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", "HEAD", ref],
                            capture_output=True, text=True)
    if result.returncode == 0:
        return []
    if result.returncode == 1:
        return [f"the tagged commit is not on {ref}: tag a commit that is already on main"]
    return [f"git cannot compare HEAD with {ref}: {result.stderr.strip()}"]


def is_latest(version: str, ls_remote: str) -> bool:
    """True when no final tag in `git ls-remote --tags` output is higher than `version`."""
    def key(text: str) -> tuple[int, ...]:
        return tuple(int(part) for part in text.split("."))

    tags = re.findall(rf"\srefs/tags/v({VERSION_RE.pattern})$", ls_remote, re.MULTILINE)
    return all(key(tag) <= key(version) for tag in tags)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="release_meta.py", description="release metadata of it-support")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2], help="repository root")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="server.json, pyproject.toml, image label, APP_VERSION and CHANGELOG.md agree")
    check.add_argument("--tag", help="the release tag, vX.Y.Z")
    check.add_argument("--main-ref", help="require HEAD to be an ancestor of this ref")
    sub.add_parser("notes", help="print the CHANGELOG.md section of a version").add_argument("version")
    sub.add_parser("is-latest", help="print true when no tag on stdin is higher").add_argument("version")
    args = parser.parse_args(argv)

    try:
        if args.command == "is-latest":
            if not VERSION_RE.fullmatch(args.version):
                raise Failure(f"{args.version!r} is not a version X.Y.Z")
            print("true" if is_latest(args.version, sys.stdin.read()) else "false")
            return 0
        if args.command == "notes":
            notes = changelog_section(read(args.root, "CHANGELOG.md"), args.version)
            if not notes:
                raise Failure(f"CHANGELOG.md has no non-empty '## [{args.version}]' section")
            print(notes)
            return 0
        version, errors = consistency(args.root)
        if args.tag is not None:
            errors += tag_errors(args.tag, version)
        if args.main_ref is not None:
            errors += ancestry_errors(args.root, args.main_ref)
    except Failure as exc:
        errors = [str(exc)]
    if errors:
        for error in errors:
            print(f"release_meta: {error}", file=sys.stderr)
        return 1
    print(f"version={version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
