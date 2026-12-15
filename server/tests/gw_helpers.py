# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""A test-side gateway: signs requests and mints identity tokens with an ed25519 key, written from the wire format alone (https://abt.nz/it-support/en/docs/operators-and-tokens/),
so it is an independent check of the relay's verifier. Not imported by the relay."""
from __future__ import annotations

import base64
import hashlib
import itertools
import json
import secrets
import time
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

PROJECT = "1901"
COMPANY = "c0c0c0c0-0000-4000-8000-000000000001"
ALICE = "11111111-1111-4111-8111-111111111111"
BOB = "22222222-2222-4222-8222-222222222222"
AGENT = "support-main"
OTHER_AGENT = "support-other"

_counter = itertools.count(1)


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class Gateway:
    def __init__(self, seed: bytes = bytes(range(10, 42)), project: str = PROJECT) -> None:
        self.key = Ed25519PrivateKey.from_private_bytes(seed)
        self.raw_pub = self.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.pub_b64 = base64.b64encode(self.raw_pub).decode()
        self.kid = hashlib.sha256(self.raw_pub).hexdigest()[:16]
        self.project = project

    # -- request signature
    def signature(self, *, method: str, path: str, body: bytes, headers: dict[str, str], ts: int | None = None, nonce: str | None = None,
                  aud: str = "support") -> str:
        ts = int(time.time()) if ts is None else ts
        nonce = nonce or f"n{next(_counter):06d}" + secrets.token_hex(6)
        fields = ["abt-gw-sig/1", aud]
        for name in ("X-ABT-Project-Num", "X-ABT-Company-Id", "X-ABT-User-Id", "X-ABT-Task-Id", "X-ABT-Run-Id", "X-ABT-Agent"):
            fields.append(headers.get(name, "").strip())
        fields += [method.upper(), path.split("?", 1)[0], hashlib.sha256(body).hexdigest(), str(ts), nonce]
        sig = self.key.sign("\n".join(fields).encode())
        return f"v1;kid={self.kid};ts={ts};nonce={nonce};sig={b64u(sig)}"

    def identity_headers(self, user: str = ALICE, *, company: str = COMPANY, project: str | None = None, agent: str = "support") -> dict[str, str]:
        return {"X-ABT-Project-Num": project or self.project, "X-ABT-Company-Id": company, "X-ABT-User-Id": user, "X-ABT-Agent": agent}

    def signed(self, method: str, path: str, body: bytes = b"", *, user: str = ALICE, company: str = COMPANY, ts: int | None = None,
               nonce: str | None = None, project: str | None = None, token: str | None = None, **kw: Any) -> dict[str, str]:
        """Headers of one gateway -> relay request (identity headers + signature [+ the delegated token])."""
        h = self.identity_headers(user, company=company, project=project)
        h["X-ABT-Gateway-Signature"] = self.signature(method=method, path=path, body=body, headers=h, ts=ts, nonce=nonce, **kw)
        if token is not None:
            h["X-ABT-Delegated-Token"] = token
        return h

    # -- tokens
    def claims(self, kind: str, *, user: str = ALICE, company: str = COMPANY, agent_id: str = AGENT, life: int | None = None, iat: int | None = None,
               jti: str | None = None, **extra: Any) -> dict[str, Any]:
        # iat = now, never earlier: a verifier refuses what was issued before the relay process started (the first test may run within a second of it)
        iat = int(time.time()) if iat is None else iat
        life = (690 if kind == "delegated" else 60) if life is None else life
        c: dict[str, Any] = {"iss": "gateway", "kind": kind, "aud": "support", "project": self.project, "iat": iat, "exp": iat + life,
                             "jti": jti or f"j{next(_counter):06d}" + secrets.token_hex(6), "user": user, "company": company,
                             "agent_id": agent_id, "agent_queue": "support", "adm": False}
        c.update(extra)
        return c

    def token_from_bytes(self, claim_bytes: bytes) -> str:
        sig = self.key.sign(b"abt-id-tok/1\n" + claim_bytes)
        return f"v1;kid={self.kid};c={b64u(claim_bytes)};sig={b64u(sig)}"

    def token(self, kind: str, **kw: Any) -> str:
        """kind: delegated | operator; the keywords are those of ``claims`` (a claim set to None is left out)."""
        c = self.claims(kind, **kw)
        return self.token_from_bytes(json.dumps({k: v for k, v in c.items() if v is not None}, sort_keys=True, separators=(",", ":")).encode())

    def delegated(self, **kw: Any) -> str:
        return self.token("delegated", **kw)

    def operator(self, **kw: Any) -> str:
        return self.token("operator", **kw)
