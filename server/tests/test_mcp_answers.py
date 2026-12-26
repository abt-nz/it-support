# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""`POST /mcp` (and `POST /`) answers every request properly: text without a UTF-8 form comes back as U+FFFD, a request id that cannot
be written back as JSON is refused, malformed requests get an error instead of HTTP 500, and the audit line is always written."""
from __future__ import annotations

import io
import json
import logging

import httpx
import pytest

from conftest import new_daemon, run
from gw_helpers import AGENT, Gateway
from it_support import mcp_tools, uia
from it_support.surrogates import has_surrogate, replace_surrogates

GW = Gateway()
BAD = "a\ud800b"
GOOD = "a\ufffdb"
RAW_BAD = b"a\xed\xa0\x80b"  # the same kind of character as bytes, with no \u escape in the body
TOOL = "support_list_pcs"
PATHS = ["/mcp", "/"]


# ------------------------------------------------------------------ helpers

def encode(payload) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode("ascii")


def request(method, params=None, rid=1) -> dict:
    msg = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def call(name, arguments=None, rid=1) -> dict:
    return request("tools/call", {"name": name, "arguments": arguments or {}}, rid)


def with_raw_id(id_json: bytes, method: str, params=None) -> bytes:
    """A request body whose id is the given JSON text, byte for byte."""
    rest = b"" if params is None else b',"params":' + encode(params)
    return b'{"jsonrpc":"2.0","id":' + id_json + b',"method":' + encode(method) + rest + b"}"


def bearer_post(env, raw: bytes, path: str = "/mcp") -> httpx.Response:
    return httpx.post(f"{env.base}{path}", content=raw, headers=env.headers(), timeout=30)


def gateway_env(env_factory):
    return env_factory(settings={"auth_modes": "bearer,gateway", "identity_pubkeys": GW.pub_b64})


def signed_post(env, raw: bytes, path: str = "/mcp", *, delegated: bool = True) -> httpx.Response:
    headers = GW.signed("POST", path, raw, token=GW.delegated() if delegated else None)
    return httpx.post(f"{env.base}{path}", content=raw, headers={"Content-Type": "application/json", **headers}, timeout=30)


def operator_post(env, raw: bytes) -> httpx.Response:
    headers = {"X-ABT-Identity-Token": GW.operator(life=600), "Content-Type": "application/json"}
    return httpx.post(f"{env.base}/mcp", content=raw, headers=headers, timeout=30)


def answer(r: httpx.Response, status: int = 200) -> dict:
    assert r.status_code == status, (r.status_code, r.content[:400])
    body = json.loads(r.content.decode("utf-8"))
    assert replace_surrogates(body) == body, body
    return body


def tool_result(r: httpx.Response) -> tuple[bool, str]:
    result = answer(r)["result"]
    text = result["content"][0]["text"]
    assert not has_surrogate(text)
    return result["isError"], text


def rpc_error(r: httpx.Response, status: int, code: int) -> dict:
    body = answer(r, status)
    assert body["error"]["code"] == code and isinstance(body["error"]["message"], str), body
    return body


@pytest.fixture
def ran(monkeypatch):
    """Every tool handler replaced by a recorder of the tool names that ran."""
    calls: list[str] = []

    def make(name):
        async def handler(ctx, args):
            calls.append(name)
            return {"ok": True}
        return handler

    monkeypatch.setattr(mcp_tools, "HANDLERS", {n: make(n) for n in mcp_tools.HANDLERS})
    return calls


class StrictStream(logging.StreamHandler):
    """Writes each audit line to a strict UTF-8 stream and records what could not be written."""

    def __init__(self) -> None:
        self.raw = io.BytesIO()
        super().__init__(io.TextIOWrapper(self.raw, encoding="utf-8", newline="", write_through=True))
        self.setFormatter(logging.Formatter("%(message)s"))
        self.failed: list[logging.LogRecord] = []

    def handleError(self, record: logging.LogRecord) -> None:
        self.failed.append(record)

    def rows(self) -> list[dict]:
        assert not self.failed, "an audit line could not be written"
        return [json.loads(line) for line in self.raw.getvalue().decode("utf-8").split("\n") if line]


@pytest.fixture
def audit_stream():
    handler = StrictStream()
    logger = logging.getLogger("support.audit")
    logger.addHandler(handler)
    yield handler
    logger.removeHandler(handler)


# ------------------------------------------------------------------ text in answers

@pytest.mark.parametrize("path", PATHS)
def test_an_unknown_tool_name_is_answered_with_the_replacement_character(env, path):
    is_error, text = tool_result(bearer_post(env, encode(call(BAD)), path))
    assert is_error and text.startswith("Tool Access Error: ") and GOOD in text


@pytest.mark.parametrize("path", PATHS)
def test_an_unknown_argument_name_is_answered_with_the_replacement_character(env, audit_stream, path):
    is_error, text = tool_result(bearer_post(env, encode(call(TOOL, {BAD: 1})), path))
    assert is_error and "unknown argument" in text and GOOD in text
    assert [x["outcome"] for x in audit_stream.rows() if x["event"] == "tool"] == ["invalid_arguments"]


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("method", [BAD, "resources/" + BAD])
def test_an_unknown_method_is_answered_with_the_replacement_character(env, path, method):
    body = rpc_error(bearer_post(env, encode(request(method, rid=5)), path), 200, -32601)
    assert body["id"] == 5 and GOOD in body["error"]["message"]


def test_raw_bytes_in_a_tool_name_are_replaced(env):
    raw = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"' + RAW_BAD + b'","arguments":{}}}'
    is_error, text = tool_result(bearer_post(env, raw))
    assert is_error and "a\ufffd" in text


def test_raw_bytes_in_a_method_are_replaced(env):
    raw = b'{"jsonrpc":"2.0","id":1,"method":"' + RAW_BAD + b'"}'
    body = rpc_error(bearer_post(env, raw), 200, -32601)
    assert "a\ufffd" in body["error"]["message"]


@pytest.mark.parametrize("kind", ["tool", "argument", "method"])
def test_gateway_answers_use_the_replacement_character_too(env_factory, kind):
    env = gateway_env(env_factory)
    if kind == "method":
        body = rpc_error(signed_post(env, encode(request(BAD))), 200, -32601)
        assert GOOD in body["error"]["message"]
        return
    msg = call(BAD) if kind == "tool" else call(TOOL, {BAD: 1})
    is_error, text = tool_result(signed_post(env, encode(msg)))
    assert is_error and GOOD in text


def test_an_operator_token_request_gets_the_replacement_character_too(env_factory):
    env = gateway_env(env_factory)
    body = rpc_error(operator_post(env, encode(request("resources/" + BAD))), 200, -32601)
    assert GOOD in body["error"]["message"]


def test_a_tool_result_is_cleaned(env, monkeypatch):
    async def handler(ctx, args):
        return {"items": [{BAD: BAD}]}

    monkeypatch.setattr(mcp_tools, "HANDLERS", {**mcp_tools.HANDLERS, TOOL: handler})
    is_error, text = tool_result(bearer_post(env, encode(call(TOOL))))
    assert not is_error and json.loads(text) == {"items": [{GOOD: GOOD}]}


def test_a_tool_error_is_cleaned(env, monkeypatch):
    async def handler(ctx, args):
        raise mcp_tools.ToolError(f"cannot use {BAD}")

    monkeypatch.setattr(mcp_tools, "HANDLERS", {**mcp_tools.HANDLERS, TOOL: handler})
    is_error, text = tool_result(bearer_post(env, encode(call(TOOL))))
    assert is_error and text == f"Tool Access Error: cannot use {GOOD}"


# ------------------------------------------------------------------ the request id

BAD_IDS = {
    "escaped": b'"a\\ud800b"',
    "raw_bytes": b'"' + RAW_BAD + b'"',
    "nan": b"NaN",
    "infinity": b"Infinity",
    "minus_infinity": b"-Infinity",
    "overflow": b"1e999",
    "minus_overflow": b"-1e999",
    "in_list": b'["x","\\ud800"]',
    "in_object_value": b'{"k":"\\udfff"}',
    "in_object_key": b'{"\\ud800":1}',
    "nan_in_list": b"[1,[NaN]]",
    "overflow_in_object": b'{"a":{"b":1e999}}',
}
BAD_ID_PARAMS = list(BAD_IDS.values())
BAD_ID_NAMES = list(BAD_IDS)
HANDLED = [("tools/call", {"name": TOOL, "arguments": {}}), ("initialize", {}), ("ping", None), ("tools/list", None),
           ("notifications/initialized", None), ("no/such", None)]


def refused_id(r: httpx.Response) -> None:
    body = rpc_error(r, 400, -32600)
    assert "id" in body and body["id"] is None, body
    assert "mcp-session-id" not in r.headers


@pytest.mark.parametrize("id_json", BAD_ID_PARAMS, ids=BAD_ID_NAMES)
def test_a_bearer_request_with_an_unusable_id_is_refused_before_it_is_handled(env, ran, audit_stream, id_json):
    for method, params in HANDLED:
        refused_id(bearer_post(env, with_raw_id(id_json, method, params)))
    assert ran == []
    assert env.relay.mcp_push.by_id == {}
    assert [x for x in audit_stream.rows() if x["event"] == "tool"] == []


def test_the_alias_path_refuses_an_unusable_id(env, ran):
    for method, params in HANDLED:
        refused_id(bearer_post(env, with_raw_id(b"NaN", method, params), "/"))
    assert ran == [] and env.relay.mcp_push.by_id == {}


@pytest.mark.parametrize("id_json", BAD_ID_PARAMS, ids=BAD_ID_NAMES)
def test_a_signed_request_with_an_unusable_id_is_refused_before_it_is_handled(env_factory, ran, id_json):
    env = gateway_env(env_factory)
    for method, params in HANDLED:
        refused_id(signed_post(env, with_raw_id(id_json, method, params)))
    refused_id(signed_post(env, with_raw_id(id_json, "tools/call", {"name": TOOL}), delegated=False))
    assert ran == [] and env.relay.mcp_push.by_id == {}
    assert env.relay.store.pool_by_agent(AGENT) is None


@pytest.mark.parametrize("id_json", BAD_ID_PARAMS, ids=BAD_ID_NAMES)
def test_an_operator_token_request_with_an_unusable_id_is_refused(env_factory, id_json):
    env = gateway_env(env_factory)
    for method in ("initialize", "ping", "resources/list"):
        refused_id(operator_post(env, with_raw_id(id_json, method)))
    assert env.relay.mcp_push.by_id == {}


def test_the_signature_is_judged_before_the_id(env_factory):
    env = gateway_env(env_factory)
    raw = with_raw_id(b"NaN", "ping")
    r = httpx.post(f"{env.base}/mcp", content=raw, headers={"X-ABT-Gateway-Signature": "garbage", "Content-Type": "application/json"}, timeout=10)
    assert r.status_code == 401


@pytest.mark.parametrize("id_json", BAD_ID_PARAMS, ids=BAD_ID_NAMES)
def test_a_client_response_is_accepted_whatever_its_id(env_factory, id_json):
    env = gateway_env(env_factory)
    for member in (b'"result":{}', b'"error":{"code":1,"message":"m"}'):
        raw = b'{"jsonrpc":"2.0","id":' + id_json + b"," + member + b"}"
        assert bearer_post(env, raw).status_code == 202
        assert signed_post(env, raw).status_code == 202


ORDINARY_IDS = ["abc", "", 7, 0, -1, 1.5, 0.0, 2 ** 70, None, "Ольга \U0001F600", "C:\\udata", ["a", 1], {"k": "v"}, True]


def same(a, b) -> bool:
    return type(a) is type(b) and a == b


@pytest.mark.parametrize("rid", ORDINARY_IDS)
def test_an_ordinary_id_is_echoed_unchanged(env, ran, rid):
    for msg in (request("ping", rid=rid), call(TOOL, rid=rid), request("no/such", rid=rid), request("initialize", {}, rid=rid)):
        assert same(answer(bearer_post(env, encode(msg)))["id"], rid), msg["method"]
    assert ran == [TOOL] and len(env.relay.mcp_push.by_id) == 1


def test_an_absent_id_is_answered_with_null(env):
    body = answer(bearer_post(env, encode({"jsonrpc": "2.0", "method": "ping"})))
    assert "id" in body and body["id"] is None and body["result"] == {}


@pytest.mark.parametrize("rid", ORDINARY_IDS)
def test_an_ordinary_id_of_a_signed_request_is_echoed_unchanged(env_factory, rid):
    env = gateway_env(env_factory)
    assert same(answer(signed_post(env, encode(request("ping", rid=rid))))["id"], rid)


# ------------------------------------------------------------------ malformed requests

NOT_OBJECTS = [[], [1], "", "x", 0, 5, 1.5, True, False]


@pytest.mark.parametrize("params", NOT_OBJECTS)
def test_params_that_are_not_an_object_are_invalid_params(env, ran, params):
    body = rpc_error(bearer_post(env, encode({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": params})), 200, -32602)
    assert body["id"] == 9 and ran == []


@pytest.mark.parametrize("params", NOT_OBJECTS)
def test_signed_params_that_are_not_an_object_are_invalid_params(env_factory, ran, params):
    env = gateway_env(env_factory)
    body = rpc_error(signed_post(env, encode({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": params})), 200, -32602)
    assert body["id"] == 9 and ran == []


@pytest.mark.parametrize("params", [b"", b',"params":null', b',"params":{}'], ids=["absent", "null", "empty"])
def test_absent_or_null_params_count_as_an_empty_object(env, ran, params):
    is_error, text = tool_result(bearer_post(env, b'{"jsonrpc":"2.0","id":1,"method":"tools/call"' + params + b"}"))
    assert is_error and text.startswith("Tool Access Error: ") and ran == []


@pytest.mark.parametrize("params", [{"name": [TOOL]}, {"name": []}, {"name": {"a": 1}}, {"name": {}}, {"name": 5}, {"name": 1.5},
                                    {"name": True}, {"name": None}, {"arguments": {}}, {"name": [BAD]}])
def test_a_tool_name_that_is_not_a_string_is_a_tool_error(env, ran, params):
    is_error, text = tool_result(bearer_post(env, encode(request("tools/call", params))))
    assert is_error and text.startswith("Tool Access Error: ") and ran == []


@pytest.mark.parametrize("name", [[TOOL], {"a": 1}, 5, None])
def test_a_signed_tool_name_that_is_not_a_string_is_a_tool_error(env_factory, ran, name):
    env = gateway_env(env_factory)
    is_error, text = tool_result(signed_post(env, encode(request("tools/call", {"name": name}))))
    assert is_error and text.startswith("Tool Access Error: ") and ran == []


DEPTH = 200_000
DEEP = [
    b"[" * DEPTH + b"]" * DEPTH,
    b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"support_list_pcs","arguments":{"a":' + b"[" * DEPTH + b"]" * DEPTH + b"}}}",
]


@pytest.mark.parametrize("raw", DEEP, ids=["top", "arguments"])
def test_a_body_nested_too_deep_is_a_parse_error(env, ran, raw):
    body = rpc_error(bearer_post(env, raw), 400, -32700)
    assert body["id"] is None and ran == []


def test_a_signed_body_nested_too_deep_is_a_parse_error(env_factory, ran):
    env = gateway_env(env_factory)
    body = rpc_error(signed_post(env, DEEP[1]), 400, -32700)
    assert body["id"] is None and ran == []


# ------------------------------------------------------------------ tool arguments stay refused

@pytest.mark.parametrize("tool,arguments,expected", [
    ("support_session_open", {"pc": BAD, "purpose": "check"}, "pc is invalid"),
    ("support_type", {"session_id": BAD, "text": "x"}, "session_id is invalid"),
])
def test_an_argument_with_such_text_stays_refused_and_is_audited(env, audit_stream, tool, arguments, expected):
    is_error, text = tool_result(bearer_post(env, encode(call(tool, arguments))))
    assert is_error and expected in text, text
    rows = [x for x in audit_stream.rows() if x["event"] == "tool"]
    assert len(rows) == 1 and rows[0]["tool"] == tool and rows[0]["outcome"] == "rejected", rows
    assert rows[0]["pc" if "pc" in arguments else "session"] == GOOD


@pytest.mark.parametrize("extra,expected", [({"purpose": BAD}, "purpose is invalid"), ({"purpose": "check", "user": BAD}, "invalid_target")])
def test_an_argument_of_a_known_pc_stays_refused(env, extra, expected):
    async def enrolled():
        _, pc_id = await new_daemon(env)
        return pc_id

    pc_id = run(enrolled())
    is_error, text = tool_result(bearer_post(env, encode(call("support_session_open", {"pc": pc_id, **extra}))))
    assert is_error and expected in text, text


# ------------------------------------------------------------------ the audit line

def test_the_audit_line_is_written_for_such_text_in_any_field(env, audit_stream):
    env.relay.audit("tool", session_id=BAD, pc=BAD, nested=[{BAD: BAD}], **{BAD: 1})
    env.relay.audit(BAD)
    first, second = audit_stream.rows()
    assert first["event"] == "tool" and first["session_id"] == GOOD and first["pc"] == GOOD
    assert first["nested"] == [{GOOD: GOOD}] and first[GOOD] == 1
    assert second["event"] == GOOD


def test_the_audit_line_is_written_for_a_value_that_becomes_text_with_it(env, audit_stream):
    env.relay.audit("tool", error=ValueError(BAD), errors=[KeyError("k"), RuntimeError(BAD)])
    (row,) = audit_stream.rows()
    assert row["error"] == GOOD and row["errors"] == ["'k'", GOOD]


def test_the_audit_line_keeps_the_length_of_a_field(env, audit_stream):
    env.relay.audit("tool", pc="x" * 5000 + "\udfff", note="C:\\udata \U0001F600")
    (row,) = audit_stream.rows()
    assert row["pc"] == "x" * 5000 + "\ufffd" and row["note"] == "C:\\udata \U0001F600"


LINE_BREAKS = ["\u2028", "\u2029", "\u0085"]
LINE_BREAK_IDS = ["u2028", "u2029", "u0085"]
KEPT = "\u041f\u0440\u0438\u0432\u0435\u0442 \U0001F600"  # Cyrillic and an emoji


def the_line(stream, char) -> tuple[str, dict]:
    """The one line written, checked to hold the character only as its escape, and its decoded value."""
    assert not stream.failed, "an audit line could not be written"
    lines = stream.raw.getvalue().decode("utf-8").splitlines()
    assert len(lines) == 1, lines
    assert char not in lines[0] and f"\\u{ord(char):04x}" in lines[0], lines[0]
    assert KEPT in lines[0], lines[0]
    return lines[0], json.loads(lines[0])


@pytest.mark.parametrize("char", LINE_BREAKS, ids=LINE_BREAK_IDS)
def test_a_line_break_character_in_a_value_is_escaped(env, audit_stream, char):
    text = f"a{char}b"
    env.relay.audit("tool", note=text, nested=[{"inner": text}], kept=KEPT)
    _, row = the_line(audit_stream, char)
    assert row["note"] == text and row["nested"] == [{"inner": text}] and row["kept"] == KEPT


@pytest.mark.parametrize("char", LINE_BREAKS, ids=LINE_BREAK_IDS)
def test_a_line_break_character_in_a_key_is_escaped(env, audit_stream, char):
    key = f"a{char}b"
    env.relay.audit("tool", nested={"inner": [{key: 2}]}, kept=KEPT, **{key: 1})
    _, row = the_line(audit_stream, char)
    assert row[key] == 1 and row["nested"] == {"inner": [{key: 2}]}


@pytest.mark.parametrize("char", LINE_BREAKS, ids=LINE_BREAK_IDS)
def test_a_line_break_character_in_text_made_from_a_value_is_escaped(env, audit_stream, char):
    text = f"a{char}b"
    env.relay.audit("tool", error=ValueError(text), errors=[RuntimeError(text)], kept=KEPT)
    _, row = the_line(audit_stream, char)
    assert row["error"] == text and row["errors"] == [text]


@pytest.mark.parametrize("char", LINE_BREAKS, ids=LINE_BREAK_IDS)
def test_a_line_break_character_in_the_event_name_is_escaped(env, audit_stream, char):
    event = f"a{char}b"
    env.relay.audit(event, kept=KEPT)
    _, row = the_line(audit_stream, char)
    assert row["event"] == event


def test_other_characters_of_the_audit_line_stay_literal(env, audit_stream):
    text = KEPT + " \x7f\x84\x86\xa0\u200b\u2027\u202a\ufeff"
    env.relay.audit("tool", note=text, typed="\\u2028 \\u0085")
    (row,) = audit_stream.rows()
    assert row["note"] == text and row["typed"] == "\\u2028 \\u0085"
    assert text in audit_stream.raw.getvalue().decode("utf-8")


# ------------------------------------------------------------------ the UI Automation line

def ui_line(obj, *, ascii_only: bool) -> str:
    return "@@UIA@@" + json.dumps(obj, ensure_ascii=ascii_only)


@pytest.mark.parametrize("ascii_only", [True, False], ids=["escaped", "literal"])
def test_the_ui_line_is_cleaned_in_strings_and_keys(ascii_only):
    out = uia.parse_output(ui_line({"ok": True, BAD: BAD, "elements": [{"name": BAD, BAD: [BAD, {BAD: BAD}]}]}, ascii_only=ascii_only))
    assert out == {"ok": True, GOOD: GOOD, "elements": [{"name": GOOD, GOOD: [GOOD, {GOOD: GOOD}]}]}


def test_the_ui_line_is_cleaned_before_the_string_cap():
    out = uia.parse_output(ui_line({"ok": True, "name": "x" * 255 + "\ud800tail"}, ascii_only=True))
    assert out["name"] == "x" * 255 + "\ufffd"


@pytest.mark.parametrize("field", ["message", "detail"])
def test_an_error_object_of_the_ui_line_is_cleaned(field):
    with pytest.raises(uia.UiaError) as e:
        uia.parse_output(ui_line({"ok": False, "error": "not_found", field: BAD, BAD: [BAD]}, ascii_only=True))
    assert e.value.code == "not_found"
    assert GOOD in str(e.value) and not has_surrogate(str(e.value))
    assert e.value.data[field] == GOOD and e.value.data[GOOD] == [GOOD]
