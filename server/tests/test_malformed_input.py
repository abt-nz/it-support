# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Malformed requests before login get an ordinary refusal (registration metadata, the timestamps of the sign-in cookie and
ticket, viewer asset names), and the package carries the viewer's page files only."""
from __future__ import annotations

import glob
import json
import time
import tomllib
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from conftest import OP_ALICE
from it_support.auth.oauth import CSRF_COOKIE, _cookie_fresh, _sig
from test_oauth import CB, hidden, pkce, q, static_token_id

SERVER = Path(__file__).resolve().parents[1]
NONCE = "nonce-of-the-test"


def post_register(env, content: bytes) -> httpx.Response:
    return httpx.post(f"{env.base}/oauth/register", content=content, headers={"Content-Type": "application/json"})


def register_body(**meta) -> bytes:
    """The body as ASCII JSON."""
    return json.dumps({"redirect_uris": [CB], **meta}).encode("ascii")


def assert_bad_metadata(r: httpx.Response) -> None:
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "invalid_client_metadata"


# -- registration
@pytest.mark.parametrize("element", [{}, {"a": 1}, [], ["code"], 1, 1.5, None, True], ids=repr)
@pytest.mark.parametrize("key, good", [("grant_types", "authorization_code"), ("response_types", "code")])
def test_register_refuses_a_list_element_that_is_not_a_string(env, key, good, element):
    for value in ([element], [good, element]):
        assert_bad_metadata(post_register(env, register_body(**{key: value})))
    assert env.relay.auth.client_count() == 0


@pytest.mark.parametrize("name", ["\ud800", "App \udfff", "\udc00 App", "a" * 200 + "\ud800"],
                         ids=["alone", "at-the-end", "at-the-start", "past-the-stored-length"])
def test_register_refuses_a_client_name_with_a_surrogate(env, name):
    assert post_register(env, register_body(client_name="Before")).status_code == 201
    assert_bad_metadata(post_register(env, register_body(client_name=name)))
    assert env.relay.auth.client_count() == 1


def test_register_refuses_a_surrogate_sent_as_raw_bytes(env):
    body = json.dumps({"redirect_uris": [CB], "client_name": "App \ud800"}, ensure_ascii=False).encode("utf-8", "surrogatepass")
    assert_bad_metadata(post_register(env, body))
    assert env.relay.auth.client_count() == 0


def test_a_refused_client_name_evicts_no_client(env_factory):
    e = env_factory(settings={"oauth_max_clients": 1})
    first = post_register(e, register_body(client_name="Old"))
    assert first.status_code == 201, first.text
    cid = first.json()["client_id"]
    e.relay.auth._db.execute("UPDATE oauth_clients SET created_at=created_at-900 WHERE client_id=?", (cid,))  # old enough to drop
    assert_bad_metadata(post_register(e, register_body(client_name="New \ud800")))
    assert e.relay.auth.client(cid) is not None and e.relay.auth.client_count() == 1


@pytest.mark.parametrize("name", ["Приложение поддержки", "Café 東京", "Assistant \U0001F600"])
def test_register_accepts_a_non_ascii_client_name(env, name):
    r = post_register(env, register_body(client_name=name))  # the last one is an escaped surrogate pair: one code point
    assert r.status_code == 201, r.text
    assert r.json()["client_name"] == name
    assert env.relay.auth.client(r.json()["client_id"]).name == name


@pytest.mark.parametrize("name", [5, None, True, {"a": "b"}, ["\ud800"]], ids=["number", "null", "bool", "object", "list"])
def test_register_takes_a_client_name_that_is_not_a_string_as_empty(env, name):
    r = post_register(env, register_body(client_name=name))
    assert r.status_code == 201, r.text
    assert r.json()["client_name"] == ""
    assert env.relay.auth.client(r.json()["client_id"]).name == ""


# -- the timestamps of the sign-in cookie and of the consent ticket
def in_script(number: int, zero: str) -> str:
    """The number written with the ten digits that start at ``zero``."""
    return "".join(chr(ord(zero) + int(c)) for c in str(number))


def sign_in_form(env) -> dict:
    r = post_register(env, register_body(client_name="Test client"))
    assert r.status_code == 201, r.text
    _, challenge = pkce()
    return q(env, r.json()["client_id"], challenge)


def post_authorize(env, form: dict, cookie: str, header: str | None = None, **fields) -> httpx.Response:
    """The form post with the CSRF value the relay expects for ``cookie``; ``header`` is how the Cookie header spells it."""
    spelled = cookie if header is None else header
    return httpx.post(f"{env.base}/oauth/authorize", data={**form, "csrf": _sig(env.relay.oauth_key, "csrf", cookie), **fields},
                      headers={"Cookie": f"{CSRF_COOKIE}={spelled}".encode("latin-1")})


def assert_page_expired(r: httpx.Response) -> None:
    assert r.status_code == 400, r.text
    assert "sign-in page expired" in r.text and "location" not in r.headers


@pytest.mark.parametrize("stamp", [
    lambda now: "\u00b2",                       # a digit that is not ASCII
    lambda now: f"{now}\u00b9",
    lambda now: "9" * 13,
    lambda now: str(now).zfill(13),             # the current time, one digit over the bound
    lambda now: "9" * 5000,
    lambda now: str(now).zfill(5000),
    lambda now: "",
    lambda now: f"+{now}",
    lambda now: f"-{now}",
], ids=["superscript", "time-and-superscript", "13-digits", "time-in-13-digits", "5000-digits", "time-in-5000-digits", "empty", "plus", "minus"])
def test_a_malformed_cookie_timestamp_is_an_expired_page(env, stamp):
    form = sign_in_form(env)
    cookie = f"{stamp(int(time.time()))}.{NONCE}"
    assert_page_expired(post_authorize(env, form, cookie, step="login", token=env.token_for(OP_ALICE)))


