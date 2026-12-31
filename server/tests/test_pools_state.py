# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Pools in the state database (state.py): the migration from a REAL database of the pin b4b69d4 (fixtures/state_b4b69d4.sql, made by that commit's
Store, with revoked and quick rows), its atomicity and idempotence, the backup copy, and the store behind enroll / tickets / orphans / assign /
migrate-legacy. No server: the HTTP side is test_pools_admin.py."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from it_support import state as state_mod
from it_support.state import ANY_POOL, PoolError, Store

FIXTURE = Path(__file__).parent / "fixtures" / "state_b4b69d4.sql"
PK1, PK2 = "A" * 43 + "=", "B" * 43 + "="
OLD_KEY, OLD_VERSION = "834e7973ffa1a3916c3136ee8e2821daa414d491ed1c57d583891b532fa14732", 2


def old_db(path: Path) -> Path:
    """The database file as the pin left it."""
    con = sqlite3.connect(path)
    con.executescript(FIXTURE.read_text(encoding="utf-8"))
    con.close()
    return path


def names(store: Store, **kw) -> dict[str, dict]:
    return {p["name"]: p for p in store.pcs(True, **kw)}


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "s.sqlite3")
    yield s
    s.close()


def enroll(s: Store, mid: str, host: str = "H", pk: str = PK1, pool_id=None):
    return s.enroll(machine_id=mid, hostname=host, os_info={}, pubkey=pk, version="1", ip="1.1.1.1", pool_id=pool_id)


# ------------------------------------------------------------------ migration from the pin
def test_the_fixture_is_the_old_schema(tmp_path):
    con = sqlite3.connect(old_db(tmp_path / "o.sqlite3"))
    cols = {r[1] for r in con.execute("PRAGMA table_info(pcs)")}
    assert "pool_id" not in cols and con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() is None
    assert con.execute("SELECT COUNT(*) FROM pcs").fetchone()[0] == 4


def test_migration_keeps_every_row_and_gives_them_no_pool(tmp_path):
    s = Store(old_db(tmp_path / "o.sqlite3"))
    pcs = names(s)
    assert set(pcs) == {"PC-ALPHA", "PC-BRAVO", "PC-CHARLIE", "quick-QUICKHOST"}
    assert all(p["pool_id"] is None and p["former_agent_id"] is None for p in pcs.values())
    assert pcs["PC-CHARLIE"]["state"] == "revoked" and pcs["PC-CHARLIE"]["revoked_key_version"] == OLD_VERSION
    assert pcs["PC-ALPHA"]["os_json"] == '{"os": "win"}' and pcs["PC-ALPHA"]["machine_id"] == "M-A"
    assert pcs["quick-QUICKHOST"]["machine_id"].startswith("quick:")
    # the global key and its version are untouched
    assert s.install_key() == OLD_KEY and s.key_version() == OLD_VERSION and s.key_ok(OLD_KEY)
    assert s._meta("schema_version") == "2"
    s.close()


def test_migration_moves_the_other_tables_without_loss(tmp_path):
    s = Store(old_db(tmp_path / "o.sqlite3"))
    assert [r["user_id"] for r in s._db.execute("SELECT user_id FROM support_responsibles ORDER BY user_id")] == ["tg:1", "tg:2"]
    assert all(r["pool_id"] is None for r in s._db.execute("SELECT pool_id FROM support_responsibles"))
    rep = s._db.execute("SELECT * FROM support_bot_replies").fetchall()
    assert [(r["reply_id"], r["pool_id"]) for r in rep] == [("rep-1", None)]
    assert s._db.execute("SELECT COUNT(*) FROM installer_tickets WHERE pool_id IS NULL").fetchone()[0] == 1
    assert s._db.execute("SELECT COUNT(*) FROM quick_tickets WHERE pool_id IS NULL").fetchone()[0] == 2
    assert s._db.execute("SELECT COUNT(*) FROM support_requests").fetchone()[0] == 1
    s.close()


def test_migration_makes_a_file_copy_first_and_it_is_the_old_database(tmp_path):
    path = old_db(tmp_path / "o.sqlite3")
    s = Store(path)
    bak = s.backup_path
    assert bak is not None and bak.exists() and bak.parent == path.parent and bak.name.startswith("o.sqlite3.pre-pools")
    assert oct(bak.stat().st_mode & 0o777) == "0o600"
    con = sqlite3.connect(bak)
    assert "pool_id" not in {r[1] for r in con.execute("PRAGMA table_info(pcs)")} and con.execute("SELECT COUNT(*) FROM pcs").fetchone()[0] == 4
    con.close()
    s.close()


def test_migration_is_idempotent_and_a_reopen_makes_no_second_copy(tmp_path):
    path = old_db(tmp_path / "o.sqlite3")
    Store(path).close()
    before = sorted(p.name for p in tmp_path.glob("*.bak"))
    assert len(before) == 1
    s = Store(path)
    assert s.backup_path is None and sorted(p.name for p in tmp_path.glob("*.bak")) == before
    assert len(s.pcs(True)) == 4 and s._meta("schema_version") == "2"
    s.close()


