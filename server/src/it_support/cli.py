# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Console entry point: `it-support serve` runs the relay on uvicorn; `it-support operators ...` manages operators and their tokens; `it-support keys ...` makes the release signing key."""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any, Sequence

# uvicorn waits for open HTTP responses at shutdown, and an MCP SSE stream (`GET /mcp`) never ends by itself: after this many
# seconds it cancels what is still open. The streams also end at the first SIGTERM (RelayServer), so this is the backstop.
GRACEFUL_SHUTDOWN_S = 5


def relay_server(config: "uvicorn.Config") -> "uvicorn.Server":
    """A uvicorn server that tells the relay's MCP streams to finish at the first SIGTERM/SIGINT, so a stop does not wait for them."""
    import uvicorn

    from .mcp_push import stop_all

    class RelayServer(uvicorn.Server):
        def handle_exit(self, sig, frame) -> None:  # type: ignore[no-untyped-def]
            stop_all()
            super().handle_exit(sig, frame)

    return RelayServer(config)


def server_config(app: Any = "it_support.app:app", *, host: str = "127.0.0.1", port: int = 8130, log_level: str | None = None) -> "uvicorn.Config":
    """The only place that builds the relay's uvicorn configuration (`serve` and the test harnesses). The limits on WebSockets and
    on HTTP headers and answers are checked first: ``wsguard.LimitCheckError`` when the installed libraries do not apply them."""
    import uvicorn

    from . import httpguard, logquery, wsguard

    wsguard.self_check()
    httpguard.self_check()
    # proxy_headers off: clientip.client_ip (trusted_proxies) is the only place that believes X-Forwarded-For.
    config = uvicorn.Config(app, host=host, port=port, log_level=log_level, proxy_headers=False,
                            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S,
                            **httpguard.http_options(), **wsguard.ws_options())
    logquery.protect_output()  # after the constructor, which makes uvicorn's handlers anew
    return config


def serve(host: str, port: int) -> None:
    from . import wsguard

    try:
        config = server_config(host=host, port=port)
    except wsguard.LimitCheckError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
    relay_server(config).run()


def _ts(value: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(value)) if value else "-"


def operators_cmd(args: argparse.Namespace, out=None) -> int:
    """The `operators` subcommands against <data_dir>/auth.sqlite3 (data dir from the normal configuration)."""
    from .auth.store import AuthStore
    from .config import Settings

    out = out or sys.stdout
    try:
        store = AuthStore(Settings.from_env().data_dir / "auth.sqlite3")
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        if args.op == "add":
            op = store.create_operator(args.name, args.id)
            tid, token = store.create_token(op.user_id, args.label)
            print(f"operator {op.user_id}  {op.name}\ntoken id {tid}\ntoken {token}\nThis token is shown once; store it now.", file=out)
        elif args.op == "token":
            tid, token = store.create_token(args.operator, args.label)
            print(f"token id {tid}\ntoken {token}\nThis token is shown once; store it now.", file=out)
        elif args.op == "list":
            for o in store.list_operators():
                print(f"{o['id']}  {o['name']}  created {_ts(o['created_at'])}{'  DISABLED' if o['disabled'] else ''}", file=out)
                for t in o["tokens"]:
                    state = f"revoked {_ts(t['revoked_at'])}" if t["revoked_at"] else "active"
                    print(f"    {t['id']}  {t['label'] or '-'}  created {_ts(t['created_at'])}  last used {_ts(t['last_used_at'])}  {state}", file=out)
                for g in o["grants"]:
                    print(f"    OAuth grant {g['id']}  client {g['client_name'] or g['client_id']}  created {_ts(g['created_at'])}  via token {g['source_token_id'] or '-'}", file=out)
        elif args.op == "revoke":
            if args.token_id:
                done, what = store.revoke_token(args.token_id), f"token {args.token_id} revoked (OAuth grants made with it too)"
            elif args.grant_id:
                done, what = store.revoke_grant(args.grant_id), f"OAuth grant {args.grant_id} revoked"
            else:
                done, what = store.disable_operator(args.operator), f"operator {args.operator} disabled"
            if not done:
                print("error: nothing to revoke (unknown id or already revoked)", file=sys.stderr)
                return 1
            print(what, file=out)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()
    return 0


def keys_cmd(args: argparse.Namespace, out=None) -> int:
    """`keys init` writes a release signing key pair; `keys show` prints the public key of a private key file."""
    from . import release_keys

    out = out or sys.stdout
    try:
        if args.op == "init":
            priv, pub_file, pub = release_keys.init_keypair(Path(args.out))
            print(f"private key {priv}  (mode 0600; keep it offline or on the deploy runner, never in a repository or CI that runs PR code)\n"
                  f"public key  {pub_file}\n"
                  f"public key (base64): {pub}\n\n"
                  f"Build the daemon with it:  SUPPORT_RELEASE=1 RELEASE_PUBKEY={pub} daemon/build.sh\n"
                  f"Publish with the private key:  tools/publish.sh --key {priv} --dist-dir <IT_SUPPORT_DIST_DIR>", file=out)
        else:
            print(release_keys.public_from_private_file(Path(args.private)), file=out)
    except (release_keys.KeyFileError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="it-support", description="Remote support relay for Windows PCs")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="run the relay (uvicorn)")
    sv.add_argument("--host", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=8130)
    ops = sub.add_parser("operators", help="manage operators and their bearer tokens").add_subparsers(dest="op", required=True)
    add = ops.add_parser("add", help="create an operator and its first token (printed once)")
    add.add_argument("--name", required=True)
    add.add_argument("--label", default="")
    add.add_argument("--id", default=None, metavar="UUID", help="use this operator id (an automation that owns the ids); default: a new one")
    tok = ops.add_parser("token", help="create another token for an operator (printed once)")
    tok.add_argument("--operator", required=True, metavar="ID")
    tok.add_argument("--label", default="")
    ops.add_parser("list", help="list operators, tokens and OAuth grants (no secrets)")
    rev = ops.add_parser("revoke", help="revoke a token (and the OAuth grants made with it), one OAuth grant, or disable an operator").add_mutually_exclusive_group(required=True)
    rev.add_argument("--token-id", metavar="ID")
    rev.add_argument("--grant-id", metavar="ID")
    rev.add_argument("--operator", metavar="ID")
    keys = sub.add_parser("keys", help="release signing keys for daemon self-update").add_subparsers(dest="op", required=True)
    kinit = keys.add_parser("init", help="write a new ed25519 release key pair (private key mode 0600, never overwrites)")
    kinit.add_argument("--out", required=True, metavar="DIR")
    kshow = keys.add_parser("show", help="print the public key (base64) of a private key file")
    kshow.add_argument("--private", required=True, metavar="PATH")
    args = ap.parse_args(argv)
    if args.cmd == "serve":
        serve(args.host, args.port)
    elif args.cmd == "keys":
        sys.exit(keys_cmd(args))
    else:
        sys.exit(operators_cmd(args))
