# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Relay state in sqlite (/data/support.sqlite3): install key, PC registry, session rows, installer tickets."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .conversation import conversation_id, old_conversation_id
from .private_files import prepare_sqlite_file, secure_sqlite_files

_LOG = logging.getLogger("support")
JOURNAL_EVERY_S = 86400  # one UPDATE_ROLLED_BACK journal line per PC and version in this time

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pools (
  pool_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL UNIQUE, state TEXT NOT NULL DEFAULT 'active', state_reason TEXT,
  state_since REAL NOT NULL, install_key TEXT NOT NULL, key_version INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS pcs (
  pc_id TEXT PRIMARY KEY, machine_id TEXT NOT NULL, name TEXT NOT NULL, hostname TEXT NOT NULL,
  os_json TEXT NOT NULL DEFAULT '{}', pubkey TEXT NOT NULL, daemon_version TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'active', revoked_key_version INTEGER, created_at REAL NOT NULL,
  last_seen REAL, user_name TEXT, ip TEXT, pool_id TEXT, former_agent_id TEXT, key_version INTEGER,
  update_report TEXT,
  UNIQUE(pool_id, machine_id)
);
CREATE TABLE IF NOT EXISTS sessions (
  session_id TEXT PRIMARY KEY, pc_id TEXT NOT NULL, operator_id TEXT NOT NULL, operator_name TEXT NOT NULL,
  mode TEXT NOT NULL, kind TEXT NOT NULL, purpose TEXT NOT NULL, state TEXT NOT NULL,
  created_at REAL NOT NULL, ended_at REAL, end_reason TEXT
);
CREATE INDEX IF NOT EXISTS sessions_open ON sessions(state);
CREATE TABLE IF NOT EXISTS session_participants (
  session_id TEXT NOT NULL, pid TEXT NOT NULL, operator_id TEXT NOT NULL, operator_name TEXT NOT NULL,
  kind TEXT NOT NULL, mode TEXT NOT NULL, state TEXT NOT NULL, joined_at REAL NOT NULL, left_at REAL, leave_reason TEXT,
  PRIMARY KEY (session_id, pid)
);
CREATE INDEX IF NOT EXISTS session_participants_open ON session_participants(state);
CREATE TABLE IF NOT EXISTS installer_tickets (
  ticket_hash TEXT PRIMARY KEY, expires_at REAL NOT NULL, used_at REAL, key_version INTEGER NOT NULL, pool_id TEXT
);
CREATE TABLE IF NOT EXISTS quick_tickets (
  ticket_hash TEXT PRIMARY KEY, issuer_id TEXT NOT NULL, issuer_name TEXT NOT NULL,
  kind TEXT NOT NULL, purpose TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
  downloads INTEGER NOT NULL DEFAULT 0, used_at REAL, pc_id TEXT,
  issuer_token_id TEXT, issuer_grant_id TEXT, issuer_source_token_id TEXT, pool_id TEXT,
  issuer_agent_id TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS support_requests (
  request_id TEXT PRIMARY KEY, pc_id TEXT NOT NULL, pc_name TEXT NOT NULL, user_sid TEXT NOT NULL, windows_login TEXT NOT NULL,
  full_name TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open', created_at REAL NOT NULL, updated_at REAL NOT NULL,
  closed_at REAL, close_reason TEXT, closed_by TEXT, last_msg_id INTEGER NOT NULL DEFAULT 0, last_from TEXT,
  seen_upto INTEGER NOT NULL DEFAULT 0, shown_upto INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS support_requests_one_open ON support_requests(pc_id, user_sid) WHERE state='open';
CREATE INDEX IF NOT EXISTS support_requests_state ON support_requests(state, updated_at);
CREATE TABLE IF NOT EXISTS support_request_messages (
  request_id TEXT NOT NULL, id INTEGER NOT NULL, sender TEXT NOT NULL, text TEXT NOT NULL, at REAL NOT NULL,
  full_name TEXT, operator TEXT, kind TEXT, cmid TEXT, shown INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (request_id, id)
);
CREATE TABLE IF NOT EXISTS support_request_cmids (
  pc_id TEXT NOT NULL, user_sid TEXT NOT NULL, cmid TEXT NOT NULL, at REAL NOT NULL, ack_json TEXT NOT NULL,
  PRIMARY KEY (pc_id, user_sid, cmid)
);
CREATE TABLE IF NOT EXISTS support_responsibles (
  pool_id TEXT, user_id TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', added_at REAL NOT NULL, added_by TEXT NOT NULL,
  PRIMARY KEY (pool_id, user_id)
);
CREATE TABLE IF NOT EXISTS support_request_convs (
  request_id TEXT NOT NULL, conversation_id TEXT NOT NULL, last_at REAL NOT NULL, names_account INTEGER,
  PRIMARY KEY (request_id, conversation_id)
);
CREATE INDEX IF NOT EXISTS support_request_convs_conv ON support_request_convs(conversation_id);
CREATE TABLE IF NOT EXISTS support_conversation_owners (
  conversation_id TEXT NOT NULL, pc_id TEXT NOT NULL, user_sid TEXT NOT NULL,
  PRIMARY KEY (conversation_id, pc_id, user_sid)
);
CREATE TABLE IF NOT EXISTS principal_ends (
  user_id TEXT NOT NULL, agent_id TEXT NOT NULL DEFAULT '', ended_at REAL NOT NULL,
  PRIMARY KEY (user_id, agent_id)
);
CREATE TABLE IF NOT EXISTS support_bot_replies (
  pool_id TEXT, reply_id TEXT NOT NULL, conversation_id TEXT NOT NULL, user_id TEXT NOT NULL, text_sha TEXT NOT NULL,
  request_id TEXT NOT NULL, msg_id INTEGER NOT NULL, result_json TEXT NOT NULL, at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS file_links (
  ticket_hash TEXT PRIMARY KEY, direction TEXT NOT NULL, user_id TEXT NOT NULL, agent_id TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL, path TEXT, sha256 TEXT, created_at REAL NOT NULL, expires_at REAL NOT NULL, used_at REAL,
  token_id TEXT, grant_id TEXT, source_token_id TEXT
);
CREATE INDEX IF NOT EXISTS file_links_owner ON file_links(user_id, agent_id) WHERE used_at IS NULL;
CREATE INDEX IF NOT EXISTS file_links_expires ON file_links(expires_at);
"""
# Columns added after the first schema. They record the credential (static token / OAuth grant) that issued a quick link; rows from
# before stay all NULL = no credential recorded = only the issuer's own enabled state is checked (such tickets are short-lived).
_QUICK_MIGRATIONS = ("issuer_token_id", "issuer_grant_id", "issuer_source_token_id")

# meta key of the one-time step to conversation ids that name the PC and the Windows account (`_migrate_conversations`). The table it fills,
# `support_conversation_owners` (one row per earlier id and Windows account of a PC that had it), is never purged; later starts only add owners to ids
# that are already in it.
_CONVERSATIONS_KEY = "conversation_owners"
_RECORD_OWNERS = (
    "INSERT OR IGNORE INTO support_conversation_owners(conversation_id,pc_id,user_sid) "
    "SELECT x.conversation_id, r.pc_id, r.user_sid FROM ("
    "SELECT request_id, conversation_id FROM support_requests "
    "UNION SELECT request_id, conversation_id FROM support_request_messages WHERE sender='user' "
    "UNION SELECT request_id, conversation_id FROM support_request_convs) x "
    "JOIN support_requests r ON r.request_id=x.request_id WHERE x.conversation_id IS NOT NULL")
# user messages the bot has never been sent: `hold` or `queued` without a delivery id (one is made at the first attempt and then kept)
_NEVER_ATTEMPTED = (
    "SELECT m.request_id, m.id, m.at, m.company, m.full_name, r.pc_id, r.user_sid, r.company AS rcompany, r.full_name AS rname "
    "FROM support_request_messages m JOIN support_requests r ON r.request_id=m.request_id "
    "WHERE m.sender='user' AND m.bot_state IN ('hold','queued') AND m.bot_delivery_id IS NULL ORDER BY m.request_id, m.id")

# Columns added later: (table, column, declaration), of the support-request tables (support-bot feature) and `pcs`. Added by `ALTER TABLE` to a
# database made by an earlier version; the indexes over them (_BOT_INDEXES) are created after that step.
_SUPPORT_MIGRATIONS = (
    ("support_requests", "company", "TEXT NOT NULL DEFAULT ''"),
    ("support_requests", "conversation_id", "TEXT"),
    ("support_request_messages", "company", "TEXT"),
    ("support_request_messages", "bot_state", "TEXT"),
    ("support_request_messages", "bot_at", "REAL"),
    ("support_request_messages", "author_id", "TEXT"),
    ("support_request_messages", "reply_id", "TEXT"),
    ("support_request_messages", "conversation_id", "TEXT"),  # user messages: the conversation as typed with THAT message
    ("support_request_messages", "bot_backlog", "INTEGER"),  # 1: sent (or to be sent) by a flush of `hold` rows (`_flush_hold`)
    # Redelivery of bot-bound events (user messages AND reply echoes, https://abt.nz/it-support/en/docs/notifications/ "Delivery state and restarts"). Old rows keep all NULL:
    # NULL delivery id = never attempted (one is made at the first attempt and then kept for every resend).
    ("support_request_messages", "bot_delivery_id", "TEXT"),  # the X-It-Support-Delivery / delivery_id of every attempt of this event
    ("support_request_messages", "bot_first_at", "REAL"),  # the first attempt (the 24 h horizon counts from it)
    ("support_request_messages", "bot_next_at", "REAL"),  # `retrying`: when the next attempt is due
    ("support_request_messages", "bot_attempts", "INTEGER"),  # attempts that have returned since the event was (re)queued
    ("support_request_messages", "bot_meta", "TEXT"),  # reply echoes: JSON {conversation_id, reopened, close} written with the reply, then {delivery, closed}
    # User messages: 1 = accepted in bot mode: stored `queued`, or moved into the bot queue by a flush of `hold` rows (`_flush_hold` sets it,
    # whatever mode the row was written in). Such a message is always sent, also after its request closed, and parked ones come back with bot
    # mode; NULL = written in agents mode and never flushed (`hold`; only open requests are flushed). Old rows: see `_BACKFILL_BOT_ACCEPTED`.
    ("support_request_messages", "bot_accepted", "INTEGER"),
    # 1: the id names the request's PC and Windows account. An earlier release leaves NULL, also when it runs again after a downgrade.
    ("support_request_convs", "names_account", "INTEGER"),
    # JSON {at, version, reason, from, journal_at, open}: the agent's unproven report of a rolled back update (update_report.py). A cleared
    # report keeps {version, journal_at, open: false} only; open: a rollback line is in the journal and no cleared line after it
    ("pcs", "update_report", "TEXT"),
)
# Run once, when `bot_accepted` is added to a database from before it: a user message that was in the bot queue is accepted in bot mode, whether
# it was stored `queued` or flushed there (`bot_backlog`, set by the flush only): it has a delivery state past `hold`, or a delivery id, or the
# flush mark. Old `hold` rows without a delivery id or flush mark stay NULL (agents mode, never flushed).
_BACKFILL_BOT_ACCEPTED = ("UPDATE support_request_messages SET bot_accepted=1 WHERE sender='user' AND "
                          "(bot_state IN ('queued','sending','retrying','sent','failed') OR bot_delivery_id IS NOT NULL OR COALESCE(bot_backlog,0)=1)")
_BOT_INDEXES = (
    "CREATE INDEX IF NOT EXISTS support_requests_conv ON support_requests(conversation_id, updated_at)",
    "CREATE INDEX IF NOT EXISTS support_request_messages_conv ON support_request_messages(conversation_id) WHERE sender='user'",
    "CREATE INDEX IF NOT EXISTS support_request_messages_bot ON support_request_messages(bot_state) WHERE bot_state IN ('hold','queued','sending')",
    "CREATE INDEX IF NOT EXISTS support_request_messages_bot2 ON support_request_messages(request_id, id) "
    "WHERE bot_state IN ('queued','sending','retrying','failed')",
)

# -- pools (schema_version 2). The version lives in meta `schema_version`; a database without it is a pre-pools one (no pool_id anywhere).
SCHEMA_VERSION = 2
POOL_ACTIVE, POOL_SUSPENDED, POOL_CLOSED = "active", "suspended", "closed"
POOL_STATES = (POOL_ACTIVE, POOL_SUSPENDED, POOL_CLOSED)
# Tables whose key changed: rebuilt (copy -> drop -> rename) by the migration; columns an old table has, copied as they are, pool_id = NULL.
_REBUILT = {
    "pcs": ("pc_id", "machine_id", "name", "hostname", "os_json", "pubkey", "daemon_version", "state", "revoked_key_version", "created_at",
            "last_seen", "user_name", "ip"),
    "support_responsibles": ("user_id", "name", "added_at", "added_by"),
    "support_bot_replies": ("reply_id", "conversation_id", "user_id", "text_sha", "request_id", "msg_id", "result_json", "at"),
}
# pool_id NULL stands for "no pool" (the bearer's global list); NULLs are distinct in a UNIQUE index, so these two tables are also keyed on COALESCE.
_POOL_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS support_responsibles_key ON support_responsibles(COALESCE(pool_id,''), user_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS support_bot_replies_key ON support_bot_replies(COALESCE(pool_id,''), reply_id)",
    "CREATE INDEX IF NOT EXISTS pcs_pool ON pcs(pool_id)",
)


class PoolError(Exception):
    """A refusal of a pool operation with a stable ``code`` (unknown_pool, pool_closed, pool_suspended, not_orphan, pool_not_active ...)."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


def _table_ddl(table: str, name: str) -> str:
    """The CREATE TABLE of ``table`` from _SCHEMA, under another name (the rebuilt table is made beside the old one)."""
    m = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \((.*?)\n\);", _SCHEMA, re.S)
    assert m is not None, table
    return f"CREATE TABLE {name} ({m.group(1)}\n)"


def new_pool_id() -> str:
    return "pl_" + base64.b32encode(secrets.token_bytes(10)).decode().rstrip("=").lower()


ANY_POOL: Any = object()  # `pcs(pool_id=ANY_POOL)`: no pool filter (None is a filter: the PCs without a pool)
QUICK_MACHINE_PREFIX = "quick:"
NEW_PC_WINDOW_S = 86400.0  # the window of the limit on new PCs (`enroll_new_per_day`)
ENROLL_LIMIT = "enroll_limit"  # the `error` of an enrolment over that limit
# The new PCs of one install key in the window: (pool_id, key version, window start). `key_version` means something only inside its own key's space.
_NEW_ON_KEY = "pool_id IS ? AND former_agent_id IS NULL AND key_version=? AND created_at>?"

_NAME_BAD = re.compile(r"[^A-Za-z0-9._-]+")


def safe_name(value: str, limit: int = 40) -> str:
    """A hostname as a path component: [A-Za-z0-9._-], no leading dot, never empty."""
    s = _NAME_BAD.sub("_", (value or "").strip()).strip("._")[:limit]
    return s or "pc"


def new_pc_id() -> str:
    return "pc_" + base64.b32encode(secrets.token_bytes(16)).decode().rstrip("=").lower()


def pcid8(pc_id: str) -> str:
    return pc_id[3:11]


def _hash(ticket: str) -> str:
    return hashlib.sha256(ticket.encode("utf-8", "surrogatepass")).hexdigest()  # any str has a digest; one that is no ticket matches none


def is_quick(pc: dict[str, Any] | None) -> bool:
    """A quick-support PC row (one-shot, no service): its machine_id is ``quick:<ticket hash prefix>``, unique per ticket."""
    return bool(pc) and str(pc.get("machine_id") or "").startswith(QUICK_MACHINE_PREFIX)


def quick_id(ticket_hash: str) -> str:
    """Audit handle of a quick ticket: the first 8 hex chars of its hash (never the ticket)."""
    return ticket_hash[:8]


class RemovalChanged(Exception):
    """Store.revoke_many: not every listed PC can be removed any more; none was."""


class Store:
    def __init__(self, path: Path) -> None:
        prepare_sqlite_file(path)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.path = Path(path)
        self.backup_path: Path | None = None
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            upgrade = self._table_exists("pcs") and int(self._meta_or_none("schema_version") or 0) < SCHEMA_VERSION
            if upgrade:
                self.backup_path = self._backup("pre-pools")  # the pcs / responsibles / replies rebuild below changes keys: keep the old file
            self._db.executescript(_SCHEMA)
            have = {r["name"] for r in self._db.execute("PRAGMA table_info(quick_tickets)")}
            for column in _QUICK_MIGRATIONS:
                if column not in have:
                    self._db.execute(f"ALTER TABLE quick_tickets ADD COLUMN {column} TEXT")
            fresh_accepted = "bot_accepted" not in {r["name"] for r in self._db.execute("PRAGMA table_info(support_request_messages)")}
            # One transaction (SQLite DDL is transactional; the connection is in autocommit): an upgrade killed or failed between the ALTER
            # and the backfill leaves no `bot_accepted` column, so the next start runs both again instead of skipping the backfill for good.
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for table, column, decl in _SUPPORT_MIGRATIONS:
                    if column not in {r["name"] for r in self._db.execute(f"PRAGMA table_info({table})")}:
                        self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
                if fresh_accepted:
                    self._db.execute(_BACKFILL_BOT_ACCEPTED)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._migrate_pools()
            # After the pools rebuild, which makes `pcs` anew from _SCHEMA; the index waits for the column, so neither is in _POOL_INDEXES.
            if "key_version" not in self._columns("pcs"):
                self._db.execute("ALTER TABLE pcs ADD COLUMN key_version INTEGER")  # NULL: enrolled before it was recorded
            self._db.execute("CREATE INDEX IF NOT EXISTS pcs_enrolled ON pcs(pool_id, key_version, created_at)")
            for ddl in _BOT_INDEXES:
                self._db.execute(ddl)
            self._migrate_conversations()
            if self._meta("install_key") is None:
                self._set_meta("install_key", secrets.token_hex(32))
                self._set_meta("key_version", "1")
        secure_sqlite_files(path)  # the WAL/shm sidecars exist now

    # -- schema migration
    def _table_exists(self, table: str) -> bool:
        return self._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None

    def _meta_or_none(self, key: str) -> str | None:
        """`_meta` that also works before the meta table exists (a database file that is new)."""
        return self._meta(key) if self._table_exists("meta") else None

    def _backup(self, label: str) -> Path | None:
        """A consistent copy of the open database next to it (sqlite online backup, owner-only), under a name not taken yet. None when
        the database is in memory."""
        if not self.path.name or str(self.path) == ":memory:":
            return None
        n = 0
        while True:
            dest = self.path.with_name(f"{self.path.name}.{label}{'' if n == 0 else '.' + str(n)}.bak")
            if not dest.exists():
                break
            n += 1
        prepare_sqlite_file(dest)
        out = sqlite3.connect(str(dest))
        try:
            self._db.backup(out)
        finally:
            out.close()
        secure_sqlite_files(dest)
        return dest

    def _columns(self, table: str) -> set[str]:
        return {r["name"] for r in self._db.execute(f"PRAGMA table_info({table})")}

    def _migrate_pools(self) -> None:
        """Schema version 2, ONE transaction (SQLite DDL is transactional): a failure leaves the database exactly as it was and raises, a
        repeat is a no-op. Guarded by meta `schema_version`. Rebuilds `pcs` (UNIQUE machine_id -> UNIQUE(pool_id, machine_id)),
        `support_responsibles` (PK (pool_id, user_id)) and `support_bot_replies` (keyed by (pool, reply_id)); every existing row gets
        pool_id NULL (= no pool: the bearer's global view; `migrate_legacy` moves them into a pool). Adds pool_id to the ticket tables."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            if int(self._meta("schema_version") or 0) < SCHEMA_VERSION:
                for table, cols in _REBUILT.items():
                    if "pool_id" in self._columns(table):
                        continue
                    new = table + "_v2"
                    self._db.execute(f"DROP TABLE IF EXISTS {new}")
                    self._db.execute(_table_ddl(table, new))
                    names = ",".join(cols)
                    self._db.execute(f"INSERT INTO {new}({names}) SELECT {names} FROM {table}")
                    self._db.execute(f"DROP TABLE {table}")
                    self._db.execute(f"ALTER TABLE {new} RENAME TO {table}")
                for table in ("installer_tickets", "quick_tickets"):
                    if "pool_id" not in self._columns(table):
                        self._db.execute(f"ALTER TABLE {table} ADD COLUMN pool_id TEXT")
                self._set_meta("schema_version", str(SCHEMA_VERSION))
            if "issuer_agent_id" not in self._columns("quick_tickets"):
                self._db.execute("ALTER TABLE quick_tickets ADD COLUMN issuer_agent_id TEXT NOT NULL DEFAULT ''")
                # a database of a build that had pools but not this column: a pool ticket without a recorded credential was a gateway principal's
                self._db.execute("UPDATE quick_tickets SET issuer_agent_id=(SELECT agent_id FROM pools WHERE pools.pool_id=quick_tickets.pool_id) "
                                 "WHERE pool_id IS NOT NULL AND issuer_token_id IS NULL AND issuer_grant_id IS NULL "
                                 "AND EXISTS (SELECT 1 FROM pools WHERE pools.pool_id=quick_tickets.pool_id)")
            for ddl in _POOL_INDEXES:
                self._db.execute(ddl)
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def _migrate_conversations(self) -> None:
        """Once, in ONE transaction guarded by meta `conversation_owners`: conversation ids of earlier releases named a company and a full name
        only. Record who has each of them, THEN give the messages that were never sent to the bot, and their requests, the id that also names the PC
        and the Windows account. A failure leaves the database as it was and raises; the next start tries again.
        On every start: add owners to the recorded ids, for an earlier release that ran again after a downgrade and stored them for another user."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            if self._meta(_CONVERSATIONS_KEY) is None:
                # 1. rows from before ids were stored: the id they went out with
                for r in self._db.execute("SELECT request_id, company, full_name FROM support_requests WHERE conversation_id IS NULL").fetchall():
                    self._db.execute("UPDATE support_requests SET conversation_id=? WHERE request_id=?",
                                     (old_conversation_id(r["company"] or "", r["full_name"]), r["request_id"]))
                for r in self._db.execute("SELECT m.request_id, m.id, m.company, m.full_name, q.full_name AS rname, q.company AS rcompany FROM support_request_messages m "
                                          "JOIN support_requests q ON q.request_id=m.request_id WHERE m.sender='user' AND m.conversation_id IS NULL").fetchall():
                    company = r["company"] if r["company"] is not None else (r["rcompany"] or "")
                    self._db.execute("UPDATE support_request_messages SET conversation_id=? WHERE request_id=? AND id=?",
                                     (old_conversation_id(company, r["full_name"] or r["rname"]), r["request_id"], r["id"]))
                # 2. the owners of every id there is, before any id changes
                self._db.execute(_RECORD_OWNERS)
                # 3. never attempted: the new id, for the message and then for its request (the id of its latest typing)
                requests: dict[str, sqlite3.Row] = {}
                for r in self._db.execute(_NEVER_ATTEMPTED).fetchall():
                    company = r["company"] if r["company"] is not None else (r["rcompany"] or "")
                    conv = conversation_id(r["pc_id"], r["user_sid"], company, r["full_name"] or r["rname"])
                    self._db.execute("UPDATE support_request_messages SET conversation_id=? WHERE request_id=? AND id=?", (conv, r["request_id"], r["id"]))
                    self._db.execute("INSERT INTO support_request_convs(request_id,conversation_id,last_at,names_account) VALUES(?,?,?,1) "
                                     "ON CONFLICT(request_id,conversation_id) DO UPDATE SET last_at=excluded.last_at", (r["request_id"], conv, r["at"]))
                    requests[r["request_id"]] = r
                for request_id, r in requests.items():
                    conv = conversation_id(r["pc_id"], r["user_sid"], r["rcompany"] or "", r["rname"])
                    self._db.execute("UPDATE support_requests SET conversation_id=? WHERE request_id=?", (conv, request_id))
                    # not always the id of a message above: the latest typing may belong to an attempted one
                    self._db.execute("INSERT OR IGNORE INTO support_request_convs(request_id,conversation_id,last_at,names_account) VALUES(?,?,?,1)",
                                     (request_id, conv, r["at"]))
                self._set_meta(_CONVERSATIONS_KEY, "1")
            # never a new id: an unrecorded one stays refused
            self._db.execute(_RECORD_OWNERS + " AND x.conversation_id IN (SELECT conversation_id FROM support_conversation_owners)")
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    # -- meta / install key
    def _meta(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def _set_meta(self, key: str, value: str) -> None:
        self._db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # -- the request change cursor: one for the bearer's global view, one per pool for a gateway principal (so that a pool never sees the
    # volume or the timing of another pool's support traffic through it)
    def request_cursor(self, pool_id: Any = ANY_POOL) -> int:
        """The change counter of the request queue: the global one (``ANY_POOL``, the bearer's) or one pool's (0 for no pool / a pool that never changed)."""
        key = "request_cursor" if pool_id is ANY_POOL else f"request_cursor:{pool_id or ''}"
        with self._lock:
            return int(self._meta(key) or "0")

    def request_cursor_bump(self, pool_ids: Any = ()) -> None:
        """The queue changed: bump the global counter and the counter of each pool in ``pool_ids`` (None / "" entries have none)."""
        with self._lock:
            for key in ("request_cursor", *(f"request_cursor:{p}" for p in dict.fromkeys(p for p in pool_ids if p))):
                self._set_meta(key, str(int(self._meta(key) or "0") + 1))

    def install_key(self, pool_id: str | None = None) -> str:
        """The install key of a pool, or (``pool_id`` None) the global one of the bearer path."""
        with self._lock:
            if pool_id is not None:
                row = self._db.execute("SELECT install_key FROM pools WHERE pool_id=?", (pool_id,)).fetchone()
                return row["install_key"] if row else ""
            return self._meta("install_key") or ""

    def key_version(self, pool_id: str | None = None) -> int:
        with self._lock:
            if pool_id is not None:
                row = self._db.execute("SELECT key_version FROM pools WHERE pool_id=?", (pool_id,)).fetchone()
                return int(row["key_version"]) if row else 0
            return int(self._meta("key_version") or "1")

    def rotate_key(self, pool_id: str | None = None) -> int:
        with self._lock:
            if pool_id is not None:
                cur = self._db.execute("UPDATE pools SET install_key=?, key_version=key_version+1 WHERE pool_id=? AND state!='closed'",
                                       (secrets.token_hex(32), pool_id))
                if cur.rowcount != 1:
                    raise PoolError("pool_closed" if self._pool_state(pool_id) == POOL_CLOSED else "unknown_pool")
                return self.key_version(pool_id)
            self._set_meta("install_key", secrets.token_hex(32))
            ver = int(self._meta("key_version") or "1") + 1
            self._set_meta("key_version", str(ver))
            return ver

    def next_msi_version(self, major: int, minor: int) -> str:
        """ProductVersion `a.b.c` for the next MSI build of this server, strictly greater than every earlier one.

        a.b come from the release (never lower than an earlier build's); c is a per-server counter kept here, so a key
        rotation or a second build on the same day still gets a new version (MajorUpgrade does not match an equal one).
        Raises ValueError when the 16-bit build field is used up."""
        major, minor = max(0, min(int(major), 255)), max(0, min(int(minor), 255))
        with self._lock:
            prev = (self._meta("msi_ab") or "0.0").split(".")
            major, minor = max((major, minor), (int(prev[0]), int(prev[1])))
            n = int(self._meta("msi_build") or "0") + 1
            if n > 65535:
                raise ValueError("the MSI build counter is exhausted (65535 builds of this server)")
            self._set_meta("msi_ab", f"{major}.{minor}")
            self._set_meta("msi_build", str(n))
            return f"{major}.{minor}.{n}"

    def key_ok(self, candidate: str) -> bool:
        """The global (bearer-path) install key."""
        return isinstance(candidate, str) and hmac.compare_digest(candidate.encode(), self.install_key().encode())

    def resolve_key(self, candidate: Any, *, allow_global: bool = True) -> tuple[str, dict[str, Any] | None]:
        """What an install key selects at enroll: ``("pool", row)`` (an active pool), ``("suspended", row)``, ``("global", None)`` (the
        global key, only when ``allow_global``) or ``("bad", None)`` (unknown, a closed pool's key, not a string). Every key is compared,
        in constant time and without stopping at the first match, so the time says nothing about which one matched."""
        if not isinstance(candidate, str) or not candidate:
            return "bad", None
        cand = candidate.encode("utf-8", "surrogatepass")  # any str encodes; one that is no key matches none
        found: dict[str, Any] | None = None
        with self._lock:
            for row in self._db.execute("SELECT * FROM pools WHERE state!='closed' ORDER BY pool_id").fetchall():
                if hmac.compare_digest(cand, str(row["install_key"]).encode()) and found is None:
                    found = dict(row)
            global_ok = hmac.compare_digest(cand, self.install_key().encode())
        if found is not None:
            return ("pool" if found["state"] == POOL_ACTIVE else "suspended"), found
        if global_ok and allow_global:
            return "global", None
        return "bad", None

    # -- PCs
    def enroll(self, *, machine_id: str, hostname: str, os_info: dict, pubkey: str, version: str, ip: str, pool_id: str | None = None,
               new_per_day: int = 0) -> tuple[str, str | None]:
        """Create or re-enroll a PC in ``pool_id`` (None: the global key, a PC without a pool). Returns (pc_id, error). A revoked PC
        re-enrolls only after the pool's install key was rotated; an active PC re-enrolls only with the SAME device key (else error
        ``pc_exists``). Only a row of THIS pool is ever matched: the same machine under another pool's key is a new row (the old one just
        goes offline), and an orphan (a closed pool's PC) is nobody's row for the global key.

        A new PC, and a revoked one that comes back, count toward ``new_per_day`` (0: no limit) of the key: over it the error is
        ``enroll_limit`` and nothing is written (pc_id is "" for a PC without a row). Both get the time and the key version of this enrolment."""
        now = time.time()
        with self._lock:
            if pool_id is None:
                row = self._db.execute("SELECT * FROM pcs WHERE machine_id=? AND pool_id IS NULL AND former_agent_id IS NULL", (machine_id,)).fetchone()
            else:
                row = self._db.execute("SELECT * FROM pcs WHERE machine_id=? AND pool_id=?", (machine_id, pool_id)).fetchone()
            if row is not None:
                if str(row["machine_id"]).startswith(QUICK_MACHINE_PREFIX):
                    return row["pc_id"], "revoked"  # a quick row is one-shot: never re-enrolled through the install-key path
                if row["state"] == "revoked":
                    if (row["revoked_key_version"] or 0) >= self.key_version(pool_id):
                        return row["pc_id"], "revoked"
                    # an operator removed the PC (support_pc_remove) and rotated the install key: a new device key is allowed
                else:
                    # The install key ships in every MSI and machine_id is readable by any local user, so neither proves
                    # that this caller is the PC that owns the row. The same device key is an idempotent re-enroll; a
                    # different one needs the operator to remove the PC first (no pubkey replacement without the old
                    # key's proof).
                    if not hmac.compare_digest(str(row["pubkey"]).encode(), pubkey.encode()):
                        return row["pc_id"], "pc_exists"
            returning = row is not None and row["state"] == "revoked"  # the key was rotated since
            if (row is None or returning) and new_per_day > 0 and self.new_on_key(pool_id, now=now) >= new_per_day:
                return (row["pc_id"] if row is not None else ""), ENROLL_LIMIT
            if row is not None:
                created_at, key_version = (now, self.key_version(pool_id)) if returning else (row["created_at"], row["key_version"])
                self._db.execute(
                    "UPDATE pcs SET pubkey=?, hostname=?, os_json=?, daemon_version=?, state='active', revoked_key_version=NULL, last_seen=?, ip=?, "
                    "created_at=?, key_version=? WHERE pc_id=?",
                    (pubkey, hostname, json.dumps(os_info), version, now, ip, created_at, key_version, row["pc_id"]),
                )
                return row["pc_id"], None
            pc_id = new_pc_id()
            self._db.execute(
                "INSERT INTO pcs(pc_id,machine_id,name,hostname,os_json,pubkey,daemon_version,state,created_at,last_seen,ip,pool_id,key_version) "
                "VALUES(?,?,?,?,?,?,?,'active',?,?,?,?,?)",
                (pc_id, machine_id, safe_name(hostname), hostname, json.dumps(os_info), pubkey, version, now, now, ip, pool_id, self.key_version(pool_id)),
            )
            return pc_id, None

    # -- the limit on new PCs, the order when the relay is full, the notices about both (capacity.py)
    def new_on_key(self, pool_id: str | None, now: float | None = None) -> int:
        """What the limit on new PCs counts: the PCs enrolled in the last 24 h with the current key of the pool (None: the relay-wide
        key), removed ones too."""
        since = (time.time() if now is None else now) - NEW_PC_WINDOW_S
        with self._lock:
            return self._db.execute(f"SELECT COUNT(*) FROM pcs WHERE {_NEW_ON_KEY}", (pool_id, self.key_version(pool_id), since)).fetchone()[0]

    def enroll_retry_after(self, pool_id: str | None, limit: int, now: float | None = None) -> int:
        """Seconds until the key has room for one more new PC, within 60..3600."""
        now = time.time() if now is None else now
        with self._lock:
            n = self.new_on_key(pool_id, now=now)
            row = self._db.execute(f"SELECT created_at FROM pcs WHERE {_NEW_ON_KEY} ORDER BY created_at LIMIT 1 OFFSET ?",
                                   (pool_id, self.key_version(pool_id), now - NEW_PC_WINDOW_S, max(0, n - limit))).fetchone()
        if row is None:
            return 60
        return int(min(3600, max(60, math.ceil(row["created_at"] + NEW_PC_WINDOW_S - now))))

    def new_pcs(self, since: float, *, pool_id: Any = ANY_POOL) -> int:
        """The PCs enrolled after ``since`` that are still there, quick-support ones left out (``pool_id``: see `pcs`)."""
        # GLOB, not LIKE: LIKE ignores case, and only the exact prefix marks a quick-support PC (`is_quick`)
        sql, args = "SELECT COUNT(*) FROM pcs WHERE state='active' AND machine_id NOT GLOB ? AND created_at>?", [QUICK_MACHINE_PREFIX + "*", since]
        if pool_id is not ANY_POOL:
            sql, args = sql + " AND pool_id IS ?", [*args, pool_id]
        with self._lock:
            return self._db.execute(sql, args).fetchone()[0]

    def tunnel_rows(self, pc_ids: Any) -> dict[str, dict[str, Any]]:
        """By pc_id, what decides who keeps a place on the relay: the PC's row and the state and agent id of its pool."""
        with self._lock:
            rows = self._db.execute(
                "SELECT c.pc_id, c.state, c.created_at, c.machine_id, c.pool_id, c.former_agent_id, p.state AS pool_state, p.agent_id AS agent "
                "FROM pcs c LEFT JOIN pools p ON p.pool_id=c.pool_id WHERE c.pc_id IN (SELECT value FROM json_each(?))",
                (json.dumps(list(pc_ids)),)).fetchall()
        return {r["pc_id"]: dict(r) for r in rows}

    def revoked_among(self, pc_ids: Any) -> list[str]:
        with self._lock:
            rows = self._db.execute("SELECT pc_id FROM pcs WHERE state='revoked' AND pc_id IN (SELECT value FROM json_each(?))",
                                    (json.dumps(list(pc_ids)),)).fetchall()
        return [r["pc_id"] for r in rows]

    def notice_state(self, key: str) -> dict[str, Any]:
        """When the notice ``key`` was last made (capacity.py); {} when there is none or it cannot be read."""
        with self._lock:
            raw = self._meta("notice:" + key)
        try:
            state = json.loads(raw or "{}")
        except ValueError:
            return {}
        return state if isinstance(state, dict) else {}

    def notice_mark(self, key: str, state: dict[str, Any]) -> None:
        with self._lock:
            self._set_meta("notice:" + key, json.dumps(state))

    def pc(self, pc_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM pcs WHERE pc_id=?", (pc_id,)).fetchone()
        return dict(row) if row else None

    def pcs(self, include_revoked: bool = False, *, pool_id: Any = ANY_POOL) -> list[dict[str, Any]]:
        """The PCs, by name. ``pool_id`` ANY_POOL (default): every one, the bearer's global view; None: those without a pool; else one pool's."""
        with self._lock:
            if pool_id is ANY_POOL:
                rows = self._db.execute("SELECT * FROM pcs ORDER BY name, pc_id").fetchall()
            else:
                rows = self._db.execute("SELECT * FROM pcs WHERE pool_id IS ? ORDER BY name, pc_id", (pool_id,)).fetchall()
        return [dict(r) for r in rows if include_revoked or r["state"] != "revoked"]

    def find_pcs(self, ref: str, *, pool_id: Any = ANY_POOL) -> list[dict[str, Any]]:
        """pc_id (exact), else the enrolled name without letter case, among non-revoked PCs (of ``pool_id``, see `pcs`).
        The hostname is not matched. Several results: the reference is ambiguous."""
        ref = (ref or "").strip()
        pcs = self.pcs(pool_id=pool_id)
        by_id = [p for p in pcs if p["pc_id"] == ref]
        if by_id:
            return by_id
        return [p for p in pcs if p["name"].casefold() == ref.casefold()]

    def pc_pool_id(self, pc_id: str) -> str | None:
        """The pool a PC is in (None: an orphan, or a PC without a pool, or an unknown PC)."""
        with self._lock:
            row = self._db.execute("SELECT pool_id FROM pcs WHERE pc_id=?", (pc_id,)).fetchone()
        return row["pool_id"] if row else None

    def agent_id_of_active_pool(self, pc_id: str | None) -> str | None:
        """The agent id of the PC's pool when that pool is ACTIVE (a suspended or closed pool, an orphan and an unknown PC: None). What a place
        may be opened on: ``agent_id_of_pc`` only tells a closed pool's PCs from the rest, which is enough for scope but not for a new session."""
        if not pc_id:
            return None
        with self._lock:
            row = self._db.execute("SELECT p.agent_id FROM pcs c JOIN pools p ON p.pool_id=c.pool_id WHERE c.pc_id=? AND p.state=?", (pc_id, POOL_ACTIVE)).fetchone()
        return row["agent_id"] if row else None

    def agent_id_of_pc(self, pc_id: str | None) -> str | None:
        """The agent id of the PC's pool NOW (webhook events are stamped with it at send time); None for an orphan / unknown PC. A closed pool does
        not count: from the moment of the state change its PCs are orphans for scope and stamping, while the close is still ending its sessions."""
        if not pc_id:
            return None
        with self._lock:
            row = self._db.execute("SELECT p.agent_id FROM pcs c JOIN pools p ON p.pool_id=c.pool_id WHERE c.pc_id=? AND p.state<>?", (pc_id, POOL_CLOSED)).fetchone()
        return row["agent_id"] if row else None

    def touch_pc(self, pc_id: str, *, hostname: str | None = None, os_info: dict | None = None, version: str | None = None, user_name: str | None = None,
                 ip: str | None = None) -> None:
        sets, args = ["last_seen=?"], [time.time()]
        if hostname:
            sets.append("hostname=?"); args.append(hostname)
        if os_info is not None:
            sets.append("os_json=?"); args.append(json.dumps(os_info))
        if version is not None:
            sets.append("daemon_version=?"); args.append(version)
        if user_name is not None or hostname:
            sets.append("user_name=?"); args.append(user_name)
        if ip is not None:
            sets.append("ip=?"); args.append(ip)
        where, where_args = "pc_id=?", [pc_id]
        if len(sets) == 1:  # no field, only "seen" (a disconnect): an older time must not overwrite a newer one
            where += " AND (last_seen IS NULL OR last_seen<?)"
            where_args.append(args[0])
        with self._lock:
            self._db.execute(f"UPDATE pcs SET {', '.join(sets)} WHERE {where}", (*args, *where_args))

    def touch_pcs(self, pc_ids: list[str], now: float | None = None) -> None:
        """Mark the active PCs among ``pc_ids`` as seen at ``now``: one statement, so one commit and one disk sync for all of them."""
        if not pc_ids:
            return
        now = time.time() if now is None else now
        with self._lock:
            self._db.execute("UPDATE pcs SET last_seen=? WHERE pc_id IN (SELECT value FROM json_each(?)) AND state='active' "
                             "AND (last_seen IS NULL OR last_seen<?)", (now, json.dumps(pc_ids), now))

    def pcs_for_update_report(self, hostname: str, since: float) -> list[dict[str, Any]]:
        """The active installed (not quick) PCs of this host name seen at or after ``since``, in every pool."""
        with self._lock:
            # GLOB, not LIKE: LIKE ignores case, and only the exact prefix marks a quick-support PC (`is_quick`)
            rows = self._db.execute("SELECT * FROM pcs WHERE state='active' AND hostname=? AND last_seen>=? AND machine_id NOT GLOB ?",
                                    (hostname, since, QUICK_MACHINE_PREFIX + "*")).fetchall()
        return [dict(r) for r in rows]

    def set_update_report(self, pc_id: str, version: str, reason: str) -> bool:
        """Keep the PC's report (one per PC, overwritten). True when a journal line is due: none yet, another version, or JOURNAL_EVERY_S
        over since the last one, also when the report was cleared in between."""
        now = time.time()
        with self._lock:
            row = self._db.execute("SELECT daemon_version, update_report FROM pcs WHERE pc_id=?", (pc_id,)).fetchone()
            if row is None:
                return False
            old = json.loads(row["update_report"]) if row["update_report"] else None
            due = old is None or old["version"] != version or now - old["journal_at"] >= JOURNAL_EVERY_S
            mark = {"at": now, "version": version, "reason": reason, "from": row["daemon_version"],
                    "journal_at": now if due else old["journal_at"], "open": due or old["open"]}
            self._db.execute("UPDATE pcs SET update_report=? WHERE pc_id=?", (json.dumps(mark), pc_id))
        return due

    def clear_update_report(self, pc_id: str, version: str) -> bool:
        """Drop the report when the PC runs another version than at the report; the time of the last journal line stays. True when a
        journal line is due: a report was dropped, and a rollback line was written since the last cleared line."""
        with self._lock:
            row = self._db.execute("SELECT update_report FROM pcs WHERE pc_id=?", (pc_id,)).fetchone()
            mark = json.loads(row["update_report"]) if row and row["update_report"] else None
            if mark is None or "from" not in mark or mark["from"] == version:
                return False
            kept = {"version": mark["version"], "journal_at": mark["journal_at"], "open": False}
            self._db.execute("UPDATE pcs SET update_report=? WHERE pc_id=?", (json.dumps(kept), pc_id))
        return mark["open"]

    def revoke(self, pc_id: str) -> bool:
        """Revoke a PC, stamped with the install-key version of ITS pool (the global one for a PC without a pool)."""
        with self._lock:
            row = self._db.execute("SELECT pool_id FROM pcs WHERE pc_id=?", (pc_id,)).fetchone()
            if row is None:
                return False
            cur = self._db.execute("UPDATE pcs SET state='revoked', revoked_key_version=?, update_report=NULL WHERE pc_id=? AND state!='revoked'",
                                   (self.key_version(row["pool_id"]), pc_id))
            return cur.rowcount > 0

    def removal_rows(self, pool_id: str | None, since: float, until: float, key_version: int | None = None) -> list[dict[str, Any]]:
        """What a bulk removal looks at, newest first: the active PCs of ``pool_id`` (None: those of the relay-wide key, neither in a pool
        nor left over from a closed one) enrolled from ``since`` to ``until``, with the given key version when one is given;
        quick-support ones left out. ``had_session``: any session was ever opened on the PC."""
        sql = ("SELECT pc_id, name, created_at, key_version, (pc_id IN (SELECT pc_id FROM sessions)) AS had_session FROM pcs "
               "WHERE pool_id IS ? AND former_agent_id IS NULL AND state='active' AND machine_id NOT GLOB ? AND created_at>=? AND created_at<=?")
        args: list[Any] = [pool_id, QUICK_MACHINE_PREFIX + "*", since, until]
        if key_version is not None:
            sql, args = sql + " AND key_version=?", [*args, key_version]
        with self._lock:
            return [dict(r) for r in self._db.execute(sql + " ORDER BY created_at DESC, pc_id", args).fetchall()]

    def revoke_many(self, pc_ids: list[str], pool_id: str | None) -> None:
        """Revoke all of ``pc_ids`` (distinct, of ``pool_id`` as in `removal_rows`) in one transaction, stamped like `revoke`.
        Raises RemovalChanged, with nothing revoked, when one of them is not an active PC there."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cur = self._db.execute(
                    "UPDATE pcs SET state='revoked', revoked_key_version=?, update_report=NULL WHERE state='active' AND pool_id IS ? AND former_agent_id IS NULL "
                    "AND pc_id IN (SELECT value FROM json_each(?))", (self.key_version(pool_id), pool_id, json.dumps(pc_ids)))
                if cur.rowcount != len(pc_ids):
                    raise RemovalChanged
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    # -- sessions
    def session_insert(self, s: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO sessions(session_id,pc_id,operator_id,operator_name,mode,kind,purpose,state,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (s["session_id"], s["pc_id"], s["operator_id"], s["operator_name"], s["mode"], s["kind"], s["purpose"], s["state"], s["created_at"]),
            )

    def session_update(self, session_id: str, *, state: str, end_reason: str | None = None) -> None:
        with self._lock:
            if state == "ended":
                self._db.execute("UPDATE sessions SET state='ended', ended_at=?, end_reason=? WHERE session_id=?", (time.time(), end_reason, session_id))
            else:
                self._db.execute("UPDATE sessions SET state=? WHERE session_id=?", (state, session_id))

    def open_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute("SELECT * FROM sessions WHERE state!='ended'").fetchall()]

    # -- session participants (up to MAX_OPERATORS per session)
    def participant_insert(self, session_id: str, p: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO session_participants(session_id,pid,operator_id,operator_name,kind,mode,state,joined_at) VALUES(?,?,?,?,?,?,?,?)",
                (session_id, p["pid"], p["operator_id"], p["operator_name"], p["kind"], p["mode"], p["state"], p["joined_at"]),
            )

    def participant_update(self, session_id: str, pid: str, *, state: str, reason: str | None = None) -> None:
        with self._lock:
            if state == "left":
                self._db.execute("UPDATE session_participants SET state='left', left_at=?, leave_reason=? WHERE session_id=? AND pid=? AND state!='left'",
                                 (time.time(), reason, session_id, pid))
            else:
                self._db.execute("UPDATE session_participants SET state=? WHERE session_id=? AND pid=?", (state, session_id, pid))

    def participants_close(self, session_id: str | None, reason: str) -> None:
        """Mark every open participant row of one session (or of all sessions when None: relay restart) as left."""
        with self._lock:
            if session_id is None:
                self._db.execute("UPDATE session_participants SET state='left', left_at=?, leave_reason=? WHERE state!='left'", (time.time(), reason))
            else:
                self._db.execute("UPDATE session_participants SET state='left', left_at=?, leave_reason=? WHERE session_id=? AND state!='left'",
                                 (time.time(), reason, session_id))

    def session_participants(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute("SELECT * FROM session_participants WHERE session_id=? ORDER BY joined_at", (session_id,)).fetchall()]

    # -- installer tickets (single use, TTL; each belongs to a pool, or to none: the global key)
    def ticket_issue(self, ttl_s: float, pool_id: str | None = None) -> str:
        ticket = secrets.token_urlsafe(24)
        with self._lock:
            self._db.execute("DELETE FROM installer_tickets WHERE expires_at<? OR used_at IS NOT NULL", (time.time(),))
            self._db.execute("INSERT INTO installer_tickets(ticket_hash,expires_at,key_version,pool_id) VALUES(?,?,?,?)",
                             (_hash(ticket), time.time() + ttl_s, self.key_version(pool_id), pool_id))
        return ticket

    def ticket_info(self, ticket: str) -> dict[str, Any] | None:
        """The ticket's row while it is unspent, unexpired, made under the CURRENT key of its pool and (for a pool) the pool is active."""
        with self._lock:
            row = self._db.execute("SELECT * FROM installer_tickets WHERE ticket_hash=?", (_hash(ticket or ""),)).fetchone()
            if not (row and row["used_at"] is None and row["expires_at"] > time.time() and row["key_version"] == self.key_version(row["pool_id"])):
                return None
            if row["pool_id"] is not None and self._pool_state(row["pool_id"]) != POOL_ACTIVE:
                return None
            return dict(row)

    def ticket_valid(self, ticket: str) -> bool:
        return self.ticket_info(ticket) is not None

    def ticket_consume(self, ticket: str) -> bool:
        with self._lock:
            info = self.ticket_info(ticket)
            if info is None:
                return False
            cur = self._db.execute(
                "UPDATE installer_tickets SET used_at=? WHERE ticket_hash=? AND used_at IS NULL AND expires_at>? AND key_version=?",
                (time.time(), _hash(ticket or ""), time.time(), info["key_version"]),
            )
            return cur.rowcount == 1

    # -- quick tickets (one-shot support EXE: download <=N times, spent at enroll)
    def quick_issue(self, *, issuer_id: str, issuer_name: str, kind: str, purpose: str, ttl_s: float,
                    max_pending: int, credential: Any = None, pool_id: str | None = None,
                    issuer_agent_id: str = "") -> tuple[str, str] | None:
        """New quick ticket -> (ticket, quick_id), or None when the issuer already has ``max_pending`` unused unexpired ones.
        ``credential`` (auth.store.Credential) is the static token / OAuth grant that issued the link; its revocation kills the ticket.
        ``issuer_agent_id`` is the issuing principal's agent (a gateway principal), \"\" for a bearer operator: it is recorded, never derived from ``pool_id``
        (migrate-legacy moves a bearer operator's tickets into a pool, and they stay bearer-issued)."""
        now = time.time()
        ticket = secrets.token_urlsafe(24)
        with self._lock:
            self._db.execute("DELETE FROM quick_tickets WHERE expires_at<?", (now - 7 * 86400,))
            n = self._db.execute("SELECT COUNT(*) FROM quick_tickets WHERE issuer_id=? AND pool_id IS ? AND used_at IS NULL AND expires_at>?",
                                 (issuer_id, pool_id, now)).fetchone()[0]  # the issuer is a principal: (user, pool)
            if n >= max_pending:
                return None
            h = _hash(ticket)
            self._db.execute(
                "INSERT INTO quick_tickets(ticket_hash,issuer_id,issuer_name,kind,purpose,created_at,expires_at,"
                "issuer_token_id,issuer_grant_id,issuer_source_token_id,pool_id,issuer_agent_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (h, issuer_id, issuer_name, kind, purpose, now, now + ttl_s, getattr(credential, "token_id", None),
                 getattr(credential, "grant_id", None), getattr(credential, "source_token_id", None), pool_id, issuer_agent_id),
            )
        return ticket, quick_id(h)

    def quick_valid_for_download(self, ticket: str, max_downloads: int) -> dict[str, Any] | None:
        """The ticket's row while it is unspent, unexpired and under the download cap (read only)."""
        with self._lock:
            row = self._db.execute("SELECT * FROM quick_tickets WHERE ticket_hash=?", (_hash(ticket or ""),)).fetchone()
            if row and row["used_at"] is None and row["expires_at"] > time.time() and row["downloads"] < max_downloads and self._pool_usable(row["pool_id"]):
                return dict(row)
        return None

    def quick_count_download(self, ticket: str, max_downloads: int) -> bool:
        """Atomically take one of the ticket's downloads; False when it is spent, expired or at the cap."""
        with self._lock:
            cur = self._db.execute(
                "UPDATE quick_tickets SET downloads=downloads+1 WHERE ticket_hash=? AND used_at IS NULL AND expires_at>? AND downloads<? "
                "AND (pool_id IS NULL OR pool_id IN (SELECT pool_id FROM pools WHERE state='active'))",
                (_hash(ticket or ""), time.time(), max_downloads),
            )
            return cur.rowcount == 1

    def quick_consume(self, ticket: str) -> dict[str, Any] | None:
        """Spend the ticket at enroll (one atomic UPDATE). Returns its row, or None when unknown, spent or expired."""
        h = _hash(ticket or "")
        with self._lock:
            cur = self._db.execute("UPDATE quick_tickets SET used_at=? WHERE ticket_hash=? AND used_at IS NULL AND expires_at>? "
                                   "AND (pool_id IS NULL OR pool_id IN (SELECT pool_id FROM pools WHERE state='active'))", (time.time(), h, time.time()))
            if cur.rowcount != 1:
                return None
            return dict(self._db.execute("SELECT * FROM quick_tickets WHERE ticket_hash=?", (h,)).fetchone())

    def quick_for_pc(self, pc_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM quick_tickets WHERE pc_id=?", (pc_id,)).fetchone()
        return dict(row) if row else None

    def enroll_quick(self, *, ticket_hash: str, hostname: str, os_info: dict, pubkey: str, version: str, ip: str) -> str:
        """Insert the ephemeral PC row of a quick run, in the pool of its ticket. machine_id is unique per ticket, so the row can never be re-enrolled.
        It is on no install key (`key_version` stays NULL), so the limit on new PCs never counts it."""
        now = time.time()
        pc_id = new_pc_id()
        with self._lock:
            trow = self._db.execute("SELECT pool_id FROM quick_tickets WHERE ticket_hash=?", (ticket_hash,)).fetchone()
            self._db.execute(
                "INSERT INTO pcs(pc_id,machine_id,name,hostname,os_json,pubkey,daemon_version,state,created_at,last_seen,ip,pool_id) VALUES(?,?,?,?,?,?,?,'active',?,?,?,?)",
                (pc_id, QUICK_MACHINE_PREFIX + ticket_hash[:32], safe_name("quick-" + hostname), hostname, json.dumps(os_info), pubkey, version, now, now, ip,
                 trow["pool_id"] if trow else None),
            )
            self._db.execute("UPDATE quick_tickets SET pc_id=? WHERE ticket_hash=?", (pc_id, ticket_hash))
        return pc_id

    def quick_active_pcs(self) -> list[dict[str, Any]]:
        # GLOB, not LIKE: LIKE ignores case, and only the exact prefix marks a quick-support PC (`is_quick`)
        with self._lock:
            rows = self._db.execute("SELECT * FROM pcs WHERE machine_id GLOB ? AND state='active'", (QUICK_MACHINE_PREFIX + "*",)).fetchall()
        return [dict(r) for r in rows]

    # -- file links (one-time upload and download tickets, file_links.py)
    def file_link_issue(self, *, direction: str, user_id: str, agent_id: str, credential: Any, name: str, path: str | None,
                        sha256: str | None, ttl_s: float, max_open: int, running: int) -> tuple[str, str] | None:
        """New ticket -> (ticket, link id); None when the unused unexpired links of (user, agent) + ``running`` >= ``max_open``.
        ``credential`` (auth.store.Credential) is what the link is checked against when it is used."""
        now = time.time()
        ticket = secrets.token_urlsafe(24)
        with self._lock:
            self._db.execute("DELETE FROM file_links WHERE expires_at<?", (now - 86400,))
            n = self._db.execute("SELECT COUNT(*) FROM file_links WHERE user_id=? AND agent_id=? AND used_at IS NULL AND expires_at>?",
                                 (user_id, agent_id, now)).fetchone()[0]
            if n + running >= max_open:
                return None
            h = _hash(ticket)
            self._db.execute(
                "INSERT INTO file_links(ticket_hash,direction,user_id,agent_id,name,path,sha256,created_at,expires_at,"
                "token_id,grant_id,source_token_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (h, direction, user_id, agent_id, name, path, sha256, now, now + ttl_s, getattr(credential, "token_id", None),
                 getattr(credential, "grant_id", None), getattr(credential, "source_token_id", None)),
            )
        return ticket, quick_id(h)

    def file_link(self, ticket: str, direction: str) -> dict[str, Any] | None:
        """The row of a link of this direction, also a spent or expired one."""
        with self._lock:
            row = self._db.execute("SELECT * FROM file_links WHERE ticket_hash=? AND direction=?", (_hash(ticket or ""), direction)).fetchone()
        return dict(row) if row else None

    def file_link_spend(self, ticket_hash: str) -> bool:
        """Spend the link (one atomic UPDATE); False when it is spent or expired."""
        now = time.time()
        with self._lock:
            cur = self._db.execute("UPDATE file_links SET used_at=? WHERE ticket_hash=? AND used_at IS NULL AND expires_at>?", (now, ticket_hash, now))
            return cur.rowcount == 1

    # -- pools
    def _pool_state(self, pool_id: str) -> str | None:
        row = self._db.execute("SELECT state FROM pools WHERE pool_id=?", (pool_id,)).fetchone()
        return row["state"] if row else None

    def _pool_usable(self, pool_id: str | None) -> bool:
        """No pool (the global path) or an active one."""
        return pool_id is None or self._pool_state(pool_id) == POOL_ACTIVE

    def scope_pool(self, agent_id: str) -> Any:
        """The ``pool_id`` filter of ``pcs`` / ``find_pcs`` / the request lists for a caller: ANY_POOL for a bearer operator (agent ""), whose view is
        global, else the id of the agent's pool. A gateway principal never matches a PC without a pool, so ``""`` (no pool has that id) when its
        pool does not exist."""
        if not agent_id:
            return ANY_POOL
        pool = self.pool_by_agent(agent_id)
        return pool["pool_id"] if pool else ""

    def pc_in_scope(self, agent_id: str, pc_id: str | None) -> bool:
        """May the caller see the PC: a bearer operator ("" agent) any one, a gateway principal only a PC of its own pool (never an orphan or a
        PC without a pool). The one rule behind every `unknown_pc` / `unknown_session` / `unknown_job` / `unknown_request`."""
        return not agent_id or (bool(pc_id) and self.agent_id_of_pc(pc_id) == agent_id)

    def pc_open_allowed(self, agent_id: str, pc_id: str | None) -> bool:
        """May a NEW place be opened on the PC for the principal: a bearer operator any PC, a gateway principal only a PC of its own ACTIVE pool
        (a suspended pool takes no new session, whoever verified before the suspension)."""
        return not agent_id or (bool(pc_id) and self.agent_id_of_active_pool(pc_id) == agent_id)

    def pool_is_active(self, agent_id: str) -> bool:
        with self._lock:
            row = self._db.execute("SELECT state FROM pools WHERE agent_id=?", (agent_id,)).fetchone()
        return row is not None and row["state"] == POOL_ACTIVE

    # -- principals/end as a state: every later check reads it (places, links, quick tickets and gateway tokens made before it are void)
    PRINCIPAL_END_KEEP_S = 2 * 86400.0  # longer than any link (24 h) or quick ticket lives

    def principal_end_mark(self, user_id: str, agent_id: str | None, at: float | None = None) -> None:
        """Record that the access of ``user_id`` in ``agent_id``'s pool (None: every pool) ended at ``at`` (now)."""
        at = time.time() if at is None else at
        with self._lock:
            self._db.execute("DELETE FROM principal_ends WHERE ended_at<?", (at - self.PRINCIPAL_END_KEEP_S,))
            self._db.execute("INSERT INTO principal_ends(user_id,agent_id,ended_at) VALUES (?,?,?) "
                             "ON CONFLICT(user_id,agent_id) DO UPDATE SET ended_at=MAX(ended_at, excluded.ended_at)", (user_id, agent_id or "", at))

    def principal_ended_since(self, user_id: str, agent_id: str, since: float) -> bool:
        """True when the principal (user, agent) was ended at or after ``since`` (the time its place, link or quick ticket was made)."""
        with self._lock:
            row = self._db.execute("SELECT 1 FROM principal_ends WHERE user_id=? AND ended_at>=? AND (agent_id='' OR agent_id=?)",
                                   (user_id, since, agent_id)).fetchone()
        return row is not None

    def principal_end_refusal(self, user_id: str, agent_id: str, since: float) -> str | None:
        """Why the gateway principal (user, agent) may not be served on what was made at ``since`` (a token's iat, the start of a waiting call):
        "principal_ended", "store_unavailable" when the marks cannot be read (never a pass), else None. A bearer operator (agent "") has no marks."""
        if not agent_id:
            return None
        try:
            return "principal_ended" if self.principal_ended_since(user_id, agent_id, since) else None
        except Exception:  # noqa: BLE001 — whatever failed, the caller refuses
            _LOG.exception("cannot read the principals/end marks")
            return "store_unavailable"

    def pool_refusal(self, agent_id: str) -> str | None:
        """Why the pool of ``agent_id`` may not be served now: "pool_suspended", "pool_closed", "pool_unavailable" when there is no pool row,
        "store_unavailable" when the row cannot be read (never a pass), else None. A bearer operator (agent "") has no pool."""
        if not agent_id:
            return None
        try:
            row = self.pool_by_agent(agent_id)
        except Exception:  # noqa: BLE001 — whatever failed, the caller refuses
            _LOG.exception("cannot read the pool state")
            return "store_unavailable"
        if row is None:
            return "pool_unavailable"
        return {POOL_ACTIVE: None, POOL_SUSPENDED: "pool_suspended", POOL_CLOSED: "pool_closed"}[row["state"]]

    def quick_issuer_agent(self, quick_row: dict[str, Any]) -> str:
        """The agent of the principal that issued a quick ticket, as recorded at issue time ("" for a bearer-issued one, whatever pool the ticket
        sits in now: migrate-legacy moves bearer tickets into a pool without changing who issued them)."""
        return quick_row.get("issuer_agent_id") or ""

    def pool_by_agent(self, agent_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM pools WHERE agent_id=?", (agent_id,)).fetchone()
        return dict(row) if row else None

    def pool_by_id(self, pool_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM pools WHERE pool_id=?", (pool_id,)).fetchone()
        return dict(row) if row else None

    def pools(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute("SELECT * FROM pools ORDER BY agent_id").fetchall()]

    def pool_pcs(self, pool_id: str, include_revoked: bool = False) -> list[dict[str, Any]]:
        return self.pcs(include_revoked, pool_id=pool_id)

    def _pool_insert(self, agent_id: str, now: float) -> dict[str, Any]:
        pool_id = new_pool_id()
        self._db.execute("INSERT INTO pools(pool_id,agent_id,state,state_reason,state_since,install_key,key_version,created_at) VALUES(?,?,?,?,?,?,1,?)",
                         (pool_id, agent_id, POOL_ACTIVE, None, now, secrets.token_hex(32), now))
        return dict(self._db.execute("SELECT * FROM pools WHERE pool_id=?", (pool_id,)).fetchone())

    def pool_ensure(self, agent_id: str) -> tuple[dict[str, Any], bool]:
        """The pool of ``agent_id``, created ACTIVE when there is none: ``(row, created)``. A closed agent id comes back closed (a tombstone,
        never re-created): the caller refuses it."""
        with self._lock:
            row = self.pool_by_agent(agent_id)
            if row is not None:
                return row, False
            return self._pool_insert(agent_id, time.time()), True

    def pool_for_call(self, agent_id: str) -> tuple[dict[str, Any], bool]:
        """The pool a verified ``tools/call`` of ``agent_id`` acts in ``(row, created)``: created ACTIVE on the first call of an agent id
        without one (the gateway already checked that the agent exists and may be used). ``PoolError("pool_closed")`` for a tombstone,
        ``PoolError("pool_suspended")`` for a suspended pool."""
        row, created = self.pool_ensure(agent_id)
        if row["state"] == POOL_CLOSED:
            raise PoolError("pool_closed", "this agent's support pool was closed")
        if row["state"] == POOL_SUSPENDED:
            raise PoolError("pool_suspended", "this agent's support pool is suspended")
        return row, created

    def pool_set_state(self, agent_id: str, state: str, reason: str | None = None) -> tuple[dict[str, Any], bool]:
        """Move a pool to suspended / active (resume) / closed: ``(row, changed)``. closed is final (``PoolError("pool_closed")`` on any
        later change); closing also revokes the install key, voids the pool's unspent installer and quick tickets and drops its
        responsibles, in the same transaction. The PCs are NOT touched here (`pool_orphan_pcs`: the caller ends the sessions first)."""
        assert state in POOL_STATES
        now = time.time()
        with self._lock:
            row = self.pool_by_agent(agent_id)
            if row is None:
                raise PoolError("unknown_pool", "no such pool")
            if row["state"] == POOL_CLOSED:
                raise PoolError("pool_closed", "this agent's support pool was closed")
            if row["state"] == state:
                return row, False
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("UPDATE pools SET state=?, state_reason=?, state_since=? WHERE pool_id=?", (state, reason, now, row["pool_id"]))
                if state == POOL_CLOSED:
                    self._db.execute("UPDATE pools SET install_key='' WHERE pool_id=?", (row["pool_id"],))  # the key is revoked: nothing can match it
                    self._db.execute("DELETE FROM installer_tickets WHERE pool_id=?", (row["pool_id"],))
                    self._db.execute("DELETE FROM support_responsibles WHERE pool_id=?", (row["pool_id"],))
                if state != POOL_ACTIVE:
                    self._db.execute("UPDATE quick_tickets SET expires_at=? WHERE pool_id=? AND used_at IS NULL AND expires_at>?", (now, row["pool_id"], now))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            return self.pool_by_agent(agent_id) or row, True

    def pool_orphan_pcs(self, pool_id: str | None = None) -> list[dict[str, Any]]:
        """Every PC of ``pool_id`` (a closed one; all closed pools when None) becomes an orphan: pool_id NULL, the agent id kept as
        ``former_agent_id`` (journal and recordings stay with the PC). Idempotent. Returns the PCs that moved (their rows before the move)."""
        with self._lock:
            sql = "SELECT c.*, p.agent_id AS agent FROM pcs c JOIN pools p ON p.pool_id=c.pool_id WHERE p.state='closed'"
            args: tuple[Any, ...] = ()
            if pool_id is not None:
                sql, args = sql + " AND c.pool_id=?", (pool_id,)
            rows = [dict(r) for r in self._db.execute(sql, args).fetchall()]
            for r in rows:
                self._db.execute("UPDATE pcs SET pool_id=NULL, former_agent_id=? WHERE pc_id=?", (r["agent"], r["pc_id"]))
            return rows

    def orphans(self) -> list[dict[str, Any]]:
        """The PCs without a pool (a closed pool's PCs, and PCs of before the pools that `migrate_legacy` has not moved)."""
        return self.pcs(True, pool_id=None)

    def pool_assign(self, pc_id: str, agent_id: str) -> dict[str, Any]:
        """An orphan joins an ACTIVE pool; its history follows. A revoked orphan keeps its revoked state, re-stamped against THE NEW
        pool's key version (it re-enrolls only after that pool rotated its key). Returns ``{pc, pool}``."""
        with self._lock:
            pc = self.pc(pc_id)
            if pc is None:
                raise PoolError("unknown_pc", "no such PC")
            if pc["pool_id"] is not None:
                raise PoolError("not_orphan", "the PC is in a pool already")
            pool = self.pool_by_agent(agent_id)
            if pool is None:
                raise PoolError("unknown_pool", "no such pool")
            if pool["state"] != POOL_ACTIVE:
                raise PoolError("pool_not_active", f"the pool is {pool['state']}")
            if self._db.execute("SELECT 1 FROM pcs WHERE pool_id=? AND machine_id=?", (pool["pool_id"], pc["machine_id"])).fetchone():
                raise PoolError("machine_exists", "the pool has a PC of this machine already")
            # key_version is emptied: it was counted in another key's space, and a moved PC is not a new PC of this pool's key
            self._db.execute("UPDATE pcs SET pool_id=?, former_agent_id=NULL, key_version=NULL, "
                             "revoked_key_version=CASE WHEN state='revoked' THEN ? ELSE revoked_key_version END WHERE pc_id=?",
                             (pool["pool_id"], pool["key_version"], pc_id))
            return {"pc": self.pc(pc_id), "pool": pool, "former_agent_id": pc["former_agent_id"]}

    def legacy_result(self) -> dict[str, Any] | None:
        with self._lock:
            raw = self._meta("legacy_migrated")
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return {"migrated": True}

    def migrate_legacy(self, agent_id: str, dry_run: bool) -> tuple[dict[str, Any], bool]:
        """One time: everything of before the pools (the PCs without a pool, revoked ones too, the global install key with its key
        version, the open installer and quick tickets, the global responsibles; the bot reply records are copied; the requests follow their PCs) goes into the
        pool of ``agent_id`` (created active when there is none), in one transaction. ``dry_run`` returns the plan and changes nothing. A repeat returns
        the stored result (``(result, False)``). Refused: ``pools_hold_pcs`` when any pool holds PCs, ``pool_closed`` / ``pool_not_active``.
        The global key is replaced by a new one afterwards (the old one is the pool's now), so the bearer path keeps a key of its own."""
        with self._lock:
            done = self.legacy_result()
            if done is not None:
                return done, False
            if self._db.execute("SELECT 1 FROM pcs WHERE pool_id IS NOT NULL LIMIT 1").fetchone():
                raise PoolError("pools_hold_pcs", "a pool already holds PCs")
            pool = self.pool_by_agent(agent_id)
            if pool is not None and pool["state"] != POOL_ACTIVE:
                raise PoolError("pool_closed" if pool["state"] == POOL_CLOSED else "pool_not_active", f"the pool is {pool['state']}")
            legacy = [dict(r) for r in self._db.execute("SELECT * FROM pcs WHERE pool_id IS NULL AND former_agent_id IS NULL ORDER BY name, pc_id").fetchall()]
            now = time.time()
            plan = {
                "agent_id": agent_id, "pcs": len(legacy), "pc_names": [r["name"] for r in legacy], "revoked_pcs": sum(1 for r in legacy if r["state"] == "revoked"),
                "key_version": self.key_version(),
                "installer_tickets": self._db.execute("SELECT COUNT(*) FROM installer_tickets WHERE pool_id IS NULL AND used_at IS NULL AND expires_at>?", (now,)).fetchone()[0],
                "quick_tickets": self._db.execute("SELECT COUNT(*) FROM quick_tickets WHERE pool_id IS NULL AND used_at IS NULL AND expires_at>?", (now,)).fetchone()[0],
                "responsibles": self._db.execute("SELECT COUNT(*) FROM support_responsibles WHERE pool_id IS NULL").fetchone()[0],
                "open_requests": self._db.execute("SELECT COUNT(*) FROM support_requests r JOIN pcs c ON c.pc_id=r.pc_id WHERE r.state='open' AND c.pool_id IS NULL "
                                                  "AND c.former_agent_id IS NULL").fetchone()[0],
                "pool_exists": pool is not None,
            }
            if dry_run:
                return {**plan, "dry_run": True}, False
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if pool is None:
                    pool = self._pool_insert(agent_id, now)
                pid = pool["pool_id"]
                self._db.execute("UPDATE pools SET install_key=?, key_version=? WHERE pool_id=?", (self.install_key(), self.key_version(), pid))
                # pcs.key_version stays: the pool takes the global key over WITH its version
                self._db.execute("UPDATE pcs SET pool_id=? WHERE pool_id IS NULL AND former_agent_id IS NULL", (pid,))
                self._db.execute("UPDATE installer_tickets SET pool_id=? WHERE pool_id IS NULL AND used_at IS NULL", (pid,))
                self._db.execute("UPDATE quick_tickets SET pool_id=? WHERE pool_id IS NULL", (pid,))
                self._db.execute("UPDATE support_responsibles SET pool_id=? WHERE pool_id IS NULL", (pid,))
                # COPIED, not moved: the bearer bot (still valid in bearer,gateway) may retry a reply_id it sent before the migration, and that lookup
                # keeps using the pool-less key space (a moved record would be gone and the reply delivered to the PC user twice)
                self._db.execute("INSERT OR IGNORE INTO support_bot_replies(pool_id,reply_id,conversation_id,user_id,text_sha,request_id,msg_id,result_json,at) "
                                 "SELECT ?,reply_id,conversation_id,user_id,text_sha,request_id,msg_id,result_json,at FROM support_bot_replies WHERE pool_id IS NULL", (pid,))
                self._set_meta("install_key", secrets.token_hex(32))  # the old key is the pool's now
                self._set_meta("key_version", str(self.key_version() + 1))
                result = {**plan, "dry_run": False, "migrated": True, "at": now}
                self._set_meta("legacy_migrated", json.dumps(result))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            return result, True

    def quick_void(self, *, issuer_id: str | None = None, pool_id: str | None = None, any_pool: bool = False) -> int:
        """Void the unspent quick tickets (expire them now) of ``issuer_id`` in ``pool_id`` (``any_pool``: in every pool, none-pool ones not
        included). Returns how many."""
        now = time.time()
        sql, args = "UPDATE quick_tickets SET expires_at=? WHERE used_at IS NULL AND expires_at>?", [now, now]
        if issuer_id is not None:
            sql, args = sql + " AND issuer_id=?", [*args, issuer_id]
        if any_pool:
            sql += " AND pool_id IS NOT NULL"
        else:
            sql, args = sql + " AND pool_id IS ?", [*args, pool_id]
        with self._lock:
            return self._db.execute(sql, args).rowcount

    def close(self) -> None:
        with self._lock:
            self._db.close()
