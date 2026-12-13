# SPDX-FileCopyrightText: 2026 K. Chen
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Integration tests for hallpass.db against real SQLite files under tmp_path."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.resources
import logging
import os
import re
import sqlite3
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import hallpass.db as dbmod
from hallpass.db import Database, DatabaseRefused

EXPECTED_TABLES = {"person", "parent_link", "grp", "grp_member", "external_identity", "decision_log"}


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database.open(tmp_path / "d" / "hallpass.db")
    try:
        yield database
    finally:
        database.close()


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _insert_group(conn: sqlite3.Connection, group_id: int) -> None:
    conn.execute("INSERT INTO grp (id, name) VALUES (?, ?)", (group_id, f"group-{group_id}"))


# Packaging ------------------------------------------------------------------------------------------

def test_migration_is_a_package_resource() -> None:
    folder = importlib.resources.files("hallpass") / "migrations"
    assert "0001_registry.sql" in {entry.name for entry in folder.iterdir()}
    assert "CREATE TABLE person" in (folder / "0001_registry.sql").read_text("utf-8")
    assert [version for version, _ in dbmod.load_migrations()] == list(range(1, len(dbmod.load_migrations()) + 1))


def test_migrations_leave_transactions_and_version_to_the_runner() -> None:
    for version, sql in dbmod.load_migrations():
        assert not re.search(r"\b(BEGIN|COMMIT|ROLLBACK)\b|user_version", sql, re.IGNORECASE), version


# Open and migrate -----------------------------------------------------------------------------------

async def test_missing_db_is_created_at_latest_version_with_all_tables(db: Database, tmp_path: Path) -> None:
    assert (tmp_path / "d" / "hallpass.db").exists()
    version = await db.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0])
    assert version == dbmod.LATEST_VERSION
    names = await db.run(lambda c: _tables(c))
    assert EXPECTED_TABLES <= names


async def test_new_db_has_pragmas_on(db: Database) -> None:
    assert await db.run(lambda c: c.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
    assert await db.run(lambda c: c.execute("PRAGMA secure_delete").fetchone()[0]) == 1
    assert await db.run(lambda c: c.execute("PRAGMA journal_mode").fetchone()[0]) == "wal"


async def test_new_db_writes_no_backup(db: Database, tmp_path: Path) -> None:
    assert list((tmp_path / "d").glob("*.pre-v*")) == []


def _make_legacy_v0(path: Path) -> None:
    with contextlib.closing(sqlite3.connect(path)) as c:
        c.execute("CREATE TABLE legacy(x)")
        c.execute("INSERT INTO legacy(x) VALUES ('kept-row')")
        c.commit()


async def test_older_db_is_backed_up_and_migrated_with_data_kept(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_legacy_v0(path)

    database = Database.open(path)
    try:
        backup = path.with_name(path.name + ".pre-v1")
        assert backup.exists()
        with contextlib.closing(sqlite3.connect(backup)) as b:
            assert b.execute("SELECT x FROM legacy").fetchall() == [("kept-row",)]
        assert await database.run(lambda c: c.execute("SELECT x FROM legacy").fetchall()) == [("kept-row",)]
        version = await database.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0])
        assert version == dbmod.LATEST_VERSION
    finally:
        database.close()


async def test_second_migration_backs_up_to_pre_next_and_keeps_rows(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "hallpass.db"
    first = Database.open(path)
    try:
        await first.run(lambda c: _insert_group(c, 7))
    finally:
        first.close()

    real = dbmod.load_migrations()
    n = len(real)
    # STRICT needs a datatype on every column, so the plan's literal "extra(x)" would fail before the backup check
    monkeypatch.setattr(dbmod, "load_migrations", lambda: real + [(n + 1, "CREATE TABLE extra(x TEXT) STRICT;")])
    monkeypatch.setattr(dbmod, "LATEST_VERSION", n + 1)

    database = Database.open(path)
    try:
        assert path.with_name(path.name + f".pre-v{n + 1}").exists()
        assert await database.run(lambda c: c.execute("SELECT id FROM grp").fetchall()) == [(7,)]
        assert await database.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0]) == n + 1
        assert await database.run(lambda c: "extra" in _tables(c))
    finally:
        database.close()