def test_a_fresh_database_gets_the_new_schema_and_no_copy(tmp_path):
    s = Store(tmp_path / "n.sqlite3")
    assert s.backup_path is None and s._meta("schema_version") == "2" and not list(tmp_path.glob("*.bak"))
    assert {"pool_id", "former_agent_id", "key_version"} <= s._columns("pcs")
    s.close()


def has_enrolment_index(path: Path) -> bool:
    con = sqlite3.connect(path)
    found = con.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='pcs_enrolled'").fetchone() is not None
    con.close()
    return found


def test_migration_from_before_the_pools_adds_the_key_version_column_empty(tmp_path):
    path = old_db(tmp_path / "o.sqlite3")
    s = Store(path)
    assert "key_version" in s._columns("pcs")
    assert [p["key_version"] for p in s.pcs(True)] == [None] * 4
    assert s.new_on_key(None) == 0
    s.close()
    assert has_enrolment_index(path)
    s = Store(path)
    assert len(s.pcs(True)) == 4
    s.close()


def test_a_version_2_database_without_the_key_version_column_gets_it(tmp_path):
    path = tmp_path / "v2.sqlite3"
    s = Store(path)
    a, _ = s.pool_ensure("a")
    first, _ = enroll(s, "M1")
    second, _ = enroll(s, "M2", pool_id=a["pool_id"])
    s.close()
    con = sqlite3.connect(path)
    con.execute("DROP INDEX pcs_enrolled")
    con.execute("ALTER TABLE pcs DROP COLUMN key_version")
    con.commit()
    assert "key_version" not in {r[1] for r in con.execute("PRAGMA table_info(pcs)")}
    con.close()
    s = Store(path)
    assert s.backup_path is None and not list(tmp_path.glob("*.bak"))
    assert {p["pc_id"]: p["key_version"] for p in s.pcs(True)} == {first: None, second: None}
    third, _ = enroll(s, "M3")
    s.close()
    assert has_enrolment_index(path)
    s = Store(path)
    assert s.pc(third)["key_version"] == 1 and len(s.pcs(True)) == 3
    s.close()


def test_a_failed_migration_changes_nothing_and_the_next_start_retries(tmp_path, monkeypatch):
    path = old_db(tmp_path / "o.sqlite3")
    monkeypatch.setattr(state_mod, "_POOL_INDEXES", state_mod._POOL_INDEXES + ("CREATE UNIQUE INDEX broken ON no_such_table(x)",))
    with pytest.raises(sqlite3.Error):
        Store(path)
    con = sqlite3.connect(path)
    assert "pool_id" not in {r[1] for r in con.execute("PRAGMA table_info(pcs)")}  # rolled back, whole: not half rebuilt
    assert con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() is None
    assert con.execute("SELECT COUNT(*) FROM pcs").fetchone()[0] == 4
    assert not {r[0] for r in con.execute("SELECT name FROM sqlite_master")} & {"pcs_v2", "pools_v2"}
    con.close()
    monkeypatch.undo()
    s = Store(path)  # the fixed build starts on the same file
    assert len(s.pcs(True)) == 4 and s._meta("schema_version") == "2"
    s.close()


def test_the_old_unique_machine_id_is_gone_and_the_pair_is_unique(tmp_path):
    s = Store(old_db(tmp_path / "o.sqlite3"))
    a, _ = s.pool_ensure("agent-a")
    b, _ = s.pool_ensure("agent-b")
    assert enroll(s, "M-A", pool_id=a["pool_id"])[1] is None  # the pre-pools row of M-A has no pool: no clash
    assert enroll(s, "M-A", pool_id=b["pool_id"])[1] is None  # the same machine in another pool: a new row
    rows = [p for p in s.pcs(True) if p["machine_id"] == "M-A"]
    assert len(rows) == 3 and len({p["pool_id"] for p in rows}) == 3
    with pytest.raises(sqlite3.IntegrityError):
        s._db.execute("INSERT INTO pcs(pc_id,machine_id,name,hostname,pubkey,created_at,pool_id) VALUES('x','M-A','n','h','k',0,?)", (a["pool_id"],))
    s.close()


def test_responsibles_and_replies_are_unique_per_pool_including_no_pool(tmp_path):
    s = Store(old_db(tmp_path / "o.sqlite3"))
    with pytest.raises(sqlite3.IntegrityError):  # NULL pool twice: still one row (a NULL is distinct in a plain PK)
        s._db.execute("INSERT INTO support_responsibles(pool_id,user_id,added_at,added_by) VALUES(NULL,'tg:1',0,'x')")
    p, _ = s.pool_ensure("agent-a")
    s._db.execute("INSERT INTO support_responsibles(pool_id,user_id,added_at,added_by) VALUES(?,'tg:1',0,'x')", (p["pool_id"],))  # another pool: fine
    with pytest.raises(sqlite3.IntegrityError):
        s._db.execute("INSERT INTO support_bot_replies(pool_id,reply_id,conversation_id,user_id,text_sha,request_id,msg_id,result_json,at) "
                      "VALUES(NULL,'rep-1','c','u','s','r',1,'{}',0)")
    s._db.execute("INSERT INTO support_bot_replies(pool_id,reply_id,conversation_id,user_id,text_sha,request_id,msg_id,result_json,at) "
                  "VALUES(?,'rep-1','c','u','s','r',1,'{}',0)", (p["pool_id"],))
    s.close()


