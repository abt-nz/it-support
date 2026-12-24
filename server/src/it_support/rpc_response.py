# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""How the JSON-RPC answers of POST /mcp are written (PROTOCOL.md "MCP transport"): app.py and auth/gate.py share it.
Text without a UTF-8 form (surrogates.py) goes out as U+FFFD, so that an answer can always be encoded."""
from __future__ import annotations

import json
from typing import Any

from fastapi.responses import JSONResponse

from .surrogates import replace_surrogates


class RpcResponse(JSONResponse):
    def render(self, content: Any) -> bytes:
        # ensure_ascii=False keeps every code point literal in the text, so the finished text is the one place to replace them
        return replace_surrogates(json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":"))).encode("utf-8")


def can_echo_id(rpc_id: Any) -> bool:
    """A request id can be written back unchanged: it has a JSON form (no NaN or infinity) that UTF-8 can encode."""
    try:
        json.dumps([[[[rpc_id]]]], ensure_ascii=False, allow_nan=False).encode("utf-8")  # nested deeper than an answer carries it
    except (ValueError, RecursionError):
        return False
    return True