async def test_failing_migration_rolls_back_and_keeps_previous_data(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "hallpass.db"
    first = Database.open(path)
    try:
        await first.run(lambda c: _insert_group(c, 7))
    finally:
        first.close()

    real = dbmod.load_migrations()
    n = len(real)
    monkeypatch.setattr(dbmod, "load_migrations", lambda: real + [(n + 1, "CREATE TABLE bad(;")])
    monkeypatch.setattr(dbmod, "LATEST_VERSION", n + 1)

    with pytest.raises(sqlite3.Error):
        Database.open(path)

    with contextlib.closing(sqlite3.connect(path)) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == n
        assert c.execute("SELECT id FROM grp").fetchall() == [(7,)]
        assert "bad" not in _tables(c)


def _add_migrations(monkeypatch: pytest.MonkeyPatch, *sqls: str) -> int:
    """Append `sqls` after the shipped migrations and return the new latest version."""
    real = dbmod.load_migrations()
    n = len(real)
    extra = [(n + i + 1, sql) for i, sql in enumerate(sqls)]
    monkeypatch.setattr(dbmod, "load_migrations", lambda: real + extra)
    monkeypatch.setattr(dbmod, "LATEST_VERSION", n + len(sqls))
    return n + len(sqls)


_PARENT_CHILD = ("CREATE TABLE fk_parent (id INTEGER PRIMARY KEY, x TEXT NOT NULL) STRICT;"
                 "CREATE TABLE fk_child (id INTEGER PRIMARY KEY,"
                 " parent_id INTEGER NOT NULL REFERENCES fk_parent(id) ON DELETE CASCADE) STRICT;"
                 "INSERT INTO fk_parent (id, x) VALUES (1, 'a');"
                 "INSERT INTO fk_child (id, parent_id) VALUES (1, 1);")

_REBUILD_PARENT = ("CREATE TABLE fk_parent_new (id INTEGER PRIMARY KEY, x TEXT NOT NULL) STRICT;"
                   "INSERT INTO fk_parent_new (id, x) SELECT id, x FROM fk_parent;"
                   "DROP TABLE fk_parent;"
                   "ALTER TABLE fk_parent_new RENAME TO fk_parent;")


async def test_migration_that_rebuilds_a_cascade_parent_keeps_its_children(tmp_path: Path,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "hallpass.db"
    Database.open(path).close()
    latest = _add_migrations(monkeypatch, _PARENT_CHILD, _REBUILD_PARENT)

    database = Database.open(path)
    try:
        assert await database.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0]) == latest
        assert await database.run(lambda c: c.execute("SELECT id, parent_id FROM fk_child").fetchall()) == [(1, 1)]
        assert await database.run(lambda c: c.execute("SELECT id, x FROM fk_parent").fetchall()) == [(1, "a")]
        assert await database.run(lambda c: c.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
    finally:
        database.close()


async def test_migration_with_a_foreign_key_violation_rolls_back_and_keeps_the_version(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "hallpass.db"
    Database.open(path).close()
    before = dbmod.LATEST_VERSION
    bad = ("CREATE TABLE fk_parent (id INTEGER PRIMARY KEY) STRICT;"
           "CREATE TABLE fk_child (id INTEGER PRIMARY KEY,"
           " parent_id INTEGER NOT NULL REFERENCES fk_parent(id)) STRICT;"
           "INSERT INTO fk_child (id, parent_id) VALUES (1, 99);")
    _add_migrations(monkeypatch, bad)

    with pytest.raises(sqlite3.IntegrityError):
        Database.open(path)

    with contextlib.closing(sqlite3.connect(path)) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == before
        assert "fk_child" not in _tables(c)


_FK_VIOLATION = ("CREATE TABLE fk_parent (id INTEGER PRIMARY KEY) STRICT;"
                 "CREATE TABLE fk_child (id INTEGER PRIMARY KEY,"
                 " parent_id INTEGER NOT NULL REFERENCES fk_parent(id)) STRICT;"
                 "INSERT INTO fk_child (id, parent_id) VALUES (1, 99);")


@pytest.mark.parametrize(("bad_sql", "error"), [
    (_FK_VIOLATION, sqlite3.IntegrityError),
    ("CREATE TABLE bad(;", sqlite3.OperationalError),
], ids=["foreign-key-violation", "sql-error"])
async def test_runner_rolls_back_an_open_transaction_after_a_failed_migration(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_sql: str, error: type[sqlite3.Error]) -> None:
    path = tmp_path / "hallpass.db"
    Database.open(path).close()
    before = dbmod.LATEST_VERSION
    _add_migrations(monkeypatch, bad_sql)

    # Drive the runner directly: Database.open closes the connection on failure, which would hide a missing rollback.
    executor = ThreadPoolExecutor(max_workers=1)
    db = Database(executor.submit(Database._connect, path).result(), executor)
    try:
        with pytest.raises(error):
            executor.submit(db._migrate, path, before, True).result()
        assert db._conn.in_transaction is False
        assert db._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db._conn.execute("PRAGMA user_version").fetchone()[0] == before
    finally:
        db.close()


async def test_orphan_rows_from_before_the_upgrade_refuse_without_blaming_the_migration(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 11)
    with contextlib.closing(sqlite3.connect(path)) as c:
        # foreign keys are off in the sqlite3 CLI by default, so a hand-run edit can leave this behind
        c.execute("INSERT INTO hold (person_id, service_id, kind, placed_by, placed_at, reason) "
                  "VALUES (999, 999, 'admin', NULL, '2026-11-13T00:00:00Z', 'why')")
        c.commit()

    with pytest.raises(sqlite3.IntegrityError,
                       match=r"^the database has \d+ foreign key violations after migration 12; "
                             r"PRAGMA foreign_key_check lists them$"):
        Database.open(path)

    with contextlib.closing(sqlite3.connect(path)) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 11
        assert c.execute("SELECT count(*) FROM hold").fetchone() == (1,)


# Identity case (migration 0006) and shared identities (migration 0007) -------------------------------

def _make_db_at(path: Path, version: int) -> None:
    """A database at the schema the shipped migrations leave at `version`, with no runner involved."""
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as c:
        for step, sql in dbmod.load_migrations():
            if step <= version:
                c.executescript(f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version = {step};\nCOMMIT;")


def _add_identity_rows(path: Path, rows: list[tuple[int, str, str, str]]) -> None:
    with contextlib.closing(sqlite3.connect(path)) as c:
        for person_id in sorted({row[0] for row in rows}):
            c.execute("INSERT INTO person (id, ref, display_name, account_type, created_at) "
                      "VALUES (?, ?, 'P', 'child', '2026-11-13T00:00:00Z')", (person_id, f"ref-{person_id}"))
        c.executemany("INSERT INTO external_identity (person_id, service_slug, kind, value) VALUES (?, ?, ?, ?)", rows)
        c.commit()


def _indexes(conn: sqlite3.Connection) -> set[str]:
    return {r[1] for r in conn.execute("PRAGMA index_list(external_identity)")}


async def test_identity_case_migration_keeps_distinct_identities(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 5)
    _add_identity_rows(path, [(1, "minecraft", "java_name", "PlayerOne"), (2, "minecraft", "java_name", "Other"),
                              (2, "minecraft-bedrock", "bedrock_gamertag", "PlayerOne"),
                              (1, "steam", "steam_id", "1001")])

    database = Database.open(path)
    try:
        assert await database.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0]) == dbmod.LATEST_VERSION
        values = await database.run(lambda c: c.execute("SELECT value FROM external_identity ORDER BY id").fetchall())
        assert values == [("PlayerOne",), ("Other",), ("PlayerOne",), ("1001",)]
    finally:
        database.close()


async def test_identity_case_migration_on_a_colliding_database_fails_and_keeps_every_row(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 5)
    _add_identity_rows(path, [(1, "minecraft", "java_name", "PlayerOne"), (2, "minecraft", "java_name", "playerone")])

    with pytest.raises(sqlite3.IntegrityError, match="external_identity_case"):
        Database.open(path)

    with contextlib.closing(sqlite3.connect(path)) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 5
        rows = c.execute("SELECT value FROM external_identity ORDER BY id").fetchall()
        assert rows == [("PlayerOne",), ("playerone",)]


async def test_a_new_database_has_the_per_person_identity_index_and_not_the_old_ones(db: Database) -> None:
    indexes = await db.run(lambda c: _indexes(c))
    assert "external_identity_person" in indexes
    assert "external_identity_fluxer_user" in indexes
    assert "external_identity_case" not in indexes


# Shared identities (migration 0007) ----------------------------------------------------------------

def _insert(path: Path, row_id: int, person_id: int, slug: str, kind: str, value: str) -> None:
    with contextlib.closing(sqlite3.connect(path)) as c:
        c.execute("INSERT INTO external_identity (id, person_id, service_slug, kind, value) VALUES (?, ?, ?, ?, ?)",
                  (row_id, person_id, slug, kind, value))
        c.commit()


async def test_shared_identity_migration_keeps_every_row_and_its_id_on_a_v6_database(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 6)
    _add_identity_rows(path, [(1, "minecraft", "java_name", "PlayerOne"), (2, "minecraft", "java_name", "Other"),
                              (2, "steam", "steam_id", "1001"), (1, "fluxer", "fluxer_user_id", "2001")])
    with contextlib.closing(sqlite3.connect(path)) as c:
        before = c.execute("SELECT id, person_id, service_slug, kind, value FROM external_identity ORDER BY id")
        before_rows = before.fetchall()

    database = Database.open(path)
    try:
        assert await database.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0]) == dbmod.LATEST_VERSION
        after = await database.run(lambda c: c.execute(
            "SELECT id, person_id, service_slug, kind, value FROM external_identity ORDER BY id").fetchall())
        assert after == before_rows
        indexes = await database.run(_indexes)
        assert "external_identity_case" not in indexes
        assert {"external_identity_person", "external_identity_fluxer_user"} <= indexes
    finally:
        database.close()