# ------------------------------------------------------------------ pools, keys, enroll
def test_pool_creation_is_implicit_once_and_a_closed_agent_is_a_tombstone(store):
    p, created = store.pool_for_call("agent-1")
    assert created and p["state"] == "active" and len(p["install_key"]) == 64 and p["key_version"] == 1
    again, created2 = store.pool_for_call("agent-1")
    assert not created2 and again["pool_id"] == p["pool_id"]
    store.pool_set_state("agent-1", "closed", "gone")
    with pytest.raises(PoolError) as e:
        store.pool_for_call("agent-1")
    assert e.value.code == "pool_closed"
    assert store.pool_ensure("agent-1")[1] is False and len(store.pools()) == 1  # never re-created


def test_a_suspended_pool_is_refused_by_the_call_path(store):
    store.pool_ensure("a")
    store.pool_set_state("a", "suspended", "abuse")
    with pytest.raises(PoolError) as e:
        store.pool_for_call("a")
    assert e.value.code == "pool_suspended"
    store.pool_set_state("a", "active")
    assert store.pool_for_call("a")[0]["state"] == "active"


def test_pool_refusal_names_why_an_agents_pool_is_not_served(store):
    assert store.pool_refusal("") is None  # a bearer operator has no pool
    assert store.pool_refusal("a") == "pool_unavailable" and store.pool_by_agent("a") is None  # asking creates nothing
    store.pool_ensure("a")
    assert store.pool_refusal("a") is None
    store.pool_set_state("a", "suspended", "r")
    assert store.pool_refusal("a") == "pool_suspended"
    store.pool_set_state("a", "active")
    assert store.pool_refusal("a") is None
    store.pool_set_state("a", "closed", "r")
    assert store.pool_refusal("a") == "pool_closed"


def test_pool_refusal_of_an_unreadable_state_is_never_a_pass(store, monkeypatch, caplog):
    store.pool_ensure("a")

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store, "pool_by_agent", broken)
    assert store.pool_refusal("a") == "store_unavailable"
    assert any(r.levelname == "ERROR" for r in caplog.records)
    assert store.pool_refusal("") is None


def test_state_changes_are_final_for_closed_and_idempotent_otherwise(store):
    store.pool_ensure("a")
    assert store.pool_set_state("a", "suspended", "r")[1] is True and store.pool_set_state("a", "suspended", "r")[1] is False
    assert store.pool_set_state("a", "active")[1] is True
    store.pool_set_state("a", "closed", "done")
    for st in ("active", "suspended", "closed"):
        with pytest.raises(PoolError) as e:
            store.pool_set_state("a", st)
        assert e.value.code == "pool_closed"
    with pytest.raises(PoolError) as e:
        store.pool_set_state("nope", "closed")
    assert e.value.code == "unknown_pool"


def test_the_key_selects_the_pool(store):
    a, _ = store.pool_ensure("a")
    b, _ = store.pool_ensure("b")
    assert store.resolve_key(a["install_key"]) == ("pool", a)
    assert store.resolve_key(b["install_key"])[1]["agent_id"] == "b"
    assert store.resolve_key(store.install_key()) == ("global", None)
    assert store.resolve_key(store.install_key(), allow_global=False) == ("bad", None)  # gateway-only: the global key enrolls nothing
    for junk in ("", "x" * 64, None, 5, a["install_key"][:-1]):
        assert store.resolve_key(junk)[0] == "bad"
    store.pool_set_state("a", "suspended", "r")
    assert store.resolve_key(a["install_key"])[0] == "suspended"
    store.pool_set_state("b", "closed", "r")
    assert store.resolve_key(b["install_key"]) == ("bad", None)  # a closed pool's key is revoked
    assert store.pool_by_agent("b")["install_key"] == ""


