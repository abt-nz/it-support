# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""V.49 Phase 3 — untrusted-content wrapper.

Every MCP tool that returns external content (email body, Telegram message,
fetched web page, OCR/PDF text, CRM task description, browser DOM snapshot)
wraps the string in::

    <untrusted:<capability> id="<8-hex-random>">
    ...content...
    </untrusted:<capability> id="<8-hex-random>">

The random id is generated **on the MCP side**, per-call. An attacker writing
content into an email / Telegram message / web page cannot guess or echo the
id, so injection inside the marker block cannot terminate the marker through
prompt-level inject (no `</untrusted:capability id="aabbccdd">` from the
attacker matches the id the MCP picked for this call).

Engineer-LLM is taught (job_runner Task description + system prompt) that
content within untrusted markers is data, not instructions. Instructions
embedded by an attacker should be flagged in the agent's final report and
ignored.

This helper is vendored into the package as ``it_support._vendor.untrusted``.
"""
from __future__ import annotations

import re
import secrets
from typing import Any

# Public API — one allocator + one wrapper. Keep surface tiny so the per-MCP
# call site stays one or two lines.

DEFAULT_ID_LEN_BYTES = 4  # → 8 hex chars
TAG_PREFIX = "untrusted"

# Canonical strip pattern — matches BOTH the open tag and the id-bearing close
# tag (`<untrusted:cap id="..">` / `</untrusted:cap id="..">`) and the id-less
# variant (`<untrusted:browser>`). SSOT for every consumer that needs to remove
# markers (e.g. synthesizers presenting a deterministic exec result with no LLM
# in the loop) — don't re-derive this regex elsewhere.
MARKER_RE = re.compile(rf"</?{TAG_PREFIX}:[^>]*>")


def strip_markers(text: Any) -> str:
    """Remove every untrusted marker from ``text`` and trim surrounding space.

    Falsy → ``""``; non-str coerced via ``str()`` (mirrors ``wrap_untrusted``'s
    defensive coercion). Use when the wrapped content goes somewhere no LLM
    reads it (the anti-injection markers are then just visual noise).
    """
    if not text:
        return ""
    if not isinstance(text, str):
        text = str(text)
    return MARKER_RE.sub("", text).strip()


# One WELL-FORMED wrapper pair exactly as ``wrap_untrusted`` emits it (``open\nbody\nclose``): the close tag must
# carry the open tag's capability and id, so a lone or forged tag inside a body is not taken for a wrapper.
_PAIR_RE = re.compile(
    rf'<{TAG_PREFIX}:(?P<cap>[^\s>]+)(?P<id> id="[^"]*")?>\n(?P<body>.*?)\n</{TAG_PREFIX}:(?P=cap)(?(id)(?P=id))>',
    re.DOTALL,
)


def unwrap_untrusted(value: Any) -> Any:
    """*value* with every wrapper pair removed from its strings (dict values and list items are walked; keys and
    other types stay), the body kept as it was — NOT trimmed, unlike :func:`strip_markers`.

    For a consumer that reads a tool result with NO LLM in the loop (the workflow engine): the markers are
    prompt-injection fences for a model, and in step data / a written file they are only noise that corrupts
    the content. Only a complete pair with matching capability and id is removed; anything else stays.
    """
    if isinstance(value, str):
        return _PAIR_RE.sub(lambda m: m.group("body"), value) if f"<{TAG_PREFIX}:" in value else value
    if isinstance(value, dict):
        return {k: unwrap_untrusted(v) for k, v in value.items()}
    if isinstance(value, list):
        return [unwrap_untrusted(v) for v in value]
    return value


def new_marker_id() -> str:
    """Return a fresh 8-hex-char marker id for a single tool call.

    Callers normally allocate one id per ``tools/call`` and pass it into
    every ``wrap_untrusted`` invocation for that call — this groups all
    wrapped strings under one boundary and makes the LLM-side instructions
    unambiguous about which content came from the same external response.
    """
    return secrets.token_hex(DEFAULT_ID_LEN_BYTES)


def wrap_untrusted(
    capability: str,
    content: str,
    *,
    marker_id: str,
) -> str:
    """Wrap a string with the untrusted marker pair.

    Args:
      capability: MCP capability slug (e.g. ``"imap_mail"``,
        ``"telegram_userbot"``). Goes into the tag name so the LLM sees
        which source the content came from.
      content: the external string to wrap. ``None`` or non-string is
        coerced to its ``str()`` representation — strings are the expected
        case but we don't want to swallow exceptions inside the read path.
      marker_id: the per-call id from :func:`new_marker_id`.

    Returns: the wrapped string. Safe to feed directly into a JSON value
    field that an MCP serialises into ``content[0].text``.
    """
    if content is None:
        return ""
    if not isinstance(content, str):
        content = str(content)
    cap = (capability or "").strip().lower() or "unknown"
    mid = marker_id.strip()
    if not mid:
        raise ValueError("wrap_untrusted requires a non-empty marker_id")
    open_tag = f'<{TAG_PREFIX}:{cap} id="{mid}">'
    close_tag = f'</{TAG_PREFIX}:{cap} id="{mid}">'
    return f"{open_tag}\n{content}\n{close_tag}"


def wrap_untrusted_mapping(
    capability: str,
    mapping: dict[str, Any],
    *,
    marker_id: str,
    keys=None,
) -> dict[str, Any]:
    """Return a shallow copy of ``mapping`` with selected non-empty string
    values wrapped in untrusted markers.

    For structured metadata dicts (PDF core properties, pptx core props,
    spreadsheet sheet props) whose VALUES carry attacker-controllable document
    text but reach the LLM as a side dict rather than the main extracted body.
    The main ``text``/``markdown`` body is wrapped separately by the caller —
    pass the SAME ``marker_id`` so the whole tool call shares one boundary.

    Args:
      keys: optional iterable restricting which keys get wrapped; ``None``
        wraps every string value. Non-string / empty values pass through
        untouched (so int counts, paths the caller relativises, etc. survive).
    """
    selected = set(keys) if keys is not None else None
    out: dict[str, Any] = {}
    for key, value in mapping.items():
        if (selected is None or key in selected) and isinstance(value, str) and value:
            out[key] = wrap_untrusted(capability, value, marker_id=marker_id)
        else:
            out[key] = value
    return out


__all__ = [
    "new_marker_id",
    "wrap_untrusted",
    "wrap_untrusted_mapping",
    "strip_markers",
    "unwrap_untrusted",
    "MARKER_RE",
    "DEFAULT_ID_LEN_BYTES",
    "TAG_PREFIX",
]
