# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Review nits of PR #16, tested from the spec only: licence headers on the admin API files, an atomic disable-and-revoke, and
a once-a-minute-per-client log/audit line for admin_network_refused (the 403 itself is sent every time)."""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from pathlib import Path

import httpx
import pytest

from it_support.auth import AuthStore
from it_support.config import parse_networks

ADMIN = "nit-admin-" + "k" * 40
ADMIN_HASH = hashlib.sha256(ADMIN.encode()).hexdigest()
OP = "77777777-7777-4777-8777-777777777777"
OTHER = "88888888-8888-4888-8888-888888888888"
UNKNOWN = "99999999-9999-4999-8999-999999999999"
INSIDE, OUTSIDE, OUTSIDE2 = "203.0.113.5", "198.51.100.5", "198.51.100.6"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def adm(env_factory):
    return env_factory(settings={"admin_token_sha256": ADMIN_HASH, "admin_allowed_networks": parse_networks("203.0.113.0/24"),
                                 "trusted_proxies": parse_networks("127.0.0.1")})


def call(env, method, path, *, ip=INSIDE, body=None, token=ADMIN):
    return httpx.request(method, f"{env.base}{path}", headers={"X-Forwarded-For": ip, "Authorization": f"Bearer {token}"}, timeout=10,
                         **({"json": body} if body is not None else {}))


def audit_events(caplog, name):
    out = []
    for r in caplog.records:
        if r.name == "support.audit":
            line = json.loads(r.getMessage())
            if line["event"] == name:
                out.append(line)
    return out


# -- 1. headers
@pytest.mark.parametrize("rel", ["server/src/it_support/auth/admin.py", "server/tests/test_admin_api.py", "server/tests/test_admin_api_spec.py"])
def test_licence_header(rel):
    lines = (ROOT / rel).read_text(encoding="utf-8").splitlines()[:5]
    assert any(l.startswith("# SPDX-License-Identifier: AGPL-3.0-only") for l in lines)
    assert any(l.startswith("# Copyright") for l in lines)


def test_check_spdx_script_passes():
    import subprocess
    script = ROOT / "tools/ci/check-spdx.sh"
    if not script.exists():
        pytest.skip("no check-spdx.sh in this tree")
    assert subprocess.run(["bash", str(script)], cwd=ROOT, capture_output=True, timeout=120).returncode == 0


# -- 2. atomic disable + revoke
@pytest.fixture()
def store(tmp_path):
    s = AuthStore(tmp_path / "auth.sqlite3")
    s.create_operator("one", OP)
    s.create_operator("two", OTHER)
    yield s
    s.close()


def _live(store, op):
    return store._db.execute("SELECT COUNT(*) FROM tokens WHERE operator_id=? AND revoked_at IS NULL", (op,)).fetchone()[0]


def test_disable_and_revoke_returns_count_and_revokes_everything(store):
    t1, t2 = store.issue_token(OP, "a"), store.issue_token(OP, "b")
    other = store.issue_token(OTHER, "a")
    client = store.create_client("c", ["https://c.example/cb"], 10)
    g1 = store.issue_tokens(client.client_id, OP, "https://x/mcp", t1[0])
    g2 = store.issue_tokens(client.client_id, OTHER, "https://x/mcp", other[0])
    assert store.disable_and_revoke(OP) == 2
    assert store.operator_state(OP) != store.operator_state(OTHER)
    assert store.operator(OP) is None and store.operator(OTHER) is not None
    assert _live(store, OP) == 0 and _live(store, OTHER) == 1
    assert store.lookup_access(g1.access_token) is None and store.lookup_access(g2.access_token) is not None
    assert store.lookup(t2[1]) is None and store.lookup(other[1]) is not None


def test_disable_and_revoke_on_already_disabled_revokes_leftovers(store):
    store.issue_token(OP, "a")
    store._db.execute("UPDATE operators SET disabled=1 WHERE id=?", (OP,))
    assert _live(store, OP) == 1
    assert store.disable_and_revoke(OP) == 1
    assert _live(store, OP) == 0
    assert store.disable_and_revoke(OP) == 0


class _Boom:
    """Proxy over the sqlite connection that fails the first UPDATE on tokens, so the second step of the operation breaks."""

    def __init__(self, real, needle):
        self._real, self._needle = real, needle

    def execute(self, sql, *a, **kw):
        if self._needle in " ".join(sql.split()).lower():
            raise sqlite3.OperationalError("injected failure")
        return self._real.execute(sql, *a, **kw)

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.mark.parametrize("needle", ["update tokens", "update oauth_tokens"])
def test_sqlite_error_midway_rolls_back_both(store, needle):
    t = store.issue_token(OP, "a")
    client = store.create_client("c", ["https://c.example/cb"], 10)
    g = store.issue_tokens(client.client_id, OP, "https://x/mcp", t[0])
    real = store._db
    store._db = _Boom(real, needle)
    try:
        with pytest.raises(sqlite3.Error):
            store.disable_and_revoke(OP)
    finally:
        store._db = real
    assert real.in_transaction is False
    assert store.operator(OP) is not None                      # still enabled
    assert _live(store, OP) == 1 and store.lookup(t[1]) is not None
    assert store.lookup_access(g.access_token) is not None
    assert store.disable_and_revoke(OP) == 1                   # and the store still works afterwards


def test_http_disable_unknown_is_404_and_leaves_others(adm):
    assert call(adm, "PUT", f"/admin/operators/{OP}", body={"name": "n"}).status_code == 200
    tok = adm.relay.auth.issue_token(OP, "keep")[1]
    assert call(adm, "DELETE", f"/admin/operators/{UNKNOWN}").status_code == 404
    assert adm.relay.auth.operator(OP) is not None  # the other operator stays enabled
    assert adm.relay.auth.lookup(tok) is not None   # and its token still works


def test_http_disable_reports_tokens_revoked_and_is_idempotent(adm, caplog):
    call(adm, "PUT", f"/admin/operators/{OP}", body={"name": "n"})
    call(adm, "POST", f"/admin/operators/{OP}/tokens", body={"label": "a"})
    call(adm, "POST", f"/admin/operators/{OP}/tokens", body={"label": "b"})
    with caplog.at_level(logging.DEBUG):
        r = call(adm, "DELETE", f"/admin/operators/{OP}")
        assert r.status_code == 200 and r.json() == {"disabled": True}
        assert call(adm, "DELETE", f"/admin/operators/{OP}").status_code == 200
    evs = audit_events(caplog, "admin_operator_disabled")
    assert [e["tokens_revoked"] for e in evs] == [2, 0]


def test_http_disable_already_disabled_with_leftover_token(adm, caplog):
    call(adm, "PUT", f"/admin/operators/{OP}", body={"name": "n"})
    call(adm, "POST", f"/admin/operators/{OP}/tokens", body={"label": "a"})
    adm.relay.auth._db.execute("UPDATE operators SET disabled=1 WHERE id=?", (OP,))
    with caplog.at_level(logging.DEBUG):
        assert call(adm, "DELETE", f"/admin/operators/{OP}").status_code == 200
    assert _live(adm.relay.auth, OP) == 0
    assert audit_events(caplog, "admin_operator_disabled")[-1]["tokens_revoked"] == 1


# -- 3. throttled network refusal
def test_network_refusal_logged_once_per_minute_per_ip_but_403_always(adm, caplog):
    with caplog.at_level(logging.DEBUG):
        codes = [call(adm, "GET", "/admin/operators", ip=OUTSIDE).status_code for _ in range(5)]
        other = call(adm, "GET", "/admin/operators", ip=OUTSIDE2).status_code
    assert codes == [403] * 5 and other == 403
    evs = audit_events(caplog, "admin_network_refused")
    assert sorted(e["ip"] for e in evs) == [OUTSIDE, OUTSIDE2]
    warns = [r for r in caplog.records if r.levelno == logging.WARNING and "refused" in r.getMessage() and "admin" in r.getMessage()]
    assert len(warns) == 2


def test_network_refusal_logged_again_after_the_window(adm, caplog):
    lim = adm.relay.admin_network_log_limiter
    with caplog.at_level(logging.DEBUG):
        call(adm, "GET", "/admin/operators", ip=OUTSIDE)
        call(adm, "GET", "/admin/operators", ip=OUTSIDE)
        lim._hits.clear()  # the window has passed
        assert call(adm, "GET", "/admin/operators", ip=OUTSIDE).status_code == 403
    assert len(audit_events(caplog, "admin_network_refused")) == 2


def test_limiter_is_one_per_minute(adm):
    lim = adm.relay.admin_network_log_limiter
    assert (lim.limit, lim.window) == (1, 60)