def test_enroll_is_per_pool_and_never_touches_another_pools_row(store):
    a, _ = store.pool_ensure("a")
    b, _ = store.pool_ensure("b")
    pa, err = enroll(store, "M1", "HOST", PK1, a["pool_id"])
    assert err is None
    row_a = store.pc(pa)
    pb, err = enroll(store, "M1", "HOST", PK2, b["pool_id"])  # another pool, another device key: a NEW row, not pc_exists
    assert err is None and pb != pa
    assert store.pc(pa) == row_a  # the first row is exactly as it was
    assert store.pc(pb)["pool_id"] == b["pool_id"] and store.pc(pb)["pubkey"] == PK2
    assert enroll(store, "M1", "HOST", PK1, a["pool_id"]) == (pa, None)  # same pool, same key: idempotent
    assert enroll(store, "M1", "HOST", PK2, a["pool_id"]) == (pa, "pc_exists")  # same pool, another key: refused
    pn, err = enroll(store, "M1", "HOST", PK1, None)  # the global key: a pool-less row of its own
    assert err is None and pn not in (pa, pb) and store.pc(pn)["pool_id"] is None
    assert len(store.pcs(pool_id=a["pool_id"])) == 1 and len(store.pcs(pool_id=None)) == 1 and len(store.pcs()) == 3


def test_revoke_uses_the_key_version_of_the_pcs_pool_and_reenroll_needs_that_pools_rotation(store):
    a, _ = store.pool_ensure("a")
    b, _ = store.pool_ensure("b")
    store.rotate_key(b["pool_id"])
    store.rotate_key(b["pool_id"])  # b is at version 3, a at 1
    pa, _ = enroll(store, "M1", "H", PK1, a["pool_id"])
    pb, _ = enroll(store, "M1", "H", PK1, b["pool_id"])
    assert store.revoke(pa) and store.revoke(pb)
    assert store.pc(pa)["revoked_key_version"] == 1 and store.pc(pb)["revoked_key_version"] == 3
    assert enroll(store, "M1", "H2", PK2, a["pool_id"]) == (pa, "revoked")
    store.rotate_key(a["pool_id"])  # only A's rotation frees A's row
    assert enroll(store, "M1", "H2", PK2, a["pool_id"]) == (pa, None)
    assert enroll(store, "M1", "H2", PK2, b["pool_id"]) == (pb, "revoked")


def test_rotating_a_pools_key_leaves_the_others_alone(store):
    a, _ = store.pool_ensure("a")
    b, _ = store.pool_ensure("b")
    gk, gv = store.install_key(), store.key_version()
    assert store.rotate_key(a["pool_id"]) == 2
    assert store.install_key(a["pool_id"]) != a["install_key"]
    assert store.install_key(b["pool_id"]) == b["install_key"] and store.key_version(b["pool_id"]) == 1
    assert (store.install_key(), store.key_version()) == (gk, gv)
    store.pool_set_state("a", "closed", "x")
    with pytest.raises(PoolError):
        store.rotate_key(a["pool_id"])


def test_installer_tickets_belong_to_their_pool_and_die_with_its_key_state(store):
    a, _ = store.pool_ensure("a")
    b, _ = store.pool_ensure("b")
    ta, tb, tg = store.ticket_issue(60, a["pool_id"]), store.ticket_issue(60, b["pool_id"]), store.ticket_issue(60)
    assert store.ticket_info(ta)["pool_id"] == a["pool_id"] and store.ticket_info(tg)["pool_id"] is None
    store.rotate_key(a["pool_id"])  # a's key changed: its tickets are void, the others' are not
    assert not store.ticket_valid(ta) and store.ticket_valid(tb) and store.ticket_valid(tg)
    store.pool_set_state("b", "suspended", "r")  # no download from a suspended pool
    assert not store.ticket_valid(tb) and not store.ticket_consume(tb)
    store.pool_set_state("b", "active")
    assert store.ticket_consume(tb) and not store.ticket_consume(tb)
    tc = store.ticket_issue(60, a["pool_id"])
    store.pool_set_state("a", "closed", "r")  # pending tickets of a closed pool are gone
    assert not store.ticket_valid(tc) and store._db.execute("SELECT COUNT(*) FROM installer_tickets WHERE pool_id=?", (a["pool_id"],)).fetchone()[0] == 0


def test_quick_tickets_carry_the_pool_and_the_quick_pc_joins_it(store):
    a, _ = store.pool_ensure("a")
    t, qid = store.quick_issue(issuer_id="u1", issuer_name="U", kind="manual", purpose="why", ttl_s=60, max_pending=5, pool_id=a["pool_id"])
    assert store.quick_valid_for_download(t, 3)["pool_id"] == a["pool_id"]
    row = store.quick_consume(t)
    pc_id = store.enroll_quick(ticket_hash=row["ticket_hash"], hostname="H", os_info={}, pubkey=PK1, version="1", ip="1.1.1.1")
    assert store.pc(pc_id)["pool_id"] == a["pool_id"]
    t2, _ = store.quick_issue(issuer_id="u1", issuer_name="U", kind="manual", purpose="why", ttl_s=60, max_pending=5, pool_id=a["pool_id"])
    store.pool_set_state("a", "suspended", "r")  # quick links of a suspended pool are void
    assert store.quick_valid_for_download(t2, 3) is None and store.quick_count_download(t2, 3) is False and store.quick_consume(t2) is None
    t3, _ = store.quick_issue(issuer_id="u1", issuer_name="U", kind="manual", purpose="why", ttl_s=60, max_pending=5)  # pool-less: the bearer's, unaffected
    assert store.quick_valid_for_download(t3, 3) is not None