async def test_shared_identity_migration_on_an_empty_v6_database(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 6)

    database = Database.open(path)
    try:
        assert await database.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0]) == dbmod.LATEST_VERSION
        assert await database.run(lambda c: c.execute("SELECT count(*) FROM external_identity").fetchone()[0]) == 0
    finally:
        database.close()


@pytest.mark.parametrize("value", ["PlayerOne", "playerone"])
async def test_after_the_shared_identity_migration_a_person_cannot_hold_an_identity_twice(tmp_path: Path,
                                                                                         value: str) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 6)
    _add_identity_rows(path, [(1, "minecraft", "java_name", "PlayerOne")])
    Database.open(path).close()

    with pytest.raises(sqlite3.IntegrityError):
        _insert(path, 99, 1, "minecraft", "java_name", value)


async def test_after_the_shared_identity_migration_two_people_may_hold_one_minecraft_name(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 6)
    _add_identity_rows(path, [(1, "minecraft", "java_name", "PlayerOne")])
    database = Database.open(path)
    database.close()

    _insert(path, 50, 2, "minecraft", "java_name", "playerone")
    _insert(path, 51, 2, "minecraft", "java_name", "Other")
    with contextlib.closing(sqlite3.connect(path)) as c:
        assert c.execute("SELECT count(*) FROM external_identity").fetchone()[0] == 3


