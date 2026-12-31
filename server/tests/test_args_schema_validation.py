# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""tools/call validates params.arguments against the tool's own inputSchema (JSON Schema 2020-12) before the handler runs:
a model that sees `minimum: 1` / `enum` must not get a silent pass for a value outside them."""
from __future__ import annotations

import json

import httpx
import pytest

from conftest import OP_ALICE, run
from it_support import mcp_tools

PREFIX = "Tool Access Error: invalid_arguments: "


@pytest.fixture
def spy(monkeypatch):
    """Replace every handler with a recorder: a rejected call must never reach one."""
    calls: list[str] = []

    def make(name):
        async def h(ctx, args):
            calls.append(name)
            return {"ok": True, "args": dict(args)}
        return h

    monkeypatch.setattr(mcp_tools, "HANDLERS", {n: make(n) for n in mcp_tools.HANDLERS})
    return calls


def bad(res: dict, path: str, reason: str) -> None:
    assert res["isError"] is True, res
    assert res["text"].startswith(PREFIX), res["text"]
    rest = res["text"][len(PREFIX):]
    assert rest.startswith(path) and not rest[len(path):len(path) + 1].isalnum(), rest
    assert reason in rest, rest


def call(env, name, args):
    return run(env.tool(name, args))


def test_win_session_below_minimum_is_rejected_before_the_handler(env, spy):
    r = call(env, "support_session_open", {"pc": "x", "purpose": "p", "win_session": 0})
    bad(r, "win_session", ">= 1")
    assert spy == []


def test_win_session_wrong_type_is_rejected(env, spy):
    bad(call(env, "support_session_open", {"pc": "x", "purpose": "p", "win_session": "1"}), "win_session", "integer")
    assert spy == []


def test_no_session_is_opened_by_an_invalid_call(env):
    from conftest import new_daemon

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "p", "win_session": 0})
        bad(r, "win_session", ">= 1")
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "p", "mode": "zzz"})
        bad(r, "mode", "must be one of: ask, no_prompt")
        ok = await env.tool("support_session_open", {"pc": pc_id, "purpose": "fix printer"})
        assert not ok["isError"], ok["text"]  # the same PC opens normally: nothing was left half-done
        await d.close()
    run(go())


def test_enum_violation_names_the_argument_and_the_choices(env, spy):
    bad(call(env, "support_session_open", {"pc": "x", "purpose": "p", "mode": "zzz"}), "mode", "must be one of: ask, no_prompt")
    assert spy == []


def test_unknown_argument_is_named(env, spy):
    bad(call(env, "support_session_open", {"pc": "x", "purpose": "p", "bogus": 1}), "bogus", "unknown argument")
    assert spy == []


def test_missing_required_is_named(env, spy):
    r = call(env, "support_session_open", {"pc": "x"})
    bad(r, "purpose", "required")
    assert spy == []


def test_maximum_is_enforced(env, spy):
    bad(call(env, "support_list_pcs", {"limit": 201}), "limit", "<= 200")
    assert spy == []


def test_nested_property_constraint_names_a_dotted_path(env, spy):
    sid = "s"
    bad(call(env, "support_screenshot", {"session_id": sid, "region": {"x": 0, "y": 0, "w": "wide", "h": 5}}), "region.w", "integer")
    bad(call(env, "support_screenshot", {"session_id": sid, "region": {"x": 0, "y": 0, "h": 5}}), "region.w", "required")
    assert spy == []


def test_null_optional_is_treated_as_absent(env, spy):
    r = call(env, "support_session_open", {"pc": "x", "purpose": "p", "user": None, "win_session": None, "mode": None})
    assert not r["isError"], r["text"]
    assert spy == ["support_session_open"]
    assert r["data"]["args"] == {"pc": "x", "purpose": "p"}  # nulls are removed, not passed on


def test_null_required_is_rejected(env, spy):
    bad(call(env, "support_session_open", {"pc": None, "purpose": "p"}), "pc", "")
    assert spy == []


def test_absent_arguments_is_an_empty_object(env, spy):
    async def go():
        async with httpx.AsyncClient() as c:
            r = await c.post(f"{env.base}/mcp", headers=env.headers(OP_ALICE), json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "support_list_pcs"}})
        return r.json()
    body = run(go())
    assert "error" not in body, body
    assert body["result"]["isError"] is False
    assert spy == ["support_list_pcs"]


def test_invalid_arguments_is_a_tool_result_not_a_jsonrpc_error(env, spy):
    async def go():
        async with httpx.AsyncClient() as c:
            r = await c.post(f"{env.base}/mcp", headers=env.headers(OP_ALICE), json={
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {"name": "support_session_open", "arguments": {"pc": "x", "purpose": "p", "win_session": 0}}})
        return r
    r = run(go())
    assert r.status_code == 200
    body = r.json()
    assert "error" not in body and body["id"] == 7
    assert body["result"]["isError"] is True
    assert body["result"]["content"][0]["text"].startswith(PREFIX)


def test_a_valid_call_is_unaffected(env, spy):
    r = call(env, "support_list_pcs", {"limit": 200, "online": True, "query": "a"})
    assert not r["isError"], r["text"]
    assert r["data"]["args"] == {"limit": 200, "online": True, "query": "a"}


def test_a_valid_call_reaches_the_real_handler(env):
    # no spy: the unknown PC gives the handler's own answer, not invalid_arguments
    r = call(env, "support_session_open", {"pc": "no-such-pc", "purpose": "p", "win_session": 1, "mode": "ask"})
    assert not r["text"].startswith(PREFIX), r["text"]


def test_every_tool_schema_is_valid_2020_12():
    jsonschema = pytest.importorskip("jsonschema")
    for t in mcp_tools.TOOLS:
        schema = t["inputSchema"]
        assert schema.get("type") == "object", t["name"]
        try:
            jsonschema.Draft202012Validator.check_schema(schema)
        except jsonschema.SchemaError as e:
            raise AssertionError(f"{t['name']}: {e.message}") from e


def test_the_checker_enforces_every_keyword_the_tool_schemas_use():
    """A keyword argcheck would silently ignore must fail here, not pass in production."""
    from it_support import argcheck
    missed = [m for t in mcp_tools.TOOLS for m in (f"{t['name']} {x}" for x in argcheck.unsupported(t["inputSchema"]))]
    assert missed == []
    assert argcheck.unsupported({"type": "object", "properties": {"a": {"type": "string", "format": "uri"}}}) == ["a: format"]
    assert argcheck.unsupported({"type": "array", "items": {"oneOf": []}}) == ["[]: oneOf"]


def test_an_undeclared_null_is_an_unknown_argument_not_dropped(env, spy):
    bad(call(env, "support_session_open", {"pc": "x", "purpose": "p", "foo": None}), "foo", "unknown argument")
    assert spy == []


def test_a_rejected_call_is_audited(env, spy, caplog):
    import logging
    with caplog.at_level(logging.INFO, logger="support.audit"):
        r = call(env, "support_session_open", {"pc": "x", "purpose": "p", "win_session": 0})
    assert r["isError"] and spy == []
    rows = [json.loads(rec.getMessage()) for rec in caplog.records if rec.name == "support.audit"]
    rows = [x for x in rows if x.get("event") == "tool"]
    assert len(rows) == 1 and rows[0]["tool"] == "support_session_open" and rows[0]["outcome"] == "invalid_arguments", rows


def test_every_tool_accepts_its_minimal_valid_arguments(env, spy):
    """A schema stricter than the handler would lock a tool: synthesise the smallest valid call for each tool."""
    samples = {"string": "x", "integer": 1, "number": 1, "boolean": True, "array": [], "object": {}}

    def value(p):
        if isinstance(p.get("type"), list):  # a union type (support_keys: string or array): the first member
            p = {**p, "type": p["type"][0]}
        if "enum" in p:
            return p["enum"][0]
        if p.get("type") == "array" and p.get("minItems"):  # support_steps: the smallest list
            return [value(p["items"]) for _ in range(p["minItems"])]
        if p.get("type") == "object" and p.get("required"):
            return {k: value(p["properties"][k]) for k in p["required"]}
        v = samples[p["type"]]
        if p["type"] in ("integer", "number") and "minimum" in p:
            v = max(v, p["minimum"])
        return v

    for t in mcp_tools.TOOLS:
        s = t["inputSchema"]
        args = {k: value(s["properties"][k]) for k in s.get("required", [])}
        r = call(env, t["name"], args)
        assert not (r["isError"] and r["text"].startswith(PREFIX)), (t["name"], args, r["text"])


def test_drop_null_optionals_recurses_into_nullable_objects_and_arrays_of_objects():
    from it_support.argcheck import drop_null_optionals, validate_arguments
    schema = {"type": "object", "properties": {
        "box": {"type": ["object", "null"], "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}, "required": ["a"]},
        "rows": {"type": "array", "items": {"type": "object", "properties": {"n": {"type": "integer"}, "m": {"type": "string"}}, "required": ["n"]}},
        "tags": {"type": "array", "items": {"type": "string"}}}}
    got = drop_null_optionals({"box": {"a": 1, "b": None}, "rows": [{"n": 1, "m": None}, {"n": 2}], "tags": ["x"]}, schema)
    assert got == {"box": {"a": 1}, "rows": [{"n": 1}, {"n": 2}], "tags": ["x"]}
    assert drop_null_optionals({"box": None}, schema) == {}  # an optional null is absent even when the type allows null
    cleaned, err = validate_arguments({"rows": [{"n": 1, "m": None}]}, schema)
    assert err is None and cleaned == {"rows": [{"n": 1}]}
    _, err = validate_arguments({"rows": [{"n": None}]}, schema)  # a null required inside an array item is still rejected
    assert err is not None and "rows[0].n" in err


def test_integral_float_of_an_integer_property_reaches_the_handler_as_int(env, spy, monkeypatch):
    seen = []

    async def h(ctx, args):
        seen.append(dict(args))
        return {"ok": True}

    monkeypatch.setitem(mcp_tools.HANDLERS, "support_session_open", h)
    r = call(env, "support_session_open", {"pc": "x", "purpose": "p", "win_session": 2.0})
    assert not r["isError"], r
    assert seen == [{"pc": "x", "purpose": "p", "win_session": 2}]
    assert type(seen[0]["win_session"]) is int
    bad(call(env, "support_session_open", {"pc": "x", "purpose": "p", "win_session": 2.5}), "win_session", "integer")


def test_normalise_integers_keeps_number_float_and_converts_nested_integers():
    from it_support import argcheck
    s = {"type": "object", "properties": {"n": {"type": "integer"}, "f": {"type": "number"},
         "o": {"type": "object", "properties": {"x": {"type": "integer"}}},
         "a": {"type": "array", "items": {"type": "integer"}}}}
    out = argcheck.normalise_integers({"n": 5.0, "f": 5.0, "o": {"x": 3.0}, "a": [1.0, 2]}, s)
    assert out == {"n": 5, "f": 5.0, "o": {"x": 3}, "a": [1, 2]}
    assert type(out["n"]) is int and type(out["f"]) is float and type(out["o"]["x"]) is int and type(out["a"][0]) is int