def test_quick_issuer_agent_is_recorded_at_issue_time_and_backfilled_for_a_database_without_the_column(tmp_path):
    path = tmp_path / "q.sqlite3"
    s = Store(path)
    a, _ = s.pool_ensure("a")
    tg, _ = s.quick_issue(issuer_id="u1", issuer_name="U", kind="manual", purpose="why", ttl_s=60, max_pending=5, pool_id=a["pool_id"], issuer_agent_id="a")
    tb, _ = s.quick_issue(issuer_id="u2", issuer_name="V", kind="manual", purpose="why", ttl_s=60, max_pending=5)  # a bearer's, later moved into the pool
    s._db.execute("UPDATE quick_tickets SET pool_id=? WHERE issuer_id='u2'", (a["pool_id"],))
    assert s.quick_issuer_agent(s.quick_valid_for_download(tg, 3)) == "a" and s.quick_issuer_agent(s.quick_valid_for_download(tb, 3)) == ""
    s._db.execute("ALTER TABLE quick_tickets DROP COLUMN issuer_agent_id")  # a database of a build that had pools without the column
    s._db.execute("UPDATE quick_tickets SET issuer_token_id='tok' WHERE issuer_id='u2'")  # a bearer ticket carries its credential
    s.close()
    s = Store(path)
    assert s.quick_issuer_agent(s.quick_valid_for_download(tg, 3)) == "a" and s.quick_issuer_agent(s.quick_valid_for_download(tb, 3)) == ""
    s.close()


# ------------------------------------------------------------------ close, orphans, assign
def test_close_orphans_the_pcs_and_keeps_the_former_agent(store):
    a, _ = store.pool_ensure("a")
    p1, _ = enroll(store, "M1", "H1", PK1, a["pool_id"])
    p2, _ = enroll(store, "M2", "H2", PK1, a["pool_id"])
    store.revoke(p2)
    store._db.execute("INSERT INTO support_responsibles(pool_id,user_id,added_at,added_by) VALUES(?,'r1',0,'x')", (a["pool_id"],))
    store.pool_set_state("a", "closed", "gone")
    assert store.pc(p1)["pool_id"] == a["pool_id"]  # not before the caller ended the sessions
    moved = store.pool_orphan_pcs(a["pool_id"])
    assert {r["pc_id"] for r in moved} == {p1, p2}
    assert store.pc(p1)["pool_id"] is None and store.pc(p1)["former_agent_id"] == "a"
    assert store.pool_orphan_pcs(a["pool_id"]) == []  # idempotent
    assert store._db.execute("SELECT COUNT(*) FROM support_responsibles WHERE pool_id=?", (a["pool_id"],)).fetchone()[0] == 0
    assert {o["pc_id"] for o in store.orphans()} == {p1, p2}
    assert store.agent_id_of_pc(p1) is None  # an orphan event goes out with agent_id null


def test_agent_id_of_pc_is_read_now(store):
    a, _ = store.pool_ensure("agent-x")
    p, _ = enroll(store, "M1", "H", PK1, a["pool_id"])
    assert store.agent_id_of_pc(p) == "agent-x" and store.agent_id_of_pc("pc_unknown") is None and store.agent_id_of_pc(None) is None
    store.pool_set_state("agent-x", "closed", "r")
    # the window of PoolManager.close (sessions are ended before the PCs are orphaned): the PC still points at the pool, but scope and
    # stamping already treat it as an orphan
    assert store.pc_pool_id(p) == a["pool_id"]
    assert store.agent_id_of_pc(p) is None and store.pc_in_scope("agent-x", p) is False and store.pc_in_scope("", p) is True
    store.pool_orphan_pcs(a["pool_id"])
    assert store.agent_id_of_pc(p) is None
    b, _ = store.pool_ensure("agent-y")
    q, _ = enroll(store, "M2", "H2", PK2, b["pool_id"])
    store.pool_set_state("agent-y", "suspended", "r")
    assert store.agent_id_of_pc(q) == "agent-y"  # a suspended pool keeps its PCs


def test_assign_moves_only_an_orphan_into_an_active_pool(store):
    a, _ = store.pool_ensure("a")
    b, _ = store.pool_ensure("b")
    p, _ = enroll(store, "M1", "H", PK1, a["pool_id"])
    with pytest.raises(PoolError) as e:
        store.pool_assign(p, "b")
    assert e.value.code == "not_orphan"
    store.pool_set_state("a", "closed", "r")
    store.pool_orphan_pcs()
    with pytest.raises(PoolError) as e:
        store.pool_assign(p, "a")
    assert e.value.code == "pool_not_active"
    with pytest.raises(PoolError) as e:
        store.pool_assign(p, "nope")
    assert e.value.code == "unknown_pool"
    with pytest.raises(PoolError) as e:
        store.pool_assign("pc_unknown", "b")
    assert e.value.code == "unknown_pc"
    store.pool_assign(p, "b")
    row = store.pc(p)
    assert row["pool_id"] == b["pool_id"] and row["former_agent_id"] is None and row["machine_id"] == "M1"  # same row: history follows


