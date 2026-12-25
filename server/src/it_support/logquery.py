# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The log leaves out the part of an address after "?".

Request lines are built without it: the server writes them from a scope that has ``MARK`` as its query (``without_query``).
Every handler that writes to stdout or stderr also cleans its finished text (``protect``): tracebacks, warnings and lines of a
form not known here. That second step has a limit: it recognises a value only after "?", or as the quoted value of a
``query_string``."""
from __future__ import annotations

import contextlib
import copy
import functools
import logging
import re
import sys
from typing import Any

MARK = "***"  # ASCII: uvicorn decodes it; a line reads "GET /dist/quick?*** HTTP/1.1"

# The value of a scope's query_string. It also ends at a space, which a request's query cannot hold: where a text that a line
# quotes opens such a value, the fields after it stay. And it ends where a string of a JSON line ends, so such a line stays valid.
_SCOPE = re.compile(r"""(query_string['"]?\s*[:=]\s*b?(['"]))(?:\\[^ \r\n]|(?!\2|"[\]}]*+(?:, |(?![^\r\n])))[^\\ \r\n])*+""")
# A word with a "?": only spaces and line ends end it, as neither can be in a request's address. The look-behind starts one
# attempt for each word, which keeps the search linear.
_WORD = re.compile(r"(?<![^ \r\n])([^ \r\n?]*+)\?([^ \r\n]+)")
_CLOSERS = "\"'`)]}>,;:.!?\\"  # stay at the end of a word: quotes and brackets around an address
_OWN = ("support", "it_support")  # the relay's own loggers
_PLAIN = logging.Formatter("%(levelname)s: %(name)s: %(message)s")


def without_query(app: Any, scope: Any) -> tuple[Any, Any]:
    """``(application, scope)`` for the server: it writes its lines from this scope, which has ``MARK`` as its query, while the
    application still gets the request's own scope. Without a query: both unchanged."""
    if not scope["query_string"]:
        return app, scope

    async def with_query(_scope: Any, receive: Any, send: Any) -> Any:
        return await app(scope, receive, send)  # the result too: uvicorn checks it

    return with_query, {**scope, "query_string": MARK.encode()}


def _cut(addresses_only: bool, match: re.Match[str]) -> str:
    head, rest = match.groups()
    body = rest.rstrip(_CLOSERS)
    if not body or (addresses_only and "/" not in head):
        return match.group()
    return f"{head}?{MARK}{rest[len(body):]}"


def clean(text: str, *, addresses_only: bool = False) -> str:
    """``text`` without what stands after "?" in a word, and without the value of a ``query_string``. ``addresses_only``: only
    in a word that has a "/" before the "?", for the relay's own messages."""
    text = _SCOPE.sub(rf"\1{MARK}", text)
    return _WORD.sub(functools.partial(_cut, addresses_only), text)


def _unformatted(record: logging.LogRecord) -> logging.LogRecord:
    """A copy of a record that its formatter refused, for ``_PLAIN``."""
    try:
        message = record.getMessage()
    except Exception:  # noqa: BLE001 — the arguments do not fit the message
        message = f"{record.msg} (arguments left out)"
    record = copy.copy(record)
    record.msg, record.args = message, None
    return record


class _QueryFreeFormatter(logging.Formatter):
    """Cleans what another formatter made of a record. It does not raise for a record that one refuses: logging would then
    print the message and its arguments as they are."""

    def __init__(self, inner: logging.Formatter) -> None:
        super().__init__()
        self._inner = inner

    def format(self, record: logging.LogRecord) -> str:
        try:
            text = self._inner.format(record)
        except Exception:  # noqa: BLE001 — the line is kept, in a plain form
            text = _PLAIN.format(_unformatted(record))
        return clean(text, addresses_only=record.name.partition(".")[0] in _OWN)


def _not_written(handler: logging.Handler, record: logging.LogRecord) -> None:
    """In place of ``Handler.handleError``, which prints the message and its arguments as they are."""
    if not (logging.raiseExceptions and sys.stderr):
        return
    kind = type(sys.exc_info()[1]).__name__
    with contextlib.suppress(Exception):
        sys.stderr.write(f"a log line was not written ({kind}): {ascii(handler.format(record))}\n")


def protect(handler: logging.Handler) -> None:
    """Make ``handler`` write cleaned lines; once, however often it is called."""
    if isinstance(handler.formatter, _QueryFreeFormatter):
        return
    handler.setFormatter(_QueryFreeFormatter(handler.formatter or logging.Formatter()))
    handler.handleError = functools.partial(_not_written, handler)  # type: ignore[method-assign]


def protect_output() -> None:
    """``protect`` every handler that writes to stdout or stderr, and ``logging.lastResort``, which takes the lines of loggers
    that have no handler."""
    streams = [s for s in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__) if s is not None]
    loggers = [logging.root, *(x for x in list(logging.root.manager.loggerDict.values()) if isinstance(x, logging.Logger))]
    for handler in [h for logger in loggers for h in logger.handlers]:
        if isinstance(handler, logging.StreamHandler) and any(getattr(handler, "stream", None) is s for s in streams):
            protect(handler)
    if logging.lastResort is not None:
        protect(logging.lastResort)
