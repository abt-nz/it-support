# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""What the `pc` argument of the relay tools matches: a pc_id (exact) or the name the PC was enrolled with (without letter case). The
hostname a PC sends at every hello is not matched; support_list_pcs still searches it."""
from __future__ import annotations

import pytest

from conftest import new_daemon, run


async def read_journal(env, ref: str) -> dict:
    """A tool that only needs `pc` to be resolved: it works for an offline and a removed PC, and its path tells which PC it was."""
    return await env.tool("support_journal_read", {"pc": ref})


async def assert_finds(env, ref: str, name: str, pc_id: str) -> None:
    r = await read_journal(env, ref)
    assert not r["isError"], (ref, r["text"])
    assert r["data"]["path"] == f"storage/support/journal/{name}_{pc_id[3:11]}.log", ref


async def listed(env, query: str) -> list[dict]:
    r = await env.tool("support_list_pcs", {"query": query})
    assert not r["isError"], r["text"]
    return r["data"]["pcs"]


def test_a_name_in_another_letter_case_finds_the_pc(env):
    async def go():
        _, pc_id = await new_daemon(env, hostname="Front-Desk")
        await new_daemon(env, hostname="Back-Office")
        for ref in ("Front-Desk", "front-desk", "FRONT-DESK", "  fRONT-dESK  ", pc_id):
            await assert_finds(env, ref, "Front-Desk", pc_id)
        r = await env.tool("support_session_open", {"pc": "front-DESK", "purpose": "lookup try"})
        assert r["isError"] and "pc_offline" in r["text"], r["text"]  # found: only the tunnel is missing
    run(go())


@pytest.mark.parametrize("ref", ["Office-PC", "office-pc", "OFFICE-PC"])
def test_names_that_differ_only_in_case_are_ambiguous(env, ref):
    async def go():
        _, id1 = await new_daemon(env, hostname="Office-PC")
        _, id2 = await new_daemon(env, hostname="office-pc")
        _, other = await new_daemon(env, hostname="Lab-PC")
        for r in (await env.tool("support_session_open", {"pc": ref, "purpose": "lookup try"}), await read_journal(env, ref)):
            assert r["isError"] and "ambiguous_pc" in r["text"], r["text"]
            assert id1 in r["text"] and id2 in r["text"] and other not in r["text"], r["text"]
        await assert_finds(env, id1, "Office-PC", id1)
        await assert_finds(env, id2, "office-pc", id2)
    run(go())


def test_a_pc_id_wins_over_a_name(env):
    async def go():
        _, id1 = await new_daemon(env, hostname="First-PC")
        _, id2 = await new_daemon(env, hostname=id1)  # enrolled under the first PC's pc_id as its name
        await assert_finds(env, id1, "First-PC", id1)
        await assert_finds(env, id2, id1, id2)
    run(go())


@pytest.mark.parametrize("hello", ["Reception", "RECEPTION"])
def test_another_pc_with_the_reference_as_its_hostname_changes_nothing(env, hello):
    async def go():
        _, pc_id = await new_daemon(env, hostname="Reception")
        other, other_id = await new_daemon(env, hostname="Laptop", hostname_hello=hello)
        await other.connect()
        assert other_id in [p["pc_id"] for p in await listed(env, "reception")]  # the hostname is stored
        for ref in ("Reception", "reception", "RECEPTION"):
            await assert_finds(env, ref, "Reception", pc_id)
            r = await env.tool("support_session_open", {"pc": ref, "purpose": "lookup try"})
            assert r["isError"] and "pc_offline" in r["text"], r["text"]  # the enrolled name's PC, not the connected one
        assert env.relay.sessions.for_pc(other_id) is None
        await other.close()
    run(go())


@pytest.mark.parametrize("ref", ["DESKTOP-7Q", "desktop-7q"])
def test_a_hostname_alone_is_unknown_pc_with_a_hint(env, ref):
    async def go():
        d, pc_id = await new_daemon(env, hostname="Accounts", hostname_hello="DESKTOP-7Q")
        await d.connect()
        for tool, args in (("support_session_open", {"purpose": "lookup try"}), ("support_journal_read", {})):
            r = await env.tool(tool, {"pc": ref, **args})
            assert r["isError"] and "unknown_pc" in r["text"], r["text"]
            assert all(word in r["text"] for word in ("hostname", "support_list_pcs", "pc_id")), r["text"]
            assert pc_id not in r["text"] and "Accounts" not in r["text"], r["text"]
            # the same answer as for a reference that is nothing at all
            nothing = await env.tool(tool, {"pc": "no-such-pc", **args})
            assert r["text"].replace(ref, "REF") == nothing["text"].replace("no-such-pc", "REF")
        assert env.relay.sessions.for_pc(pc_id) is None
        assert [p["pc_id"] for p in await listed(env, ref)] == [pc_id]  # the search still looks at hostnames
        await d.close()
    run(go())


def test_a_changed_hostname_leaves_the_enrolled_name(env):
    async def go():
        d, pc_id = await new_daemon(env, hostname="Old-Desk", hostname_hello="New-Desk")
        await d.connect()
        (entry,) = await listed(env, "new-desk")
        assert entry["pc_id"] == pc_id and entry["name"] == "Old-Desk" and entry["hostname"] == "New-Desk"
        for ref in ("Old-Desk", "old-desk"):
            await assert_finds(env, ref, "Old-Desk", pc_id)
        r = await read_journal(env, "New-Desk")
        assert r["isError"] and "unknown_pc" in r["text"], r["text"]
        await d.close()
    run(go())


def test_an_empty_reference_matches_nothing(env):
    async def go():
        await new_daemon(env, hostname="Only-PC")
        for ref in ("", "   "):
            assert env.relay.store.find_pcs(ref) == []
    run(go())


def test_a_removed_pc_is_still_found_by_its_exact_name(env):
    async def go():
        d, pc_id = await new_daemon(env, hostname="Gone-PC", hostname_hello="DESKTOP-GONE")
        await d.connect()
        r = await env.tool("support_pc_remove", {"pc": pc_id})
        assert not r["isError"], r["text"]
        for ref in ("Gone-PC", pc_id):
            await assert_finds(env, ref, "Gone-PC", pc_id)
        r = await read_journal(env, "DESKTOP-GONE")
        assert r["isError"] and "unknown_pc" in r["text"], r["text"]
        await d.close()
    run(go())