def test_a_cookie_timestamp_with_a_trailing_newline_is_an_expired_page(env):
    form = sign_in_form(env)
    now = int(time.time())
    # the timestamp is matched whole, a line end included
    r = post_authorize(env, form, f"{now}\n.{NONCE}", header=f'"{now}\\012.{NONCE}"', step="login", token=env.token_for(OP_ALICE))
    assert_page_expired(r)


@pytest.mark.parametrize("width", [0, 12])
def test_a_cookie_timestamp_of_up_to_twelve_digits_is_read(env, width):
    """The control of the refusals above: the same request with a well-formed timestamp signs in."""
    form = sign_in_form(env)
    cookie = f"{str(int(time.time())).zfill(width)}.{NONCE}"
    r = post_authorize(env, form, cookie, step="login", token=env.token_for(OP_ALICE))
    assert r.status_code == 200, r.text
    assert hidden(r.text, "ticket")


@pytest.mark.parametrize("zero", ["\u0660", "\uff10", "\u0966"], ids=["arabic-indic", "fullwidth", "devanagari"])
def test_a_cookie_timestamp_in_other_digits_is_not_fresh(zero):
    now = int(time.time())
    assert _cookie_fresh(f"{now}.{NONCE}")
    assert not _cookie_fresh(f"{in_script(now, zero)}.{NONCE}")


def consent_with_expiry(env, expiry: str) -> httpx.Response:
    """The consent post with a correctly signed ticket whose expiry is ``expiry``."""
    form = sign_in_form(env)
    env.token_for(OP_ALICE)
    tid = static_token_id(env)
    cookie = f"{int(time.time())}.{NONCE}"
    ticket = f"{OP_ALICE}.{tid}.{expiry}.{_sig(env.relay.oauth_key, 'login', cookie, OP_ALICE, tid, expiry)}"
    return post_authorize(env, form, cookie, step="consent", decision="allow", ticket=ticket)


@pytest.mark.parametrize("expiry", [
    lambda later: "\u00b2",
    lambda later: f"{later}\u00b9",
    lambda later: in_script(later, "\u0660"),
    lambda later: in_script(later, "\uff10"),
    lambda later: "9" * 13,
    lambda later: str(later).zfill(13),
    lambda later: "9" * 5000,
    lambda later: str(later).zfill(5000),
    lambda later: "",
    lambda later: f"{later}\n",
    lambda later: f" {later}",
    lambda later: f"+{later}",
], ids=["superscript", "time-and-superscript", "arabic-indic", "fullwidth", "13-digits", "time-in-13-digits", "5000-digits",
        "time-in-5000-digits", "empty", "trailing-newline", "leading-space", "plus"])
def test_a_malformed_ticket_expiry_is_the_login_page_again(env, expiry):
    r = consent_with_expiry(env, expiry(int(time.time()) + 200))
    assert r.status_code == 401, r.text
    assert "Your sign-in expired" in r.text and 'name="token"' in r.text
    assert "location" not in r.headers


@pytest.mark.parametrize("width", [0, 12])
def test_a_ticket_expiry_of_up_to_twelve_digits_is_read(env, width):
    """The control of the refusals above: the same request with a well-formed expiry issues a code."""
    r = consent_with_expiry(env, str(int(time.time()) + 200).zfill(width))
    assert r.status_code == 303, r.text
    assert "code=" in r.headers["location"]


# -- viewer files
@pytest.mark.parametrize("asset", [
    "a" * 300,
    "a" * 300 + ".js",
    quote("é" * 200),                           # 200 characters, 400 bytes of file name
    "a/" + "b" * 300,
    "a" * 300 + "/viewer.js",
    "/".join(["a" * 200] * 30),                 # every part is short, the whole path is not
], ids=["one-part", "one-part-js", "non-ascii", "long-second-part", "long-first-part", "many-parts"])
def test_a_viewer_asset_name_the_file_system_cannot_take_is_not_found(env, asset):
    r = httpx.get(f"{env.base}/view/{asset}")
    assert r.status_code == 404, r.text
    assert r.json() == {"error": "not_found"}


@pytest.mark.parametrize("asset", ["missing.js", "a/b/missing.css", "viewer.js/more"])
def test_a_missing_viewer_asset_is_not_found(env, asset):
    r = httpx.get(f"{env.base}/view/{asset}")
    assert r.status_code == 404, r.text
    assert r.json() == {"error": "not_found"}


@pytest.mark.parametrize("asset", ["index.html", "viewer.js", "viewer.css"])
def test_the_viewer_files_are_served(env, asset):
    r = httpx.get(f"{env.base}/view/{asset}")
    assert r.status_code == 200, r.text
    assert r.content == (env.settings.viewer_dir / asset).read_bytes()


# -- package data
def test_the_package_carries_the_viewer_page_files_and_no_tests():
    project = tomllib.loads((SERVER / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = project["tool"]["setuptools"]["package-data"]["it_support"]
    package = SERVER / "src" / "it_support"
    packaged = {Path(found).as_posix() for pattern in patterns for found in glob.glob(pattern, root_dir=package, recursive=True)}
    assert {p for p in packaged if p.startswith("viewer/")} == {"viewer/index.html", "viewer/viewer.css", "viewer/viewer.js"}
    assert {"uia/*.ps1", "protected_folder/*.ps1"} <= set(patterns)
    assert (package / "viewer" / "viewer.test.js").is_file()  # the tests stay in the source tree
    assert list((package / "viewer").glob("*_spec.test.js"))