async def test_after_the_shared_identity_migration_a_fluxer_user_id_stays_unique_across_people(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 6)
    _add_identity_rows(path, [(1, "fluxer", "fluxer_user_id", "2001")])
    database = Database.open(path)
    database.close()

    with pytest.raises(sqlite3.IntegrityError):
        _insert(path, 60, 2, "fluxer", "fluxer_user_id", "2001")


# Desired state keeps the pairs it stops sending (migration 0008) -----------------------------------------

def _add_desired_row(path: Path, person_id: int, desired: str, generation: int) -> None:
    with contextlib.closing(sqlite3.connect(path)) as c:
        c.execute("INSERT INTO service (id, slug, name, kind, adapter, auto_suspendable, url, retired, created_at) "
                  "VALUES (1, 'minecraft', 'Minecraft', 'game', 'minecraft', 1, NULL, 0, '2026-11-13T00:00:00Z')")
        c.execute("INSERT INTO desired_state (person_id, service_id, desired, generation, changed_at) "
                  "VALUES (?, 1, ?, ?, '2026-11-13T00:00:00Z')", (person_id, desired, generation))
        c.commit()


async def test_desired_state_migration_keeps_rows_and_marks_them_sent_on_a_v7_database(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 7)
    _add_identity_rows(path, [(1, "minecraft", "java_name", "PlayerOne")])
    _add_desired_row(path, 1, "suspended", 4)

    database = Database.open(path)
    try:
        assert await database.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0]) == dbmod.LATEST_VERSION
        rows = await database.run(lambda c: c.execute(
            "SELECT person_id, service_id, desired, generation, changed_at, sent FROM desired_state").fetchall())
        assert rows == [(1, 1, "suspended", 4, "2026-11-13T00:00:00Z", 1)]
    finally:
        database.close()


async def test_desired_state_migration_on_an_empty_v7_database(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 7)

    database = Database.open(path)
    try:
        assert await database.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0]) == dbmod.LATEST_VERSION
        assert await database.run(lambda c: c.execute("SELECT count(*) FROM desired_state").fetchone()[0]) == 0
        columns = await database.run(lambda c: [row[1] for row in c.execute("PRAGMA table_info(desired_state)")])
        assert "sent" in columns
    finally:
        database.close()


# Manual restores keep their pending state (migration 0009) ---------------------------------------------

def _add_manual_mark(path: Path, person_id: int) -> None:
    with contextlib.closing(sqlite3.connect(path)) as c:
        c.execute("INSERT INTO person (id, ref, display_name, account_type, created_at) "
                  "VALUES (?, ?, 'P', 'child', '2026-11-13T00:00:00Z')", (person_id, f"ref-{person_id}"))
        c.execute("INSERT INTO service (id, slug, name, kind, adapter, auto_suspendable, url, retired, created_at) "
                  "VALUES (1, 'abiotic', 'Abiotic', 'game', 'manual', 0, NULL, 0, '2026-11-13T00:00:00Z')")
        c.execute("INSERT INTO manual_suspension (person_id, service_id, marked_at, marked_by) "
                  "VALUES (?, 1, '2026-11-13T00:00:00Z', NULL)", (person_id,))
        c.commit()


async def test_manual_restore_migration_keeps_every_mark_with_no_restore_pending_on_a_v8_database(
        tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 8)
    _add_manual_mark(path, 1)

    database = Database.open(path)
    try:
        assert await database.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0]) == dbmod.LATEST_VERSION
        rows = await database.run(lambda c: c.execute(
            "SELECT person_id, service_id, marked_at, restore_pending_since FROM manual_suspension").fetchall())
        assert rows == [(1, 1, "2026-11-13T00:00:00Z", None)]
    finally:
        database.close()


# Revoked sessions (migration 0010) ------------------------------------------------------------------

async def test_revoked_session_migration_adds_both_tables_and_keeps_rows_on_a_v9_database(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 9)
    _add_manual_mark(path, 1)

    database = Database.open(path)
    try:
        assert await database.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0]) == dbmod.LATEST_VERSION
        tables = await database.run(lambda c: {row[0] for row in c.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")})
        assert {"revoked_session", "revoked_subject"} <= tables
        columns = await database.run(lambda c: [row[1] for row in c.execute("PRAGMA table_info(revoked_session)")])
        assert columns == ["sid", "revoked_at"]
        kept = await database.run(lambda c: c.execute("SELECT person_id FROM manual_suspension").fetchall())
        assert kept == [(1,)]
    finally:
        database.close()


# OIDC session tokens (migration 0011) ---------------------------------------------------------------

async def test_oidc_session_migration_adds_the_token_table_and_keeps_rows_on_a_v10_database(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 10)
    _add_manual_mark(path, 1)

    database = Database.open(path)
    try:
        assert await database.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0]) == dbmod.LATEST_VERSION
        columns = await database.run(lambda c: [row[1] for row in c.execute("PRAGMA table_info(oidc_session)")])
        assert columns == ["handle", "id_token", "created_at"]
        strict = await database.run(lambda c: c.execute(
            "SELECT strict FROM pragma_table_list WHERE name = 'oidc_session'").fetchone()[0])
        assert strict == 1
        kept = await database.run(lambda c: c.execute("SELECT person_id FROM manual_suspension").fetchall())
        assert kept == [(1,)]
    finally:
        database.close()


