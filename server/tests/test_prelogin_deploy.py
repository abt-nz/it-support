# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The files around the limits before login: the example Caddy file, the protocol document, the dependency floor and the
harnesses that start the relay."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from it_support import app as app_mod

ROOT = Path(__file__).resolve().parents[2]


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_the_example_caddy_file_limits_the_enrollment_body():
    text = read("deploy/Caddyfile.example")
    assert re.search(r"^\s*@enroll\s+path\s+/enroll\s*$", text, re.M)
    block = re.search(r"request_body\s+@enroll\s*\{\s*max_size\s+64KiB\s*\}", text)
    assert block and app_mod.ENROLL_BODY_MAX == 64 * 1024
    handle = re.search(r"^[ \t]*handle[ \t]+@relay[ \t]*\{", text, re.M)
    assert handle and block.start() < handle.start()


@pytest.mark.parametrize("needle", ["1009", "256 KiB", "64 KiB"])
def test_the_protocol_document_names_the_limits(needle):
    assert needle in read("PROTOCOL.md")


def test_the_uvicorn_floor():
    assert re.search(r'"uvicorn\[standard\]>=0\.54"', read("server/pyproject.toml"))
    assert re.search(r'name = "uvicorn", extras = \["standard"\], specifier = ">=0\.54"', read("server/uv.lock"))


@pytest.mark.parametrize("path", ["server/tests/conftest.py", "server/tests/contract/contract_harness.py", "daemon/contracttest/e2e_test.go"])
def test_the_harnesses_use_the_shared_server_configuration(path):
    text = read(path)
    assert "server_config(" in text
    assert "uvicorn.Config(" not in text and "uvicorn.run(" not in text and "ws_max_size" not in text
