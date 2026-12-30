# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The route filter of deploy/Caddyfile.example. It must match the raw request URI, the string reverse_proxy forwards: a
`path` matcher checks the cleaned path: /admin/../view/viewer.js is cleaned to /view/viewer.js, so it passes a /view/* matcher,
but the relay receives /admin/../view/viewer.js. The regex is taken from the file and run here with Python; tools/ci/check-caddy-example.py runs the same file in a real Caddy."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

CADDYFILE = Path(__file__).resolve().parents[2] / "deploy" / "Caddyfile.example"
RELAY_LINE = r"(?m)^[ \t]*@relay expression \{http\.request\.uri\}\.matches\('([^'\n]*)'\)[ \t]*$"
UUID = "3f2b8c1e-9a4d-4e6b-8f10-2c5d7a9b0e13"

ALLOWED = [
    "/tunnel",
    "/enroll",
    "/dist/manifest.json",
    "/dist/manifest.sig",
    "/dist/update-report",
    "/dist/file?name=it-support-daemon.exe&v=1.2.3",
    "/dist/installer?k=AbC-123_x.y~z",
    "/dist/quick?k=AbC-123_x",
    "/dist/upload?k=AbC-123_x",
    "/dist/download?k=AbC-123_x",
    "/view",
    "/view?x=1",
    "/view/",
    "/view/?x=1",
    "/view/viewer.js",
    "/view/viewer.css?v=2",
    "/viewer/ws",
    f"/viewer/download/{UUID}",
    "/mcp",
    "/mcp?session=1",
    "/oauth/register",
    "/oauth/authorize?response_type=code&client_id=abc&redirect_uri=https%3A%2F%2Fclient.example.com%2Fcb&state=a.b",
    "/oauth/token",
    "/oauth/revoke",
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
    "/.well-known/oauth-protected-resource/support/mcp",
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-authorization-server/support",
    # the query is not restricted: nothing in it changes the route
    "/mcp?next=/../admin/operators",
    "/view?x=%2e%2e%2f..//.env",
    "/dist/file?name=..%2F..&v=//",
    "/oauth/authorize?a=b?c=d",
    "/tunnel?",
]

REFUSED = [
    # dot segments, plain
    "/view/../admin/operators",
    "/view/..",
    "/view/.",
    "/view/./viewer.js",
    "/view/a/../../admin/operators",
    "/dist/../admin/operators",
    "/viewer/../admin/operators",
    "/oauth/../admin/operators",
    "/mcp/../admin/operators",
    "/tunnel/../admin/operators",
    "/enroll/../admin/operators",
    "/.well-known/../admin/operators",
    "/../admin/operators",
    # cleaned, these name an open route: a `path` matcher forwards them
    "/admin/../view/viewer.js",
    "/admin/%2e%2e/view/viewer.js",
    "/admin/..%2fview/viewer.js",
    "/healthz/../mcp",
    "/bot/../dist/manifest.json",
    # dot segments and separators, percent-encoded
    "/view/%2e%2e/admin/operators",
    "/view/%2E%2E/admin/operators",
    "/view/.%2e/admin/operators",
    "/view/%2e./admin/operators",
    "/view/%2e/viewer.js",
    "/view/..%2fadmin/operators",
    "/view/..%2Fadmin/operators",
    "/view%2f..%2fadmin/operators",
    "/dist/%2e%2e%2fadmin",
    "/view/%252e%252e/admin",
    "/%2e%2e/admin/operators",
    "/%6dcp",
    "/view/%00",
    # other characters that are not part of an ordinary segment
    "/view/..\\admin",
    "/view/..;/admin",
    "/view/a b",
    "/view/a#b",
    "/mcp#x",
    "/mcp\n",
    "/view/a\n/admin",
    # empty segments
    "//",
    "//mcp",
    "//view/viewer.js",
    "//admin/operators",
    "/view//viewer.js",
    "/view//",
    "/dist//manifest.json",
    "/.well-known//oauth-authorization-server",
    "/view/viewer.js/",
    "/oauth/token/",
    # not routes of the internet
    "/",
    "/?x=/mcp",
    "/admin",
    "/admin/",
    "/admin/operators",
    "/admin/operators?x=/mcp",
    "/admin/pools",
    "/healthz",
    "/healthz?/view",
    "/bot/reply",
    # bare prefixes and trailing slashes
    "/dist",
    "/dist/",
    "/dist?x=1",
    "/viewer",
    "/viewer/",
    "/oauth",
    "/oauth/",
    "/.well-known",
    "/.well-known/",
    "/mcp/",
    "/mcp/x",
    "/tunnel/",
    "/enroll/",
    # case
    "/MCP",
    "/Tunnel",
    "/View/viewer.js",
    "/DIST/manifest.json",
    "/.Well-Known/oauth-authorization-server",
    # look-alikes
    "/enrollx",
    "/tunnelx",
    "/mcpx",
    "/mcp.json",
    "/viewx",
    "/distx/manifest.json",
    "/oauthx/token",
    "/viewers/ws",
    "/well-known/oauth-authorization-server",
    "/xwell-known/a",
    "/.well-knownx/a",
    "/x/mcp",
    "/x/view/viewer.js",
    # hidden names
    "/.env",
    "/view/.env",
    "/view/...",
    "/dist/.git/config",
    "/viewer/download/.hidden",
    "/.well-known/.env",
    "/.well-known/.well-known/x",
    "/view/.well-known/x",
]


@pytest.fixture(scope="module")
def caddyfile() -> str:
    return CADDYFILE.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def regex(caddyfile) -> str:
    found = re.findall(RELAY_LINE, caddyfile)
    assert len(found) == 1, "@relay must be one `expression` over {http.request.uri}, on one line"
    return found[0]


@pytest.fixture(scope="module")
def relay(regex):
    # RE2 `$` is the end of the text only; Python's also matches before a final newline
    compiled = re.compile(regex.replace("$", r"\Z"))
    return lambda uri: compiled.search(uri) is not None


def test_relay_is_defined_once_and_never_by_path(caddyfile, regex):
    lines = [line.strip() for line in caddyfile.splitlines() if not line.lstrip().startswith("#")]
    definitions = [line for line in lines if line.startswith("@relay")]
    assert len(definitions) == 1 and definitions[0].startswith("@relay expression "), definitions
    assert "handle @relay {" in lines


def test_the_regex_survives_the_caddyfile_and_is_anchored(regex):
    # backslashes, braces and spaces would be read by the Caddyfile or the CEL string first
    assert not set("\\{} ") & set(regex)
    depth, alternatives, start = 0, [], 0
    for i, ch in enumerate(regex):
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if ch == "|" and depth == 0:
            alternatives.append(regex[start:i])
            start = i + 1
    alternatives.append(regex[start:])
    assert all(a.startswith("^") and a.endswith("$") for a in alternatives), alternatives


@pytest.mark.parametrize("uri", ALLOWED)
def test_public_route_is_forwarded(relay, uri):
    assert relay(uri)


@pytest.mark.parametrize("uri", REFUSED)
def test_everything_else_is_refused(relay, uri):
    assert not relay(uri)