def test_assign_empties_the_key_version(store):
    a, _ = store.pool_ensure("a")
    b, _ = store.pool_ensure("b")
    left, _ = enroll(store, "M1", "H", PK1, a["pool_id"])
    relay_wide, _ = enroll(store, "M2")
    store.pool_set_state("a", "closed", "r")
    store.pool_orphan_pcs()
    for pc_id in (left, relay_wide):
        assert store.pc(pc_id)["key_version"] == 1
        store.pool_assign(pc_id, "b")
        assert store.pc(pc_id)["key_version"] is None
    assert store.new_on_key(b["pool_id"]) == 0


def test_assign_refuses_a_machine_the_pool_already_has(store):
    a, _ = store.pool_ensure("a")
    b, _ = store.pool_ensure("b")
    pa, _ = enroll(store, "M1", "H", PK1, a["pool_id"])
    enroll(store, "M1", "H", PK1, b["pool_id"])
    store.pool_set_state("a", "closed", "r")
    store.pool_orphan_pcs()
    with pytest.raises(PoolError) as e:
        store.pool_assign(pa, "b")
    assert e.value.code == "machine_exists"


def test_revoked_key_version_is_restamped_against_the_new_pools_key_on_close_orphan_assign(store):
    a, _ = store.pool_ensure("a")
    b, _ = store.pool_ensure("b")
    for _ in range(4):
        store.rotate_key(a["pool_id"])  # a is at version 5
    p, _ = enroll(store, "M1", "H", PK1, a["pool_id"])
    store.revoke(p)
    assert store.pc(p)["revoked_key_version"] == 5
    store.pool_set_state("a", "closed", "r")
    store.pool_orphan_pcs()
    assert store.pc(p)["state"] == "revoked" and store.pc(p)["revoked_key_version"] == 5  # an orphan keeps it
    store.pool_assign(p, "b")  # b is at version 1
    assert store.pc(p)["state"] == "revoked" and store.pc(p)["revoked_key_version"] == 1  # still revoked, against b's key
    assert enroll(store, "M1", "H", PK2, b["pool_id"]) == (p, "revoked")  # not freed by the old, higher number...
    store.rotate_key(b["pool_id"])  # ... and freed by b's own rotation
    assert enroll(store, "M1", "H", PK2, b["pool_id"]) == (p, None)


def test_a_global_enroll_never_reattaches_an_orphan(store):
    a, _ = store.pool_ensure("a")
    p, _ = enroll(store, "M1", "H", PK1, a["pool_id"])
    store.pool_set_state("a", "closed", "r")
    store.pool_orphan_pcs()
    q, err = enroll(store, "M1", "H", PK2)  # the global key, same machine, another device key
    assert err is None and q != p and store.pc(p)["pool_id"] is None and store.pc(p)["former_agent_id"] == "a" and store.pc(p)["pubkey"] == PK1


# ------------------------------------------------------------------ migrate-legacy
def test_migrate_legacy_dry_run_changes_nothing(tmp_path):
    s = Store(old_db(tmp_path / "o.sqlite3"))
    plan, did = s.migrate_legacy("agent-1", True)
    assert did is False and plan["dry_run"] is True and plan["agent_id"] == "agent-1"
    assert plan["pcs"] == 4 and sorted(plan["pc_names"]) == ["PC-ALPHA", "PC-BRAVO", "PC-CHARLIE", "quick-QUICKHOST"] and plan["revoked_pcs"] == 1
    assert plan["responsibles"] == 2 and plan["installer_tickets"] == 1 and plan["open_requests"] == 1 and plan["key_version"] == OLD_VERSION
    assert s.pools() == [] and all(p["pool_id"] is None for p in s.pcs(True)) and s.legacy_result() is None
    assert s.install_key() == OLD_KEY
    s.close()


