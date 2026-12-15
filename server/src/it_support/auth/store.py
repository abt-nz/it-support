# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Operators, their bearer tokens and the OAuth clients/codes/tokens in sqlite (<data_dir>/auth.sqlite3, WAL).

A static token is ``its_`` + 32 random bytes (urlsafe). OAuth access/refresh tokens are ``its_at_...`` / ``its_rt_...``.
Only the sha256 of a token or code is stored; a secret is shown once at creation and never logged.
A disabled operator or a revoked token is invalid (an OAuth token too). An OAuth grant is rooted in the static token that
authenticated its login (``source_token_id``): revoking that token ends the grant, and a grant without a live source is dead."""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..private_files import prepare_sqlite_file, secure_sqlite_files

TOKEN_PREFIX = "its_"
ACCESS_PREFIX = "its_at_"
REFRESH_PREFIX = "its_rt_"
ACCESS_TTL_S = 3600.0
REFRESH_TTL_S = 30 * 86400.0
CODE_TTL_S = 60.0
EVICT_AFTER_S = 600.0  # a full client registry drops clients that never authorized once they are this old
NAME_MAX = 80
LABEL_MAX = 80
LAST_USED_GRANULARITY_S = 60.0  # last_used_at is a hint for `operators list`, not a write per request

_SCHEMA = """
CREATE TABLE IF NOT EXISTS operators (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at REAL NOT NULL, disabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tokens (
  id TEXT PRIMARY KEY, operator_id TEXT NOT NULL REFERENCES operators(id), label TEXT NOT NULL DEFAULT '',
  token_hash TEXT NOT NULL UNIQUE, created_at REAL NOT NULL, last_used_at REAL, revoked_at REAL
);
CREATE INDEX IF NOT EXISTS tokens_operator ON tokens(operator_id);
CREATE TABLE IF NOT EXISTS oauth_clients (
  client_id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', redirect_uris TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_codes (
  code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, redirect_uri TEXT NOT NULL, code_challenge TEXT NOT NULL,
  operator_id TEXT NOT NULL, resource TEXT NOT NULL, expires_at REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0,
  family_id TEXT, source_token_id TEXT
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
  id TEXT PRIMARY KEY, family_id TEXT NOT NULL, kind TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, client_id TEXT NOT NULL,
  operator_id TEXT NOT NULL REFERENCES operators(id), resource TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
  revoked_at REAL, used_at REAL, source_token_id TEXT
);
CREATE INDEX IF NOT EXISTS oauth_tokens_family ON oauth_tokens(family_id);
"""
_MIGRATIONS = (("oauth_codes", "source_token_id"), ("oauth_tokens", "source_token_id"))  # columns added after the first schema


@dataclass(frozen=True)
class Credential:
    """What opened a request or a session: a static token (``token_id``), or an OAuth grant (``grant_id`` = its family) made
    with the static token ``source_token_id``. Revoking either ends whatever the credential opened (sessions.py watchdog)."""
    token_id: str | None = None
    grant_id: str | None = None
    source_token_id: str | None = None


@dataclass(frozen=True)
class Operator:
    user_id: str
    name: str
    # The credential this operator was authenticated with; None for an operator looked up by id (tests, quick support's issuer).
    credential: Credential | None = field(default=None, compare=False)
    # The agent whose pool this operator acts in (a gateway principal); "" for a bearer operator, who has no pool. With user_id it is the
    # principal's identity: one user acting through two agents is two operators (auth/principal.py).
    agent_id: str = ""

    @property
    def principal_key(self) -> tuple[str, str]:
        """(user, agent): the identity under which a session place, an MCP push session, a job, a quick link and a tmp slot are owned. A bearer
        operator has agent "" and is never equal to a gateway principal of the same user (auth/principal.py)."""
        return self.user_id, self.agent_id

    def same_principal(self, other: "Operator") -> bool:
        return self.user_id == other.user_id and self.agent_id == other.agent_id

    @property
    def is_gateway(self) -> bool:
        return bool(self.agent_id)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def _secret(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


@dataclass(frozen=True)
class OAuthClient:
    client_id: str
    name: str
    redirect_uris: tuple[str, ...]


@dataclass(frozen=True)
class IssuedTokens:
    access_token: str
    refresh_token: str
    expires_in: int


def _text(value: str, limit: int, what: str, *, required: bool) -> str:
    s = " ".join(str(value or "").split())[:limit]
    if required and not s:
        raise ValueError(f"{what} must not be empty")
    return s


class AuthStore:
    def __init__(self, path: Path) -> None:
        prepare_sqlite_file(path)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(_SCHEMA)
            for table, column in _MIGRATIONS:
                if column not in {r["name"] for r in self._db.execute(f"PRAGMA table_info({table})")}:
                    self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")  # old rows stay NULL = no live source = dead
        secure_sqlite_files(path)  # the WAL/shm sidecars exist now

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # -- create
    def create_operator(self, name: str, operator_id: str | None = None) -> Operator:
        """``operator_id`` is for tests and restores; None = a fresh uuid4."""
        name = _text(name, NAME_MAX, "operator name", required=True)
        oid = str(uuid.UUID(operator_id)) if operator_id else str(uuid.uuid4())
        with self._lock:
            try:
                self._db.execute("INSERT INTO operators(id,name,created_at) VALUES(?,?,?)", (oid, name, time.time()))
            except sqlite3.IntegrityError:
                raise ValueError(f"operator {oid} already exists") from None
        return Operator(oid, name)

    def ensure_operator(self, operator_id: str, name: str) -> tuple[Operator, bool]:
        """Idempotent create for an automation that owns the ids: ``(operator, created)``. An existing operator is renamed when
        the name differs. A disabled one is enabled again, and every token it still had is revoked first (with the OAuth grants
        made through it): a token that died with the operator never revives, the caller issues a new one."""
        name = _text(name, NAME_MAX, "operator name", required=True)
        oid = str(uuid.UUID(operator_id))
        with self._lock:
            row = self._db.execute("SELECT name, disabled FROM operators WHERE id=?", (oid,)).fetchone()
            if row is None:
                return self.create_operator(name, oid), True
            if row["disabled"]:
                self.revoke_all_tokens(oid)
                self._db.execute("UPDATE operators SET name=?, disabled=0 WHERE id=?", (name, oid))
            elif row["name"] != name:
                self._db.execute("UPDATE operators SET name=? WHERE id=?", (name, oid))
        return Operator(oid, name), False

    def operator_state(self, operator_id: str) -> str | None:
        """``"enabled"``, ``"disabled"`` or None for an unknown id."""
        with self._lock:
            row = self._db.execute("SELECT disabled FROM operators WHERE id=?", (operator_id,)).fetchone()
        return None if row is None else ("disabled" if row["disabled"] else "enabled")

    def create_token(self, operator_id: str, label: str = "") -> tuple[str, str]:
        """A new token for an enabled operator. Returns ``(token_id, token)``; the token cannot be read back later."""
        label = _text(label, LABEL_MAX, "token label", required=False)
        with self._lock:
            if self.operator(operator_id) is None:
                raise ValueError(f"no enabled operator {operator_id}")
            token, tid = new_token(), str(uuid.uuid4())
            self._db.execute("INSERT INTO tokens(id,operator_id,label,token_hash,created_at) VALUES(?,?,?,?,?)",
                             (tid, operator_id, label, hash_token(token), time.time()))
        return tid, token

    def issue_token(self, operator_id: str, label: str = "", *, replace_label: bool = False) -> tuple[str, str]:
        """``create_token``, and with ``replace_label`` the operator's other live tokens with the same label are revoked once the
        new one is stored (never before: a failure in between leaves the old token working, not the operator without one).
        A replacement needs a label to match on."""
        label = _text(label, LABEL_MAX, "token label", required=replace_label)
        with self._lock:
            tid, token = self.create_token(operator_id, label)
            if replace_label:
                self.revoke_label(operator_id, label, keep=tid)
        return tid, token

    # -- check
    def lookup(self, token: str) -> Operator | None:
        """The operator a static token or a live OAuth access token belongs to; None for anything else."""
        return self.lookup_static(token) or self.lookup_access(token)

    def lookup_static(self, token: str) -> Operator | None:
        """The operator a static token belongs to; None for an unknown or revoked token or a disabled operator."""
        found = self.static_login(token)
        return found[1] if found else None

    def static_login(self, token: str) -> tuple[str, Operator] | None:
        """``(token_id, operator)`` for a live static token (the OAuth login accepts only this), else None."""
        with self._lock:
            row = self._db.execute(
                "SELECT t.id AS tid, t.last_used_at AS used, o.id AS oid, o.name AS name FROM tokens t JOIN operators o ON o.id=t.operator_id "
                "WHERE t.token_hash=? AND t.revoked_at IS NULL AND o.disabled=0", (hash_token(token),)).fetchone()
            if row is None:
                return None
            now = time.time()
            if row["used"] is None or now - row["used"] >= LAST_USED_GRANULARITY_S:
                self._db.execute("UPDATE tokens SET last_used_at=? WHERE id=?", (now, row["tid"]))
            return row["tid"], Operator(row["oid"], row["name"], Credential(token_id=row["tid"]))

    def operator(self, operator_id: str) -> Operator | None:
        """An enabled operator by id (quick support re-checks its issuer before it opens a session)."""
        with self._lock:
            row = self._db.execute("SELECT id, name FROM operators WHERE id=? AND disabled=0", (operator_id,)).fetchone()
        return Operator(row["id"], row["name"]) if row else None

    def display_name(self, user_id: str) -> str:
        """The name shown for a gateway user (consent dialog, PC indicator, journal): the name directory (`PUT /admin/operators/{id}`), whatever the
        operator's state, else ``user <first 8 of the id>``. A store error falls back to the same placeholder: a name never blocks a call."""
        try:
            with self._lock:
                row = self._db.execute("SELECT name FROM operators WHERE id=?", (user_id,)).fetchone()
        except sqlite3.Error:
            row = None
        return row["name"] if row else f"user {str(user_id)[:8]}"

    # -- revoke
    def revoke_token(self, token_id: str) -> bool:
        """True when a live token was revoked. The OAuth grants made through it end too."""
        now = time.time()
        with self._lock:
            cur = self._db.execute("UPDATE tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (now, token_id))
            self._db.execute("UPDATE oauth_tokens SET revoked_at=? WHERE source_token_id=? AND revoked_at IS NULL", (now, token_id))
            return cur.rowcount > 0

    def revoke_label(self, operator_id: str, label: str, keep: str | None = None) -> int:
        """Revoke the operator's live tokens whose label is exactly ``label`` (and the OAuth grants made with them), except ``keep``.
        Returns how many were revoked. Another operator's tokens and other labels are never touched."""
        with self._lock:
            ids = [r["id"] for r in self._db.execute(
                "SELECT id FROM tokens WHERE operator_id=? AND label=? AND revoked_at IS NULL AND id<>?", (operator_id, label, keep or ""))]
            return sum(1 for tid in ids if self.revoke_token(tid))

    def revoke_all_tokens(self, operator_id: str) -> int:
        """Revoke every live token of the operator (and the OAuth grants made with them). Returns how many."""
        with self._lock:
            ids = [r["id"] for r in self._db.execute("SELECT id FROM tokens WHERE operator_id=? AND revoked_at IS NULL", (operator_id,))]
            return sum(1 for tid in ids if self.revoke_token(tid))

    def disable_and_revoke(self, operator_id: str) -> int:
        """Disable the operator and revoke every live token of it (and the OAuth grants made with them) in ONE transaction:
        a crash or sqlite error leaves both or neither. Returns how many static tokens were revoked. An already disabled
        operator is fine (leftover live tokens are still revoked); an unknown id revokes nothing."""
        now = time.time()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("UPDATE operators SET disabled=1 WHERE id=? AND disabled=0", (operator_id,))
                ids = [r["id"] for r in self._db.execute("SELECT id FROM tokens WHERE operator_id=? AND revoked_at IS NULL", (operator_id,))]
                for tid in ids:
                    self._db.execute("UPDATE tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (now, tid))
                    self._db.execute("UPDATE oauth_tokens SET revoked_at=? WHERE source_token_id=? AND revoked_at IS NULL", (now, tid))
                self._db.execute("UPDATE oauth_tokens SET revoked_at=? WHERE operator_id=? AND revoked_at IS NULL", (now, operator_id))
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:  # sqlite may already have rolled back by itself (RAISE(ROLLBACK), OR ROLLBACK)
                    try:
                        self._db.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass  # never hide the original error behind a failed rollback
                raise
            return len(ids)

    def revoke_grant(self, family_id: str) -> bool:
        """End one OAuth grant (see ``list_grants``). True when it was live."""
        with self._lock:
            return self._db.execute("UPDATE oauth_tokens SET revoked_at=? WHERE family_id=? AND revoked_at IS NULL", (time.time(), family_id)).rowcount > 0

    def disable_operator(self, operator_id: str) -> bool:
        """True when an enabled operator was disabled (its tokens stay stored but stop working)."""
        with self._lock:
            cur = self._db.execute("UPDATE operators SET disabled=1 WHERE id=? AND disabled=0", (operator_id,))
            if cur.rowcount > 0:  # lookups already join on disabled=0; revoking too keeps the rows honest
                self._db.execute("UPDATE oauth_tokens SET revoked_at=? WHERE operator_id=? AND revoked_at IS NULL", (time.time(), operator_id))
            return cur.rowcount > 0

    # -- list (never a token or a hash)
    def list_operators(self) -> list[dict[str, Any]]:
        with self._lock:
            ops = [dict(r) for r in self._db.execute("SELECT id, name, created_at, disabled FROM operators ORDER BY created_at, id")]
            toks = [dict(r) for r in self._db.execute(
                "SELECT id, operator_id, label, created_at, last_used_at, revoked_at FROM tokens ORDER BY created_at, id")]
        grants = self.list_grants()
        for o in ops:
            o["grants"] = [{k: v for k, v in g.items() if k != "operator_id"} for g in grants if g["operator_id"] == o["id"]]
            o["disabled"] = bool(o["disabled"])
            o["tokens"] = [{k: v for k, v in t.items() if k != "operator_id"} for t in toks if t["operator_id"] == o["id"]]
        return ops

    def list_grants(self) -> list[dict[str, Any]]:
        """Live OAuth grants (one per unexpired, unrevoked refresh-token family): id, operator, client, the static token it was
        made with, creation time. Never a token or a hash."""
        with self._lock:
            return [dict(r) for r in self._db.execute(
                "SELECT t.family_id AS id, t.operator_id, t.client_id, c.name AS client_name, t.source_token_id, "
                "(SELECT MIN(f.created_at) FROM oauth_tokens f WHERE f.family_id=t.family_id) AS created_at "
                "FROM oauth_tokens t LEFT JOIN oauth_clients c ON c.client_id=t.client_id "
                "WHERE t.kind='refresh' AND t.used_at IS NULL AND t.revoked_at IS NULL AND t.expires_at>? ORDER BY created_at, t.family_id",
                (time.time(),))]

    def _source_live(self, source_token_id: str | None) -> bool:
        row = self._db.execute("SELECT 1 FROM tokens WHERE id=? AND revoked_at IS NULL", (source_token_id or "",)).fetchone()
        return row is not None

    # -- OAuth: clients
    def client_count(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM oauth_clients").fetchone()[0]

    def create_client(self, name: str, redirect_uris: list[str], max_clients: int) -> OAuthClient | None:
        """Register a public client. When the registry is full the oldest clients that never got a code or a token and are
        older than ``EVICT_AFTER_S`` make room (one per new client); None when there are not enough of those."""
        name = _text(name, LABEL_MAX, "client name", required=False)
        now = time.time()
        with self._lock:
            over = self.client_count() - max_clients + 1
            if over > 0:
                stale = [r[0] for r in self._db.execute(
                    "SELECT client_id FROM oauth_clients WHERE created_at<? AND client_id NOT IN (SELECT client_id FROM oauth_tokens) "
                    "AND client_id NOT IN (SELECT client_id FROM oauth_codes) ORDER BY created_at, client_id LIMIT ?", (now - EVICT_AFTER_S, over))]
                if len(stale) < over:
                    return None
                self._db.executemany("DELETE FROM oauth_clients WHERE client_id=?", [(c,) for c in stale])
            cid = "itc_" + secrets.token_urlsafe(16)
            self._db.execute("INSERT INTO oauth_clients(client_id,name,redirect_uris,created_at) VALUES(?,?,?,?)", (cid, name, json.dumps(redirect_uris), now))
        return OAuthClient(cid, name, tuple(redirect_uris))

    def client(self, client_id: str) -> OAuthClient | None:
        with self._lock:
            row = self._db.execute("SELECT client_id, name, redirect_uris FROM oauth_clients WHERE client_id=?", (client_id[:128],)).fetchone()
        return OAuthClient(row["client_id"], row["name"], tuple(json.loads(row["redirect_uris"]))) if row else None

    # -- OAuth: codes
    def create_code(self, client_id: str, redirect_uri: str, code_challenge: str, operator_id: str, resource: str, source_token_id: str) -> str | None:
        """A single-use authorization code (60 s). None when the operator is no longer enabled or the static token the
        login used (``source_token_id``) is revoked."""
        now = time.time()
        with self._lock:
            if self.operator(operator_id) is None or not self._source_live(source_token_id):
                return None
            self._purge(now)
            code = _secret("itcode_")
            self._db.execute("INSERT INTO oauth_codes(code_hash,client_id,redirect_uri,code_challenge,operator_id,resource,expires_at,source_token_id) VALUES(?,?,?,?,?,?,?,?)",
                             (hash_token(code), client_id, redirect_uri, code_challenge, operator_id, resource, now + CODE_TTL_S, source_token_id))
        return code

    def take_code(self, code: str) -> dict[str, Any] | None:
        """Spend a code: its row, or None when unknown, expired or already spent. Presenting a spent code revokes the
        tokens it produced. The code is gone for good whether or not the caller's other checks pass."""
        now = time.time()
        with self._lock:
            row = self._db.execute("SELECT * FROM oauth_codes WHERE code_hash=?", (hash_token(code),)).fetchone()
            if row is None:
                return None
            if row["used"]:
                if row["family_id"]:
                    self._revoke_family(row["family_id"])
                return None
            self._db.execute("UPDATE oauth_codes SET used=1 WHERE code_hash=?", (row["code_hash"],))
            return dict(row) if row["expires_at"] > now else None

    # -- OAuth: tokens
    def issue_tokens(self, client_id: str, operator_id: str, resource: str, source_token_id: str | None, *,
                     family_id: str | None = None, code: str | None = None) -> IssuedTokens | None:
        """A new access + refresh pair (same family as the refresh token it rotates, else a new family), rooted in the static
        token ``source_token_id``. None for a disabled operator or a revoked source token."""
        now = time.time()
        with self._lock:
            if self.operator(operator_id) is None or not self._source_live(source_token_id):
                return None
            family = family_id or str(uuid.uuid4())
            at, rt = _secret(ACCESS_PREFIX), _secret(REFRESH_PREFIX)
            for kind, tok, ttl in (("access", at, ACCESS_TTL_S), ("refresh", rt, REFRESH_TTL_S)):
                self._db.execute(
                    "INSERT INTO oauth_tokens(id,family_id,kind,token_hash,client_id,operator_id,resource,created_at,expires_at,source_token_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (str(uuid.uuid4()), family, kind, hash_token(tok), client_id, operator_id, resource, now, now + ttl, source_token_id))
            if code:
                self._db.execute("UPDATE oauth_codes SET family_id=? WHERE code_hash=?", (family, hash_token(code)))
        return IssuedTokens(at, rt, int(ACCESS_TTL_S))

    def lookup_access(self, token: str) -> Operator | None:
        """The operator behind a live OAuth access token (not expired, not revoked, operator enabled, source static token live)."""
        if not token.startswith(ACCESS_PREFIX):
            return None
        with self._lock:
            row = self._db.execute(
                "SELECT o.id AS oid, o.name AS name, t.family_id AS fid, t.source_token_id AS sid FROM oauth_tokens t JOIN operators o ON o.id=t.operator_id "
                "JOIN tokens s ON s.id=t.source_token_id AND s.revoked_at IS NULL "
                "WHERE t.token_hash=? AND t.kind='access' AND t.revoked_at IS NULL AND t.expires_at>? AND o.disabled=0",
                (hash_token(token), time.time())).fetchone()
        return Operator(row["oid"], row["name"], Credential(grant_id=row["fid"], source_token_id=row["sid"])) if row else None

    def credential_live(self, operator_id: str, credential: Credential | None) -> bool:
        """True while the operator is enabled and the credential that opened something is not revoked: a static token not
        revoked, or an OAuth grant with a live family whose source static token is not revoked. No credential = the operator check only.
        Expiry does not count: a session opened with an access token outlives it."""
        with self._lock:
            if self.operator(operator_id) is None:
                return False
            if credential is None:
                return True
            if credential.token_id is not None and not self._source_live(credential.token_id):
                return False
            if credential.grant_id is not None:
                if not self._source_live(credential.source_token_id):
                    return False
                return self._db.execute("SELECT 1 FROM oauth_tokens WHERE family_id=? AND revoked_at IS NULL LIMIT 1",
                                        (credential.grant_id,)).fetchone() is not None
            return True

    def rotate_refresh(self, refresh_token: str, client_id: str) -> tuple[str, IssuedTokens | None]:
        """Exchange a refresh token. ``("ok", tokens)``, or ``("invalid", None)``; ``("reuse", None)`` when an already
        rotated token is presented (the whole family is revoked)."""
        now = time.time()
        with self._lock:
            row = self._db.execute("SELECT * FROM oauth_tokens WHERE token_hash=? AND kind='refresh'", (hash_token(refresh_token),)).fetchone()
            if row is None or row["client_id"] != client_id:
                return "invalid", None
            if row["used_at"] is not None:
                self._revoke_family(row["family_id"])
                return "reuse", None
            if row["revoked_at"] is not None or row["expires_at"] <= now:
                return "invalid", None
            self._db.execute("UPDATE oauth_tokens SET used_at=? WHERE id=?", (now, row["id"]))
            tokens = self.issue_tokens(client_id, row["operator_id"], row["resource"], row["source_token_id"], family_id=row["family_id"])
        return ("ok", tokens) if tokens else ("invalid", None)

    def revoke_oauth_token(self, token: str, client_id: str) -> bool:
        """RFC 7009: revoke the family of an access or refresh token that belongs to ``client_id``."""
        with self._lock:
            row = self._db.execute("SELECT family_id, client_id FROM oauth_tokens WHERE token_hash=?", (hash_token(token),)).fetchone()
            if row is None or row["client_id"] != client_id:
                return False
            self._revoke_family(row["family_id"])
            return True

    def _revoke_family(self, family_id: str) -> None:
        self._db.execute("UPDATE oauth_tokens SET revoked_at=? WHERE family_id=? AND revoked_at IS NULL", (time.time(), family_id))

    def _purge(self, now: float) -> None:
        """Drop spent/expired codes and tokens long dead (called on code creation, so the tables stay small)."""
        self._db.execute("DELETE FROM oauth_codes WHERE expires_at<?", (now - 3600,))
        self._db.execute("DELETE FROM oauth_tokens WHERE expires_at<? OR (revoked_at IS NOT NULL AND revoked_at<?)", (now - 86400, now - 86400))
