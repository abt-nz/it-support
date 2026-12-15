# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Checks tools/call arguments against the tool's own inputSchema (JSON Schema 2020-12), before the handler runs.

A small checker, not the `jsonschema` package: the tool schemas use a fixed, tiny keyword set, and the relay image installs
only what pyproject declares. `unsupported()` lets a test fail when a schema grows a keyword this checker would ignore."""
from __future__ import annotations

import re
from typing import Any

# every keyword the checker enforces; a schema keyword outside this set and outside _ANNOTATIONS is a bug (see unsupported())
ENFORCED = frozenset({"type", "properties", "required", "additionalProperties", "enum", "const", "minimum", "maximum",
                      "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength", "pattern", "items", "minItems", "maxItems"})
_ANNOTATIONS = frozenset({"description", "title", "default", "examples", "$schema", "$id"})


def _is_type(value: Any, t: str) -> bool:
    if t == "string":
        return isinstance(value, str)
    if t == "boolean":
        return isinstance(value, bool)
    if t == "integer":
        return (isinstance(value, int) and not isinstance(value, bool)) or (isinstance(value, float) and value.is_integer())
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if t == "object":
        return isinstance(value, dict)
    if t == "array":
        return isinstance(value, list)
    if t == "null":
        return value is None
    return False


def unsupported(schema: Any, path: str = "") -> list[str]:
    """Keywords of `schema` the checker would ignore (for the schema self-test)."""
    out: list[str] = []
    if not isinstance(schema, dict):
        return out
    for k in schema:
        if k not in ENFORCED and k not in _ANNOTATIONS:
            out.append(f"{path or '<root>'}: {k}")
    for k, sub in (schema.get("properties") or {}).items():
        out += unsupported(sub, f"{path}.{k}" if path else k)
    if isinstance(schema.get("items"), dict):
        out += unsupported(schema["items"], f"{path}[]")
    return out


def check(value: Any, schema: dict[str, Any], path: str = "") -> str | None:
    """None when valid, else '<path>: <reason>' for the first failure (path dotted, '' reason-only for the root)."""
    def fail(reason: str, at: str = path) -> str:
        return f"{at}: {reason}" if at else reason

    t = schema.get("type")
    if t is not None:
        types = t if isinstance(t, list) else [t]
        if not any(_is_type(value, x) for x in types):
            return fail(f"must be of type {' or '.join(types)}")
    if "enum" in schema and value not in schema["enum"]:
        return fail("must be one of: " + ", ".join(str(x) for x in schema["enum"]))
    if "const" in schema and value != schema["const"]:
        return fail(f"must be {schema['const']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            return fail(f"must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            return fail(f"must be <= {schema['maximum']}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            return fail(f"must be > {schema['exclusiveMinimum']}")
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            return fail(f"must be < {schema['exclusiveMaximum']}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            return fail(f"must be at least {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            return fail(f"must be at most {schema['maxLength']} characters")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            return fail(f"must match {schema['pattern']}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            return fail(f"must have at least {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            return fail(f"must have at most {schema['maxItems']} items")
        if isinstance(schema.get("items"), dict):
            for i, item in enumerate(value):
                err = check(item, schema["items"], f"{path}[{i}]")
                if err:
                    return err
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for name in schema.get("required") or []:
            if name not in value:
                return fail("required", f"{path}.{name}" if path else name)
        for name, v in value.items():
            at = f"{path}.{name}" if path else name
            if name in props:
                err = check(v, props[name], at)
                if err:
                    return err
            elif schema.get("additionalProperties") is False:
                return fail("unknown argument", at)
            elif isinstance(schema.get("additionalProperties"), dict):
                err = check(v, schema["additionalProperties"], at)
                if err:
                    return err
    return None


def _allows(schema: Any, t: str) -> bool:
    ty = schema.get("type") if isinstance(schema, dict) else None
    return ty == t or (isinstance(ty, list) and t in ty)


def drop_null_optionals(value: Any, schema: dict[str, Any]) -> Any:
    """A null in a declared non-required property reads as absent (a CrewAI client sends unset optionals as null);
    nested objects (type object or ["object","null"]) and the objects inside arrays too."""
    if isinstance(value, list):
        items = schema.get("items")
        return [drop_null_optionals(v, items) for v in value] if isinstance(items, dict) and _allows(items, "object") else value
    if not isinstance(value, dict):
        return value
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    out: dict[str, Any] = {}
    for k, v in value.items():
        sub = props.get(k)
        if v is None and k in props and k not in required:  # an undeclared null stays: it fails as an unknown argument
            continue
        recurse = isinstance(sub, dict) and (_allows(sub, "object") or _allows(sub, "array"))
        out[k] = drop_null_optionals(v, sub) if recurse else v
    return out


def normalise_integers(value: Any, schema: dict[str, Any]) -> Any:
    """An integral float (2.0) is an integer in JSON Schema 2020-12 and passes `check`; handlers expect a real int, so a
    property whose schema type is integer (and not number) gets 2 instead of 2.0. Nested objects and arrays included."""
    if not isinstance(schema, dict):
        return value
    if isinstance(value, float) and value.is_integer() and _allows(schema, "integer") and not _allows(schema, "number"):
        return int(value)
    if isinstance(value, list):
        items = schema.get("items")
        return [normalise_integers(v, items) for v in value] if isinstance(items, dict) else value
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        return {k: normalise_integers(v, props[k]) if isinstance(props.get(k), dict) else v for k, v in value.items()}
    return value


def validate_arguments(args: dict[str, Any], schema: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """(arguments with null optionals removed and integral floats of integer properties made int, error text or None)."""
    cleaned = normalise_integers(drop_null_optionals(args, schema), schema)
    return cleaned, check(cleaned, schema)