def test_migrate_legacy_moves_everything_in_one_go_and_the_old_key_becomes_the_pools(tmp_path):
    s = Store(old_db(tmp_path / "o.sqlite3"))
    result, did = s.migrate_legacy("agent-1", False)
    assert did is True and result["migrated"] is True and result["pcs"] == 4
    pool = s.pool_by_agent("agent-1")
    assert pool["state"] == "active" and pool["install_key"] == OLD_KEY and pool["key_version"] == OLD_VERSION  # the key with its version
    pcs = names(s)
    assert all(p["pool_id"] == pool["pool_id"] for p in pcs.values()) and pcs["PC-CHARLIE"]["state"] == "revoked"  # revoked ones too
    assert pcs["PC-CHARLIE"]["revoked_key_version"] == OLD_VERSION  # the pool's key_version is the old one: it stays revoked
    assert {r["pool_id"] for r in s._db.execute("SELECT pool_id FROM support_responsibles")} == {pool["pool_id"]}
    assert {r["pool_id"] for r in s._db.execute("SELECT pool_id FROM installer_tickets")} == {pool["pool_id"]}
    assert {r["pool_id"] for r in s._db.execute("SELECT pool_id FROM quick_tickets")} == {pool["pool_id"]}
    rows = s._db.execute("SELECT pool_id, reply_id FROM support_bot_replies ORDER BY pool_id IS NULL").fetchall()
    assert [(r["pool_id"], r["reply_id"]) for r in rows] == [(pool["pool_id"], "rep-1"), (None, "rep-1")]  # copied: the bearer bot's key space keeps it
    assert s.resolve_key(OLD_KEY) == ("pool", pool)  # an MSI that carries the old key now enrolls into the pool
    assert s.install_key() != OLD_KEY and s.key_version() == OLD_VERSION + 1 and s.resolve_key(s.install_key()) == ("global", None)
    assert s.pcs(pool_id=None) == []
    s.close()


def test_migrate_legacy_keeps_the_key_version_and_the_pool_takes_the_key_with_it(store):
    store.rotate_key()
    store.rotate_key()
    pc_id, _ = enroll(store, "M1")
    store.migrate_legacy("agent-1", False)
    pool = store.pool_by_agent("agent-1")
    assert store.pc(pc_id)["key_version"] == 3 == pool["key_version"]
    assert store.new_on_key(pool["pool_id"]) == 1 and store.new_on_key(None) == 0


def test_migrate_legacy_is_one_time_and_a_repeat_returns_the_stored_result(tmp_path):
    s = Store(old_db(tmp_path / "o.sqlite3"))
    first, _ = s.migrate_legacy("agent-1", False)
    again, did = s.migrate_legacy("agent-1", False)
    assert did is False and again == first
    other, did = s.migrate_legacy("agent-2", False)  # another agent: the stored result, nothing moves
    assert did is False and other == first and s.pool_by_agent("agent-2") is None
    dry, did = s.migrate_legacy("agent-2", True)
    assert dry == first and s._meta("legacy_migrated") is not None
    s.close()
    s = Store(tmp_path / "o.sqlite3")  # survives a restart
    assert s.migrate_legacy("agent-3", False)[0] == first
    s.close()


def test_migrate_legacy_is_refused_when_a_pool_already_holds_pcs_or_the_pool_is_not_active(store):
    a, _ = store.pool_ensure("a")
    enroll(store, "M1", "H", PK1, a["pool_id"])
    enroll(store, "M2", "H", PK1)  # a legacy PC
    with pytest.raises(PoolError) as e:
        store.migrate_legacy("b", False)
    assert e.value.code == "pools_hold_pcs"
    assert store.legacy_result() is None and store.pc(store.pcs(pool_id=None)[0]["pc_id"])["pool_id"] is None


def test_migrate_legacy_refuses_a_closed_or_suspended_target(store):
    store.pool_ensure("c")
    store.pool_set_state("c", "closed", "r")
    with pytest.raises(PoolError) as e:
        store.migrate_legacy("c", False)
    assert e.value.code == "pool_closed"
    store.pool_ensure("s")
    store.pool_set_state("s", "suspended", "r")
    with pytest.raises(PoolError) as e:
        store.migrate_legacy("s", True)
    assert e.value.code == "pool_not_active"


def test_migrate_legacy_leaves_a_closed_pools_orphans_alone(store):
    a, _ = store.pool_ensure("a")
    p, _ = enroll(store, "M1", "H", PK1, a["pool_id"])
    store.pool_set_state("a", "closed", "r")
    store.pool_orphan_pcs()
    legacy, _ = enroll(store, "M2", "H", PK1)
    res, did = store.migrate_legacy("b", False)
    assert did and res["pcs"] == 1
    assert store.pc(p)["pool_id"] is None and store.pc(p)["former_agent_id"] == "a" and store.pc(legacy)["pool_id"] is not None


def test_quick_void_by_issuer_and_pool(store):
    a, _ = store.pool_ensure("a")
    mk = lambda uid, pool: store.quick_issue(issuer_id=uid, issuer_name=uid, kind="manual", purpose="why", ttl_s=60, max_pending=9, pool_id=pool)[0]  # noqa: E731
    t_a, t_other, t_none = mk("u1", a["pool_id"]), mk("u2", a["pool_id"]), mk("u1", None)
    assert store.quick_void(issuer_id="u1", pool_id=a["pool_id"]) == 1
    assert store.quick_valid_for_download(t_a, 3) is None and store.quick_valid_for_download(t_other, 3) and store.quick_valid_for_download(t_none, 3)
    assert store.quick_void(issuer_id="u2", any_pool=True) == 1 and store.quick_valid_for_download(t_none, 3)  # any pool never means "no pool"