# Trait service kind (migration 0012) ----------------------------------------------------------------

def _add_service_references(path: Path) -> None:
    """Two services and one row in each table that refers to service(id), on a v11 database."""
    with contextlib.closing(sqlite3.connect(path)) as c:
        c.execute("INSERT INTO person (id, ref, display_name, account_type, created_at) "
                  "VALUES (1, 'ref-1', 'P', 'adult', '2026-11-13T00:00:00Z')")
        c.execute("INSERT INTO service (id, slug, name, kind, adapter, auto_suspendable, url, retired, created_at) "
                  "VALUES (1, 'minecraft', 'Minecraft', 'game', 'minecraft', 1, NULL, 0, '2026-11-13T00:00:00Z')")
        c.execute("INSERT INTO service (id, slug, name, kind, adapter, auto_suspendable, url, retired, created_at) "
                  "VALUES (2, 'console', 'Console', 'oidc', 'manual', 0, 'https://hallpass.invalid', 0, "
                  "'2026-11-13T00:00:01Z')")
        c.execute("INSERT INTO entitlement (service_id, subject_kind, subject, effect) "
                  "VALUES (1, 'type', 'adult', 'grant')")
        c.execute("INSERT INTO token (service_id, person_id, kind, label, value, hash, created_at) "
                  "VALUES (1, NULL, 'api_key', 'k', 'secret', NULL, '2026-11-13T00:00:00Z')")
        c.execute("INSERT INTO hold (person_id, service_id, kind, placed_by, placed_at, reason) "
                  "VALUES (1, 2, 'admin', NULL, '2026-11-13T00:00:00Z', 'why')")
        c.execute("INSERT INTO desired_state (person_id, service_id, desired, generation, changed_at) "
                  "VALUES (1, 1, 'allowed', 3, '2026-11-13T00:00:00Z')")
        c.execute("INSERT INTO manual_suspension (person_id, service_id, marked_at, marked_by) "
                  "VALUES (1, 1, '2026-11-13T00:00:00Z', NULL)")
        c.execute("INSERT INTO service_report (person_id, service_id, observed, detail, generation, reported_at) "
                  "VALUES (1, 1, 'allowed', NULL, 3, '2026-11-13T00:00:00Z')")
        c.execute("INSERT INTO service_unmanaged (service_id, count, reported_at) "
                  "VALUES (2, 2, '2026-11-13T00:00:00Z')")
        c.commit()


async def test_trait_kind_migration_keeps_every_service_and_every_reference_on_a_v11_database(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 11)
    _add_service_references(path)
    with contextlib.closing(sqlite3.connect(path)) as c:
        services_before = c.execute("SELECT * FROM service ORDER BY id").fetchall()

    database = Database.open(path)
    try:
        assert await database.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0]) == 12
        assert dbmod.LATEST_VERSION == 12
        services_after = await database.run(lambda c: c.execute("SELECT * FROM service ORDER BY id").fetchall())
        assert services_after == services_before
        assert await database.run(lambda c: c.execute("SELECT service_id, subject FROM entitlement").fetchall()) == [
            (1, "adult")]
        assert await database.run(lambda c: c.execute("SELECT service_id, value FROM token").fetchall()) == [
            (1, "secret")]
        assert await database.run(lambda c: c.execute("SELECT service_id, kind FROM hold").fetchall()) == [
            (2, "admin")]
        assert await database.run(lambda c: c.execute(
            "SELECT service_id, desired, generation FROM desired_state").fetchall()) == [(1, "allowed", 3)]
        assert await database.run(lambda c: c.execute(
            "SELECT person_id, service_id FROM manual_suspension").fetchall()) == [(1, 1)]
        assert await database.run(lambda c: c.execute(
            "SELECT person_id, service_id, observed FROM service_report").fetchall()) == [(1, 1, "allowed")]
        assert await database.run(lambda c: c.execute(
            "SELECT service_id, count FROM service_unmanaged").fetchall()) == [(2, 2)]
        assert await database.run(lambda c: c.execute("PRAGMA foreign_key_check").fetchall()) == []
    finally:
        database.close()


async def test_trait_kind_is_accepted_and_a_bogus_kind_is_refused_after_the_migration(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 11)
    Database.open(path).close()

    with contextlib.closing(sqlite3.connect(path)) as c:
        c.execute("INSERT INTO service (slug, name, kind, adapter, auto_suspendable, url, retired, created_at) "
                  "VALUES ('subadmin', 'Sub-admin', 'trait', 'fluxer_trait', 1, NULL, 0, '2026-11-13T00:00:00Z')")
        c.commit()
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("INSERT INTO service (slug, name, kind, adapter, auto_suspendable, url, retired, created_at) "
                      "VALUES ('bogus', 'Bogus', 'bogus', 'manual', 0, NULL, 0, '2026-11-13T00:00:00Z')")


