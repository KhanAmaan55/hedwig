"""The startup gate and the install it serves (HRD-01, docs/30 §4).

Every start passes the same three steps — is the file sound, is it from this version or an
older one, then migrate — and refuses with a remedy rather than guessing. These tests drive the
real gate against real files: corrupted bytes, a schema from the future, and databases left at
earlier schemas the way an upgrade finds them.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import tomllib
from datetime import date
from pathlib import Path

import pytest
from typer.testing import CliRunner

import hedwig
from hedwig.api.app import create_app_from_env
from hedwig.cli import app
from hedwig.core import config as config_module
from hedwig.core.clock import FakeClock
from hedwig.core.config import Config, RuntimeConfig, load_config
from hedwig.core.store import (
    Database,
    DatabaseCorruptError,
    MigrationError,
    MigrationRunner,
    SchemaTooNewError,
    open_database,
)
from hedwig.core.store.backups import check, restore
from hedwig.core.store.migrations import schema_version
from hedwig.doctor import run_checks
from hedwig.wiring import MIGRATIONS_DIR, build_container

CLOCK = "2026-12-18T09:00:00+00:00"
NEWEST = len(list(MIGRATIONS_DIR.glob("*.sql")))


def _migrated(path: Path, *, up_to: int | None = None, scratch: Path | None = None) -> Database:
    """A database at schema `up_to` (all of them by default), made by the real runner."""
    directory = MIGRATIONS_DIR
    if up_to is not None:
        assert scratch is not None
        directory = scratch / f"migrations-{up_to}"
        directory.mkdir()
        for script in sorted(MIGRATIONS_DIR.glob("*.sql"))[:up_to]:
            shutil.copy(script, directory)
    database = Database(path)
    MigrationRunner(database, directory, clock=FakeClock(CLOCK)).run()
    return database


def _damage(path: Path) -> None:
    """Overwrite the cell pointers of a page near the end of the file: structural damage that
    `quick_check` reports, as a failing disk or an interrupted copy would leave it."""
    database = sqlite3.connect(path)
    database.execute("CREATE TABLE filler (id INTEGER PRIMARY KEY, text TEXT)")
    database.executemany(
        "INSERT INTO filler (text) VALUES (?)", [(f"line {i:06d} " * 4,) for i in range(3000)]
    )
    database.commit()
    database.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    database.close()
    page = 4096
    pages = path.stat().st_size // page
    with path.open("r+b") as file:
        file.seek(page * (pages - 3) + 8)
        file.write(b"\xff" * 64)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _contents(path: Path) -> list[str]:
    """Every table and row, as SQL. Opening a WAL database moves SQLite's own header counters,
    so "untouched" means the same schema and rows, not the same bytes."""
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return list(connection.iterdump())
    finally:
        connection.close()


# -- 1. Is the file sound? ---------------------------------------------------------------------


def test_a_new_database_is_created_and_migrated_once(tmp_path: Path) -> None:
    database = Database(tmp_path / "hedwig.db")

    first = open_database(database, MIGRATIONS_DIR, clock=FakeClock(CLOCK), backups_dir=tmp_path)
    again = open_database(database, MIGRATIONS_DIR, clock=FakeClock(CLOCK), backups_dir=tmp_path)

    assert len(first) == NEWEST
    assert again == []


def test_a_damaged_database_is_refused_and_the_newest_sound_backup_named(tmp_path: Path) -> None:
    live = tmp_path / "hedwig.db"
    backups = tmp_path / "backups"
    backups.mkdir()
    database = _migrated(live)
    database.backup_to(backups / "hedwig-2026-12-16.db")
    database.backup_to(backups / "hedwig-2026-12-17.db")
    database.close()
    broken = backups / "hedwig-2026-12-18.db"
    broken.write_bytes(b"this is not a database" * 200)  # newest, but not sound: skipped
    os.utime(backups / "hedwig-2026-12-16.db", (1, 1))
    _damage(live)
    before = _digest(live)

    with pytest.raises(DatabaseCorruptError) as refused:
        open_database(Database(live), MIGRATIONS_DIR, clock=FakeClock(CLOCK), backups_dir=backups)

    assert "hedwig restore hedwig-2026-12-17.db" in refused.value.message
    assert refused.value.detail["backup"] == "hedwig-2026-12-17.db"
    assert len(refused.value.detail["problems"]) <= 2, "the first lines, not SQLite's whole report"
    assert _digest(live) == before, "a damaged file is never repaired in place"


def test_a_file_that_is_not_a_database_is_refused_too(tmp_path: Path) -> None:
    live = tmp_path / "hedwig.db"
    live.write_bytes(b"\x00garbage" * 1000)

    with pytest.raises(DatabaseCorruptError) as refused:
        open_database(Database(live), MIGRATIONS_DIR, clock=FakeClock(CLOCK), backups_dir=None)

    assert "cannot be read" in refused.value.message
    assert "No sound backup was found" in refused.value.message


def test_the_restore_the_gate_recommends_works_on_the_damaged_file(tmp_path: Path) -> None:
    live = tmp_path / "hedwig.db"
    backups = tmp_path / "backups"
    backups.mkdir()
    database = _migrated(live)
    database.backup_to(backups / "hedwig-2026-12-17.db")
    database.close()
    _damage(live)
    damaged = _digest(live)

    kept = restore(backups / "hedwig-2026-12-17.db", live, stamp="20261218T090000")

    assert kept == backups / "damaged-20261218T090000.db"
    assert _digest(kept) == damaged, "the damaged file is moved aside as it was"
    assert check(live) == "", "the backup is in place"
    assert Database(live).quick_check() == []


# -- 2. Is it from this version or an older one? -----------------------------------------------


def test_a_database_from_a_newer_hedwig_is_refused_untouched(tmp_path: Path) -> None:
    live = tmp_path / "hedwig.db"
    backups = tmp_path / "backups"
    database = _migrated(live)
    database.execute(
        "INSERT INTO schema_migration (version, name, checksum, applied_at) "
        "VALUES (?, 'from_the_future', 'x', ?)",
        (NEWEST + 1, CLOCK),
    )
    database.close()  # the last connection out folds the WAL into the file
    before = _contents(live)
    reopened = Database(live)

    with pytest.raises(SchemaTooNewError) as refused:
        open_database(reopened, MIGRATIONS_DIR, clock=FakeClock(CLOCK), backups_dir=backups)
    reopened.close()

    assert f"schema version {NEWEST + 1}" in refused.value.message
    assert f"only knows up to {NEWEST}" in refused.value.message
    assert _contents(live) == before
    assert not backups.exists(), "refused before any backup or write"


def test_a_refused_file_in_the_older_journal_mode_keeps_every_byte(tmp_path: Path) -> None:
    # A restored backup is in rollback-journal mode. A writable connection would switch it to
    # WAL on open, rewriting the header, before the gate could refuse it.
    live = tmp_path / "hedwig.db"
    _migrated(live).close()
    raw = sqlite3.connect(live)
    raw.execute("PRAGMA journal_mode = DELETE")
    raw.execute(
        "INSERT INTO schema_migration (version, name, checksum, applied_at) "
        "VALUES (?, 'from_the_future', 'x', ?)",
        (NEWEST + 1, CLOCK),
    )
    raw.commit()
    raw.close()
    before = _digest(live)

    with pytest.raises(SchemaTooNewError):
        open_database(Database(live), MIGRATIONS_DIR, clock=FakeClock(CLOCK), backups_dir=None)

    assert _digest(live) == before


def test_a_container_built_without_migrating_still_refuses_a_newer_schema(
    tmp_path: Path,
) -> None:
    live = tmp_path / "hedwig.db"
    database = _migrated(live)
    database.execute(
        "INSERT INTO schema_migration (version, name, checksum, applied_at) "
        "VALUES (?, 'from_the_future', 'x', ?)",
        (NEWEST + 1, CLOCK),
    )

    with pytest.raises(SchemaTooNewError):
        build_container(
            load_config(runtime={"data_dir": str(tmp_path)}), database=database, migrate=False
        )
    database.close()


# -- 3. Migrate: an upgrade from wherever the user's database was left -------------------------


def test_a_migration_that_fails_halfway_leaves_nothing_behind(tmp_path: Path) -> None:
    # `executescript` commits an open transaction before it runs; each file must still be
    # all or nothing, or the next start fails on what the failed one left (review of PR 3).
    migrations = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS_DIR, migrations)
    broken = migrations / f"{NEWEST + 1:04d}_halfway.sql"
    broken.write_text("CREATE TABLE halfway (id TEXT);\nCREATE TABLE halfway (id TEXT);\n")
    database = Database(tmp_path / "hedwig.db")
    runner = MigrationRunner(database, migrations, clock=FakeClock(CLOCK))

    with pytest.raises(MigrationError, match="rolled back"):
        runner.run()

    assert database.query_one("SELECT name FROM sqlite_master WHERE name = 'halfway'") is None
    assert schema_version(database) == NEWEST, "the files before it stay applied"
    broken.write_text("CREATE TABLE halfway (id TEXT);\n")
    assert [m.version for m in runner.run()] == [NEWEST + 1], "and the next start succeeds"
    database.close()


@pytest.mark.parametrize("left_at", [1, 9, NEWEST - 4, NEWEST - 1])
def test_an_older_database_is_backed_up_then_brought_up_to_date(
    tmp_path: Path, left_at: int
) -> None:
    live = tmp_path / "hedwig.db"
    backups = tmp_path / "backups"
    _migrated(live, up_to=left_at, scratch=tmp_path).close()

    database = Database(live)
    applied = open_database(database, MIGRATIONS_DIR, clock=FakeClock(CLOCK), backups_dir=backups)

    assert [m.version for m in applied] == list(range(left_at + 1, NEWEST + 1))
    (copy,) = backups.glob("pre-*.db")
    assert copy.name.startswith(f"pre-{left_at + 1:04d}-")
    kept = sqlite3.connect(copy)
    assert kept.execute("SELECT MAX(version) FROM schema_migration").fetchone()[0] == left_at
    kept.close()
    assert database.quick_check() == []
    database.close()


# -- The edges that report the gate ------------------------------------------------------------


def test_serve_ends_with_the_remedy_not_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEDWIG_RUNTIME__DATA_DIR", str(tmp_path))
    (tmp_path / "hedwig.db").write_bytes(b"\x00garbage" * 1000)

    with pytest.raises(SystemExit) as stopped:
        create_app_from_env()

    assert str(stopped.value.code).startswith("HEDWIG did not start. The database failed")


def test_the_doctor_fails_a_database_from_a_newer_hedwig(tmp_path: Path) -> None:
    config = load_config(runtime={"data_dir": str(tmp_path)}, api={"port": 9})
    database = _migrated(config.database_path)
    database.execute(
        "INSERT INTO schema_migration (version, name, checksum, applied_at) "
        "VALUES (?, 'from_the_future', 'x', ?)",
        (NEWEST + 1, CLOCK),
    )
    database.close()

    findings = {
        f.name: f for f in run_checks(config, migrations=MIGRATIONS_DIR, today=date(2026, 12, 18))
    }

    assert findings["schema"].status == "fail"
    assert "newer HEDWIG" in findings["schema"].detail
    assert "hedwig restore" in findings["schema"].fix


def test_version_reports_the_build_and_the_database(tmp_path: Path) -> None:
    env = {"HEDWIG_RUNTIME__DATA_DIR": str(tmp_path)}

    empty = CliRunner().invoke(app, ["--version"], env=env)
    _migrated(tmp_path / "hedwig.db", up_to=9, scratch=tmp_path).close()
    behind = CliRunner().invoke(app, ["version"], env=env)

    assert empty.exit_code == 0
    assert f"hedwig {hedwig.__version__}" in empty.output
    assert f"schema   {NEWEST} (this build)" in empty.output
    assert "database none yet" in empty.output
    assert f"database 9 ({NEWEST - 9} to apply at next start)" in behind.output
    assert not (tmp_path / "backups").exists(), "reading the version never migrates"


# -- What an installed wheel needs -------------------------------------------------------------


def test_the_default_data_folder_is_in_the_home_folder_with_no_config_file() -> None:
    # An installed copy has no hedwig.toml; the default must still expand.
    assert RuntimeConfig().data_dir == Path.home() / ".hedwig"


def test_a_data_folder_named_with_uri_characters_is_read_where_it_is(tmp_path: Path) -> None:
    folder = tmp_path / "notes #1? yes"
    _migrated(folder / "hedwig.db").close()
    env = {"HEDWIG_RUNTIME__DATA_DIR": str(folder)}

    shown = CliRunner().invoke(app, ["version"], env=env)

    assert f"database {NEWEST}" in shown.output, shown.output
    assert sorted(p.name for p in tmp_path.iterdir()) == [folder.name], "no stray file opened"


def test_the_schema_ships_inside_the_package() -> None:
    assert MIGRATIONS_DIR.parent == Path(hedwig.__file__).resolve().parent
    assert NEWEST > 0


def test_the_checked_in_config_only_restates_the_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """An installed copy has no `config/hedwig.toml`; it must behave the same without it."""
    checked_in = tomllib.loads((config_module.CONFIG_DIR / "hedwig.toml").read_text("utf-8"))
    monkeypatch.setattr(config_module, "CONFIG_DIR", Path("/nonexistent"))
    for name in [k for k in os.environ if k.startswith("HEDWIG_")]:
        monkeypatch.delenv(name)
    defaults = Config().model_dump(mode="json")

    def differences(file: dict[str, object], code: dict[str, object], at: str = "") -> list[str]:
        found: list[str] = []
        for key, value in file.items():
            if isinstance(value, dict):
                inner = code.get(key)
                found += differences(value, inner if isinstance(inner, dict) else {}, f"{at}{key}.")
            elif code.get(key) != value and not (
                isinstance(value, str)
                and value.startswith("~")
                and code.get(key) == str(Path(value).expanduser())
            ):  # a "~" path is read expanded, from the file or from the default alike
                found.append(f"{at}{key}: file {value!r}, code {code.get(key)!r}")
        return found

    assert differences(checked_in, defaults) == []
