# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Who a request acts as, from either authentication path. One equality everywhere: (is_gateway, user, agent_id)."""
from __future__ import annotations

from dataclasses import dataclass, field

KIND_BEARER = "bearer"  # an operator token or an OAuth access token (auth/bearer.py)
KIND_DELEGATED = "delegated"  # a signed request with a delegated identity token (tools/call)
KIND_OPERATOR = "operator"  # an operator identity token (push, POST /bot/reply)
KINDS = (KIND_BEARER, KIND_DELEGATED, KIND_OPERATOR)


@dataclass(frozen=True, eq=False)
class Principal:
    """(is_gateway, user, agent_id) decide equality: ``kind`` only separates bearer from gateway, so a bearer operator never equals a gateway
    principal with the same user id, one user acting through two agents is two principals, and a delegated principal (tools/call) equals the
    operator principal (push, /bot/reply) of the same user and agent: the bot's push session reads the jobs its user started through tools/call.
    ``agent_id`` is "" for a bearer principal (no pool)."""

    kind: str
    user: str
    agent_id: str = ""
    # Display only: never compared, never part of an ownership decision.
    name: str = field(default="", compare=False)

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown principal kind {self.kind!r}")
        if self.kind != KIND_BEARER and not self.agent_id:
            raise ValueError("a gateway principal needs an agent_id")

    @property
    def is_gateway(self) -> bool:
        return self.kind != KIND_BEARER

    def _key(self) -> tuple[bool, str, str]:
        return self.is_gateway, self.user, self.agent_id

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Principal) and self._key() == other._key()

    def __hash__(self) -> int:
        return hash(self._key())