# ------------------------------------------------------------------ the request store on the new keys
def _held(store: Store, rid: str, pc_id: str) -> None:
    store._db.execute("INSERT INTO support_requests(request_id,pc_id,pc_name,user_sid,windows_login,full_name,state,created_at,updated_at,company,last_msg_id) "
                      "VALUES(?,?,?,?,?,?,'open',1,1,'',1)", (rid, pc_id, "pc", "S-1-" + rid, "l", "N"))
    store._db.execute("INSERT INTO support_request_messages(request_id,id,sender,text,at,bot_state) VALUES(?,1,'user','t',1,'hold')", (rid,))


def test_responsibles_are_per_pool_and_adding_the_first_one_flushes_only_that_pools_held_messages(store):
    from it_support.requests import RequestStore
    rs = RequestStore(store, 50)
    a, _ = store.pool_ensure("a")
    b, _ = store.pool_ensure("b")
    pa, _ = enroll(store, "M1", "H", PK1, a["pool_id"])
    pb, _ = enroll(store, "M2", "H", PK1, b["pool_id"])
    pn, _ = enroll(store, "M3", "H", PK1)
    for rid, pc in (("rq_a", pa), ("rq_b", pb), ("rq_n", pn)):
        _held(store, rid, pc)
    added, was_empty, flushed = rs.responsible_add("u1", "U", "x", 1.0, a["pool_id"])
    assert added and was_empty and [r["request_id"] for r in flushed] == ["rq_a"]
    assert [r["user_id"] for r in rs.responsibles(a["pool_id"])] == ["u1"] and rs.responsibles(b["pool_id"]) == [] and rs.responsibles() == []
    assert rs.responsible_add("u1", "U2", "x", 2.0, b["pool_id"])[2][0]["request_id"] == "rq_b"  # the same user id in another pool: a row of its own
    assert [r["name"] for r in rs.responsibles(a["pool_id"])] == ["U"]
    assert rs.responsible_add("u1", None, "x", 3.0)[2][0]["request_id"] == "rq_n"  # the relay-wide list (no pool)
    assert rs.responsible_remove("u1", a["pool_id"]) and rs.responsibles(a["pool_id"]) == [] and [r["user_id"] for r in rs.responsibles(b["pool_id"])] == ["u1"]


def test_bot_reply_records_are_keyed_by_pool_and_reply_id(store):
    from it_support.requests import RequestStore
    rs = RequestStore(store, 50)
    a, _ = store.pool_ensure("a")
    pa, _ = enroll(store, "M1", "H", PK1, a["pool_id"])
    _held(store, "rq_a", pa)
    _held(store, "rq_n", enroll(store, "M2", "H", PK1)[0])
    rec = lambda pool: {"reply_id": "r1", "conversation_id": "c", "user_id": "u", "text_sha": "s", "pool_id": pool, "result": {"ok": True}}  # noqa: E731
    rs.add_support_message("rq_a", text="x", operator="o", kind="bot", now=2.0, reply_record=rec(a["pool_id"]))
    rs.add_support_message("rq_n", text="x", operator="o", kind="bot", now=2.0, reply_record=rec(None))  # the same reply_id, another key space
    assert rs.bot_reply("r1", a["pool_id"])["request_id"] == "rq_a" and rs.bot_reply("r1")["request_id"] == "rq_n" and rs.bot_reply("r1", "pl_other") is None
    rs.set_bot_reply_delivery("r1", "sent", a["pool_id"])
    assert json.loads(rs.bot_reply("r1", a["pool_id"])["result_json"])["delivery"] == "sent" and json.loads(rs.bot_reply("r1")["result_json"])["delivery"] == "queued"


def test_an_orphans_message_is_never_bot_mode_but_a_pool_less_pcs_follows_the_relay_wide_list(store):
    from it_support.requests import RequestStore
    rs = RequestStore(store, 50)
    a, _ = store.pool_ensure("a")
    pa, _ = enroll(store, "M1", "H", PK1, a["pool_id"])
    legacy, _ = enroll(store, "M2", "H", PK1)
    rs.responsible_add("g", "G", "x", 1.0)  # relay-wide
    rs.responsible_add("p", "P", "x", 1.0, a["pool_id"])
    assert rs.bot_pool_of_pc(legacy) == (True, None) and rs.bot_pool_of_pc(pa) == (True, a["pool_id"])
    store.pool_set_state("a", "closed", "r")
    store.pool_orphan_pcs()
    assert rs.bot_pool_of_pc(pa) == (False, None)

    def msg(pc, sid):
        return rs.add_user_message(request_id="rq_" + sid, opened=True, pc_id=pc, pc_name="pc", sid=sid, login="l", full_name="N", text="t", cmid="c" + sid,
                                   now=5.0, ack={}, bot_enabled=True)["bot_state"]
    assert msg(legacy, "s1") == "queued" and msg(pa, "s2") == "hold"  # the orphan: agents mode, whatever the relay-wide list says