async def test_deleting_a_service_still_cascades_after_the_trait_migration(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    _make_db_at(path, 11)
    _add_service_references(path)

    database = Database.open(path)
    try:
        await database.run(lambda c: c.execute("DELETE FROM service WHERE id = 1"))
        assert await database.run(lambda c: c.execute("SELECT count(*) FROM entitlement").fetchone()[0]) == 0
        assert await database.run(lambda c: c.execute("SELECT count(*) FROM token").fetchone()[0]) == 0
        assert await database.run(lambda c: c.execute("SELECT count(*) FROM desired_state").fetchone()[0]) == 0
        assert await database.run(lambda c: c.execute("SELECT count(*) FROM manual_suspension").fetchone()[0]) == 0
        assert await database.run(lambda c: c.execute("SELECT count(*) FROM service_report").fetchone()[0]) == 0
        assert await database.run(lambda c: c.execute("SELECT count(*) FROM service_unmanaged").fetchone()[0]) == 1
        await database.run(lambda c: c.execute("DELETE FROM service WHERE id = 2"))
        assert await database.run(lambda c: c.execute("SELECT count(*) FROM service_unmanaged").fetchone()[0]) == 0
    finally:
        database.close()


# Quarantine -----------------------------------------------------------------------------------------

async def test_garbage_db_is_quarantined_with_side_files(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "hallpass.db"
    path.write_bytes(b"not a database" * 100)
    path.with_name(path.name + "-wal").write_bytes(b"wal junk")
    path.with_name(path.name + "-shm").write_bytes(b"shm junk")
    path.with_name(path.name + "-journal").write_bytes(b"")

    with caplog.at_level(logging.ERROR):
        with pytest.raises(DatabaseRefused) as info:
            Database.open(path)

    assert info.value.reason == "quarantined"
    assert not path.exists()
    assert path.with_name("hallpass.db.corrupt").exists()
    assert path.with_name("hallpass.db.corrupt-wal").exists()
    assert path.with_name("hallpass.db.corrupt-shm").exists()
    assert path.with_name("hallpass.db.corrupt-journal").exists()
    assert not path.with_name("hallpass.db-wal").exists()
    assert not path.with_name("hallpass.db-journal").exists()
    records = [r for r in caplog.records if r.getMessage() == "db_quarantined"]
    assert records, "expected a db_quarantined record"
    assert all(str(tmp_path) not in r.getMessage() for r in caplog.records)


async def test_second_quarantine_uses_dot_corrupt_1_and_creates_no_db(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    path.write_bytes(b"first garbage" * 50)
    with pytest.raises(DatabaseRefused):
        Database.open(path)

    path.write_bytes(b"second garbage" * 50)
    with pytest.raises(DatabaseRefused) as info:
        Database.open(path)

    assert info.value.reason == "quarantined"
    assert path.with_name("hallpass.db.corrupt.1").exists()
    assert not path.exists()


async def test_integrity_failure_is_quarantined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "hallpass.db"
    Database.open(path).close()
    monkeypatch.setattr(dbmod, "_integrity_ok", lambda conn: False)

    with caplog.at_level(logging.ERROR):
        with pytest.raises(DatabaseRefused) as info:
            Database.open(path)

    assert info.value.reason == "quarantined"
    assert not path.exists()
    assert path.with_name("hallpass.db.corrupt").exists()
    assert any(r.getMessage() == "db_quarantined" for r in caplog.records)
    assert all(str(tmp_path) not in r.getMessage() for r in caplog.records)


async def test_no_reset_after_quarantine_while_file_is_missing(tmp_path: Path,
                                                               caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "hallpass.db"
    path.write_bytes(b"garbage" * 100)
    with pytest.raises(DatabaseRefused):
        Database.open(path)

    with caplog.at_level(logging.ERROR):
        with pytest.raises(DatabaseRefused) as info:
            Database.open(path)

    assert info.value.reason == "quarantined"
    assert not path.exists()
    assert any(r.getMessage() == "db_quarantine_pending" for r in caplog.records)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file permissions")
async def test_unreadable_db_is_unavailable_not_quarantined(tmp_path: Path,
                                                            caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "hallpass.db"
    Database.open(path).close()
    path.chmod(0o000)
    try:
        with caplog.at_level(logging.ERROR):
            with pytest.raises(DatabaseRefused) as info:
                Database.open(path)
        assert info.value.reason == "unavailable"
        assert path.exists()
        assert list(tmp_path.glob("hallpass.db.corrupt*")) == []
        assert any(r.getMessage() == "db_unavailable" for r in caplog.records)
    finally:
        path.chmod(0o600)


# Newer schema --------------------------------------------------------------------------------------

async def test_newer_schema_is_refused_and_untouched(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "hallpass.db"
    with contextlib.closing(sqlite3.connect(path)) as c:
        c.execute("CREATE TABLE future(x)")
        c.execute("PRAGMA user_version = 99")
        c.commit()
    before_bytes = path.read_bytes()
    before_mtime = path.stat().st_mtime_ns

    with caplog.at_level(logging.ERROR):
        with pytest.raises(DatabaseRefused) as info:
            Database.open(path)

    assert info.value.reason == "schema_newer"
    assert path.read_bytes() == before_bytes
    assert path.stat().st_mtime_ns == before_mtime
    assert list(tmp_path.glob("hallpass.db.corrupt*")) == []
    assert list(tmp_path.glob("hallpass.db.pre-v*")) == []
    assert any(r.getMessage() == "db_schema_newer" for r in caplog.records)


# run() transaction semantics -----------------------------------------------------------------------

async def test_run_rolls_back_when_fn_raises(db: Database) -> None:
    def insert_then_fail(c: sqlite3.Connection) -> None:
        _insert_group(c, 1)
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await db.run(insert_then_fail)

    assert await db.run(lambda c: c.execute("SELECT COUNT(*) FROM grp").fetchone()[0]) == 0


async def test_concurrent_runs_both_complete_serialised(db: Database) -> None:
    def insert(group_id: int):
        def fn(c: sqlite3.Connection) -> int:
            _insert_group(c, group_id)
            return group_id
        return fn

    results = await asyncio.wait_for(asyncio.gather(db.run(insert(1)), db.run(insert(2))), timeout=10)

    assert sorted(results) == [1, 2]
    assert await db.run(lambda c: c.execute("SELECT COUNT(*) FROM grp").fetchone()[0]) == 2


# Unwritable files, lock contention, hot journals, side effects --------------------------------------

requires_permissions = pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                                          reason="root ignores file permissions")


def _add_pending_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    real = dbmod.load_migrations()
    n = len(real)
    monkeypatch.setattr(dbmod, "load_migrations", lambda: real + [(n + 1, "CREATE TABLE extra(x TEXT) STRICT;")])
    monkeypatch.setattr(dbmod, "LATEST_VERSION", n + 1)


def _unavailable_codes(caplog: pytest.LogCaptureFixture) -> list[object]:
    return [r.hallpass_fields.get("code") for r in caplog.records if r.getMessage() == "db_unavailable"]


@requires_permissions
async def test_read_only_db_file_is_unavailable_and_untouched(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "hallpass.db"
    Database.open(path).close()
    before = path.read_bytes()
    path.chmod(0o444)
    try:
        with caplog.at_level(logging.ERROR):
            with pytest.raises(DatabaseRefused) as info:
                Database.open(path)
        assert info.value.reason == "unavailable"
        assert path.read_bytes() == before
        assert list(tmp_path.glob("hallpass.db.corrupt*")) == []
        assert _unavailable_codes(caplog) == ["SQLITE_READONLY"]
    finally:
        path.chmod(0o600)


@requires_permissions
async def test_db_in_read_only_directory_is_unavailable_and_untouched(tmp_path: Path) -> None:
    folder = tmp_path / "ro"
    folder.mkdir()
    path = folder / "hallpass.db"
    Database.open(path).close()
    before = path.read_bytes()
    folder.chmod(0o555)
    try:
        with pytest.raises(DatabaseRefused) as info:
            Database.open(path)
        assert info.value.reason == "unavailable"
        assert path.read_bytes() == before
        assert list(folder.glob("hallpass.db.corrupt*")) == []
    finally:
        folder.chmod(0o755)


@requires_permissions
async def test_refused_open_on_read_only_file_creates_no_side_files(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    Database.open(path).close()
    path.chmod(0o444)
    try:
        with pytest.raises(DatabaseRefused) as info:
            Database.open(path)
        assert info.value.reason == "unavailable"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["hallpass.db"]
    finally:
        path.chmod(0o600)


@requires_permissions
async def test_fixing_only_the_db_mode_lets_the_next_start_succeed(tmp_path: Path) -> None:
    path = tmp_path / "hallpass.db"
    Database.open(path).close()
    path.chmod(0o444)
    try:
        with pytest.raises(DatabaseRefused):
            Database.open(path)
    finally:
        path.chmod(0o600)
    reopened = Database.open(path)
    try:
        assert await reopened.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0]) == dbmod.LATEST_VERSION
    finally:
        reopened.close()


@requires_permissions
async def test_missing_db_in_read_only_directory_is_unavailable_and_nothing_is_created(
        tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    folder = tmp_path / "ro"
    folder.mkdir()
    path = folder / "hallpass.db"
    folder.chmod(0o555)
    try:
        with caplog.at_level(logging.ERROR):
            with pytest.raises(DatabaseRefused) as info:
                Database.open(path)
        assert info.value.reason == "unavailable"
        assert list(folder.iterdir()) == []
        assert _unavailable_codes(caplog) == ["SQLITE_READONLY"]
    finally:
        folder.chmod(0o755)


@requires_permissions
@pytest.mark.parametrize("mode", [0o600, 0o300], ids=["no-search-bit", "no-read-bit"])
@pytest.mark.parametrize("existing", [False, True], ids=["missing-db", "existing-db"])
async def test_data_dir_without_read_or_search_bit_is_unavailable_and_untouched(
        tmp_path: Path, caplog: pytest.LogCaptureFixture, mode: int, existing: bool) -> None:
    folder = tmp_path / "data"
    folder.mkdir()
    path = folder / "hallpass.db"
    if existing:
        Database.open(path).close()
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    folder.chmod(mode)
    try:
        with caplog.at_level(logging.ERROR):
            with pytest.raises(DatabaseRefused) as info:
                Database.open(path)
        assert info.value.reason == "unavailable"
        assert _unavailable_codes(caplog) == ["SQLITE_CANTOPEN"]
    finally:
        folder.chmod(0o755)
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before


@requires_permissions
async def test_unreadable_data_dir_does_not_hide_a_quarantined_db(tmp_path: Path) -> None:
    # without the read bit the .corrupt* glob sees nothing; the open must refuse rather than create an empty DB
    folder = tmp_path / "data"
    folder.mkdir()
    (folder / "hallpass.db.corrupt").write_bytes(b"quarantined")
    folder.chmod(0o300)
    try:
        with pytest.raises(DatabaseRefused) as info:
            Database.open(folder / "hallpass.db")
        assert info.value.reason == "unavailable"
    finally:
        folder.chmod(0o755)
    assert sorted(p.name for p in folder.iterdir()) == ["hallpass.db.corrupt"]


@requires_permissions
async def test_missing_data_dir_under_unwritable_parent_is_unavailable(
        tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    parent.chmod(0o500)
    try:
        with caplog.at_level(logging.ERROR):
            with pytest.raises(DatabaseRefused) as info:
                Database.open(parent / "data" / "hallpass.db")
        assert info.value.reason == "unavailable"
        assert _unavailable_codes(caplog) == ["SQLITE_CANTOPEN"]
    finally:
        parent.chmod(0o755)
    assert list(parent.iterdir()) == []


@pytest.mark.parametrize("pending", [False, True])
async def test_write_lock_held_by_another_connection_is_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                    caplog: pytest.LogCaptureFixture,
                                                                    pending: bool) -> None:
    path = tmp_path / "hallpass.db"
    Database.open(path).close()
    if pending:
        _add_pending_migration(monkeypatch)
    monkeypatch.setattr(dbmod, "BUSY_TIMEOUT_SECONDS", 0.1)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with caplog.at_level(logging.ERROR):
            with pytest.raises(DatabaseRefused) as info:
                Database.open(path)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert info.value.reason == "unavailable"
    assert _unavailable_codes(caplog) == ["SQLITE_BUSY"]


async def test_migration_lock_failure_maps_to_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                          caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "hallpass.db"
    Database.open(path).close()
    _add_pending_migration(monkeypatch)
    monkeypatch.setattr(dbmod, "BUSY_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(dbmod, "_write_probe", lambda conn: None)   # reach the migration's own write lock
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with caplog.at_level(logging.ERROR):
            with pytest.raises(DatabaseRefused) as info:
                Database.open(path)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert info.value.reason == "unavailable"
    assert _unavailable_codes(caplog) == ["SQLITE_BUSY"]


async def test_hot_rollback_journal_is_unavailable_and_not_quarantined(tmp_path: Path) -> None:
    """A rollback-journal DB left mid-transaction by a crash: a read-only inspect cannot roll the journal back."""
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    live = live_dir / "hallpass.db"
    with contextlib.closing(sqlite3.connect(live)) as c:
        c.execute("PRAGMA journal_mode = DELETE")
        c.execute("CREATE TABLE t(x)")
        c.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(50)])
        c.commit()
    writer = sqlite3.connect(live, isolation_level=None)
    writer.execute("PRAGMA cache_size = 1")          # small cache: pages spill into the DB file mid-transaction
    writer.execute("BEGIN IMMEDIATE")
    writer.executemany("INSERT INTO t VALUES (?)", [("x" * 1000,) for _ in range(500)])
    crashed = tmp_path / "crashed"
    crashed.mkdir()
    path = crashed / "hallpass.db"
    path.write_bytes(live.read_bytes())
    path.with_name("hallpass.db-journal").write_bytes(live.with_name("hallpass.db-journal").read_bytes())
    writer.execute("ROLLBACK")
    writer.close()

    with pytest.raises(DatabaseRefused) as info:
        Database.open(path)

    assert info.value.reason == "unavailable"
    assert list(crashed.glob("hallpass.db.corrupt*")) == []
    assert path.with_name("hallpass.db-journal").exists()


async def test_connect_closes_the_connection_when_setup_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def spy(*args, **kwargs) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    def failing_probe(conn: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("simulated failure after the PRAGMAs")

    monkeypatch.setattr(dbmod.sqlite3, "connect", spy)
    monkeypatch.setattr(dbmod, "_write_probe", failing_probe)
    with pytest.raises(sqlite3.OperationalError):
        Database._connect(tmp_path / "hallpass.db")

    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")                # closed: the failed setup did not leak it


async def test_backup_directory_is_fsynced_after_the_backup_is_written(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "hallpass.db"
    _make_legacy_v0(path)
    backup = path.with_name(path.name + ".pre-v1")
    real_fsync_dir = dbmod.fsync_dir
    seen: list[tuple[Path, bool]] = []

    def recording_fsync_dir(directory: Path) -> None:
        seen.append((directory, backup.exists()))
        real_fsync_dir(directory)

    monkeypatch.setattr(dbmod, "fsync_dir", recording_fsync_dir)
    Database.open(path).close()

    assert (tmp_path, True) in seen


async def test_checkpoint_truncates_the_wal(db: Database, tmp_path: Path) -> None:
    wal = tmp_path / "d" / "hallpass.db-wal"
    await db.run(lambda c: _insert_group(c, 1))
    await db.run(lambda c: c.execute("DELETE FROM grp"))
    assert wal.stat().st_size > 0
    await db.checkpoint()
    assert wal.stat().st_size == 0
