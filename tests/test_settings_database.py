import sqlite3
from pathlib import Path

import pytest

from bot.utils.database import SettingsDatabaseManager


def _create_legacy_database(db_path: Path) -> None:
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE server_settings (
                server_id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL,
                role_id INTEGER,
                post_time TEXT DEFAULT '00:00',
                timezone TEXT DEFAULT 'UTC',
                language TEXT NOT NULL DEFAULT 'zh-TW',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.executemany(
            """
            INSERT INTO server_settings
                (server_id, channel_id, role_id, post_time, timezone, language)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (1, 101, 201, "08:00", "Asia/Taipei", "zh-TW"),
                (2, 102, None, "09:30", "UTC+8", "en-US"),
            ],
        )


def _table_columns(db_path: Path, table_name: str) -> set[str]:
    with sqlite3.connect(db_path) as connection:
        return {row[1] for row in connection.execute(f'PRAGMA table_info("{table_name}")')}


def test_daily_push_crud_is_independent_per_source(tmp_path):
    manager = SettingsDatabaseManager(tmp_path / "settings.sqlite")

    assert manager.set_daily_push(1, "leetcode.com", 101, 201, "08:00", "Asia/Taipei")
    assert manager.set_daily_push(1, "sheep", 102, None, "09:00", "UTC")
    assert manager.set_daily_push(1, "0x3f", 103, 203, "10:00", "UTC+8")
    assert manager.set_daily_push(1, "sheep", 202, 302, "11:00", "Asia/Tokyo")

    pushes = manager.get_daily_pushes(1)

    assert [push["source"] for push in pushes] == ["leetcode.com", "sheep", "0x3f"]
    assert manager.get_daily_push(1, "leetcode.com")["channel_id"] == 101
    assert manager.get_daily_push(1, "0x3f")["channel_id"] == 103
    assert manager.get_daily_push(1, "sheep") == {
        "server_id": 1,
        "source": "sheep",
        "channel_id": 202,
        "role_id": 302,
        "post_time": "11:00",
        "timezone": "Asia/Tokyo",
    }


def test_daily_push_creation_ensures_default_guild_language(tmp_path):
    manager = SettingsDatabaseManager(tmp_path / "settings.sqlite")

    assert manager.set_daily_push(7, "sheep", 700)

    assert manager.get_server_settings(7) == {"server_id": 7, "language": "zh-TW"}
    assert manager.set_server_language(7, "en-US")
    assert manager.get_server_settings(7) == {"server_id": 7, "language": "en-US"}
    assert manager.get_daily_push(7, "sheep")["channel_id"] == 700


def test_daily_push_rejects_unsupported_source(tmp_path):
    manager = SettingsDatabaseManager(tmp_path / "settings.sqlite")

    with pytest.raises(ValueError, match="Unsupported daily push source"):
        manager.set_daily_push(1, "unknown", 100)


def test_delete_daily_push_and_server_reset_are_scoped(tmp_path):
    manager = SettingsDatabaseManager(tmp_path / "settings.sqlite")
    manager.set_daily_push(1, "leetcode.com", 101)
    manager.set_daily_push(1, "sheep", 102)

    assert manager.delete_daily_push(1, "sheep")
    assert manager.get_daily_push(1, "sheep") is None
    assert manager.get_daily_push(1, "leetcode.com") is not None
    assert manager.get_server_settings(1) is not None

    assert manager.delete_server_settings(1)
    assert manager.get_server_settings(1) is None
    assert manager.get_daily_pushes(1) == []


def test_get_all_daily_pushes_includes_joined_language(tmp_path):
    manager = SettingsDatabaseManager(tmp_path / "settings.sqlite")
    manager.set_server_language(1, "en-US")
    manager.set_daily_push(1, "leetcode.com", 101)
    manager.set_daily_push(2, "sheep", 202)

    assert manager.get_all_daily_pushes() == [
        {
            "server_id": 1,
            "source": "leetcode.com",
            "channel_id": 101,
            "role_id": None,
            "post_time": "00:00",
            "timezone": "UTC",
            "language": "en-US",
        },
        {
            "server_id": 2,
            "source": "sheep",
            "channel_id": 202,
            "role_id": None,
            "post_time": "00:00",
            "timezone": "UTC",
            "language": "zh-TW",
        },
    ]


def test_legacy_database_is_backed_up_and_migrated(tmp_path):
    db_path = tmp_path / "legacy.sqlite"
    _create_legacy_database(db_path)

    manager = SettingsDatabaseManager(db_path)

    backups = list(tmp_path.glob("legacy.sqlite.*.pre-push-redesign.bak"))
    assert len(backups) == 1
    assert _table_columns(db_path, "server_settings") == {
        "server_id",
        "language",
        "created_at",
        "updated_at",
    }
    assert "daily_push_settings" in {
        row[0] for row in sqlite3.connect(db_path).execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert manager.get_server_settings(2) == {"server_id": 2, "language": "en-US"}
    assert manager.get_daily_push(1, "leetcode.com") == {
        "server_id": 1,
        "source": "leetcode.com",
        "channel_id": 101,
        "role_id": 201,
        "post_time": "08:00",
        "timezone": "Asia/Taipei",
    }
    assert manager.get_daily_push(2, "leetcode.com")["channel_id"] == 102

    with sqlite3.connect(backups[0]) as backup:
        assert backup.execute("SELECT COUNT(*) FROM server_settings").fetchone()[0] == 2
        assert "channel_id" in {row[1] for row in backup.execute("PRAGMA table_info(server_settings)")}


def test_normalized_database_startup_is_idempotent(tmp_path):
    db_path = tmp_path / "settings.sqlite"
    manager = SettingsDatabaseManager(db_path)
    manager.set_daily_push(1, "sheep", 101)

    SettingsDatabaseManager(db_path)

    assert list(tmp_path.glob("settings.sqlite.*.pre-push-redesign.bak")) == []
    assert manager.get_daily_push(1, "sheep")["channel_id"] == 101


def test_legacy_migration_validation_failure_rolls_back(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.sqlite"
    _create_legacy_database(db_path)

    def fail_validation(self, connection, expected_count):
        raise RuntimeError("injected migration validation failure")

    monkeypatch.setattr(SettingsDatabaseManager, "_validate_legacy_migration", fail_validation)

    with pytest.raises(RuntimeError, match="injected migration validation failure"):
        SettingsDatabaseManager(db_path)

    assert "channel_id" in _table_columns(db_path, "server_settings")
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM server_settings").fetchone()[0] == 2
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'daily_push_settings'"
            ).fetchone()
            is None
        )
    assert len(list(tmp_path.glob("legacy.sqlite.*.pre-push-redesign.bak"))) == 1


def test_legacy_migration_recreates_preexisting_daily_push_table_without_dangling_fk(tmp_path):
    db_path = tmp_path / "legacy-with-precreated-push.sqlite"
    _create_legacy_database(db_path)

    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE daily_push_settings (
                server_id INTEGER NOT NULL,
                source TEXT NOT NULL CHECK (source IN ('leetcode.com', 'sheep', '0x3f')),
                channel_id INTEGER NOT NULL,
                role_id INTEGER,
                post_time TEXT NOT NULL DEFAULT '00:00',
                timezone TEXT NOT NULL DEFAULT 'UTC',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (server_id, source),
                FOREIGN KEY (server_id) REFERENCES server_settings(server_id) ON DELETE CASCADE
            )
            """
        )
        connection.execute("INSERT INTO daily_push_settings (server_id, source, channel_id) VALUES (1, 'sheep', 999)")

    manager = SettingsDatabaseManager(db_path)

    assert manager.get_daily_push(1, "leetcode.com")["channel_id"] == 101
    assert manager.get_daily_push(1, "sheep")["channel_id"] == 999
    assert manager.set_daily_push(2, "0x3f", 202)
    assert manager.get_daily_push(2, "0x3f")["channel_id"] == 202
    assert manager.delete_server_settings(1)
    assert manager.get_daily_pushes(1) == []


def test_connect_closes_sqlite_connection_after_context_exit(tmp_path):
    manager = SettingsDatabaseManager(tmp_path / "conn.sqlite")

    with manager._connect() as connection:
        assert connection.execute("SELECT 1").fetchone()[0] == 1

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connection.execute("SELECT 1")


def test_concurrent_legacy_database_startup_skips_redundant_migration(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    db_path = tmp_path / "concurrent-legacy.sqlite"
    _create_legacy_database(db_path)

    both_detected = Barrier(2)
    first_committed = Event()

    class FirstStart(SettingsDatabaseManager):
        def _migrate_legacy_server_settings(self, connection):
            both_detected.wait(timeout=5)
            super()._migrate_legacy_server_settings(connection)
            first_committed.set()

    class SecondStart(SettingsDatabaseManager):
        def _migrate_legacy_server_settings(self, connection):
            both_detected.wait(timeout=5)
            assert first_committed.wait(timeout=5)
            super()._migrate_legacy_server_settings(connection)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(FirstStart, db_path)
        second = pool.submit(SecondStart, db_path)
        first_manager = first.result(timeout=10)
        second_manager = second.result(timeout=10)

    assert first_manager.get_daily_push(1, "leetcode.com")["channel_id"] == 101
    assert second_manager.get_daily_push(2, "leetcode.com")["channel_id"] == 102


def test_set_daily_push_and_language_rolls_back_atomically_on_failure(tmp_path):
    manager = SettingsDatabaseManager(tmp_path / "atomic.sqlite")
    assert manager.set_daily_push_and_language(1, "leetcode.com", 100, language="zh-TW")

    # Violate CHECK constraint on source to force failure after language update check
    with pytest.raises(ValueError):
        manager.set_daily_push_and_language(1, "bad-source", 999, language="en-US")

    assert manager.get_server_settings(1) == {"server_id": 1, "language": "zh-TW"}
    assert manager.get_daily_push(1, "leetcode.com")["channel_id"] == 100

    # Also test SQLite-level failure inside the transaction after server_settings upsert
    with sqlite3.connect(manager.db_path) as conn:
        conn.execute(
            "CREATE TRIGGER abort_push_update BEFORE UPDATE ON daily_push_settings "
            "BEGIN SELECT RAISE(ABORT, 'forced failure'); END;"
        )

    assert manager.set_daily_push_and_language(1, "leetcode.com", 999, language="en-US") is False
    assert manager.get_server_settings(1) == {"server_id": 1, "language": "zh-TW"}
    assert manager.get_daily_push(1, "leetcode.com")["channel_id"] == 100


def test_migration_backup_is_created_with_0600_permissions(tmp_path):
    import stat

    db_path = tmp_path / "restricted.sqlite"
    _create_legacy_database(db_path)
    db_path.chmod(0o600)

    SettingsDatabaseManager(db_path)

    backups = list(tmp_path.glob("restricted.sqlite.*.pre-push-redesign.bak"))
    assert len(backups) == 1
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600


def test_mixed_schema_conflict_fails_without_overwriting_existing_data(tmp_path):
    db_path = tmp_path / "conflict.sqlite"
    _create_legacy_database(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE daily_push_settings (
                server_id INTEGER NOT NULL,
                source TEXT NOT NULL CHECK (source IN ('leetcode.com', 'sheep', '0x3f')),
                channel_id INTEGER NOT NULL,
                role_id INTEGER,
                post_time TEXT NOT NULL DEFAULT '00:00',
                timezone TEXT NOT NULL DEFAULT 'UTC',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (server_id, source)
            )
            """
        )
        conn.execute(
            "INSERT INTO daily_push_settings (server_id, source, channel_id, role_id, post_time, timezone) "
            "VALUES (1, 'leetcode.com', 999, 201, '08:00', 'Asia/Taipei')"
        )

    with pytest.raises(RuntimeError, match="Conflicting legacy and normalized"):
        SettingsDatabaseManager(db_path)

    assert "channel_id" in _table_columns(db_path, "server_settings")
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(
            "SELECT channel_id FROM daily_push_settings WHERE server_id = 1 AND source = 'leetcode.com'"
        ).fetchone() == (999,)


def test_delete_daily_push_rejects_stale_version_after_recreate(tmp_path):
    manager = SettingsDatabaseManager(tmp_path / "versioned.sqlite")
    assert manager.set_daily_push(1, "sheep", 100)
    stale_version = manager.get_daily_push_version(1, "sheep")
    assert stale_version is not None

    assert manager.delete_daily_push(1, "sheep", expected_version=stale_version) is True
    assert manager.set_daily_push(1, "sheep", 200)
    new_version = manager.get_daily_push_version(1, "sheep")
    assert new_version != stale_version

    assert manager.delete_daily_push(1, "sheep", expected_version=stale_version) is False
    assert manager.get_daily_push(1, "sheep")["channel_id"] == 200
    assert manager.delete_daily_push(1, "sheep", expected_version=new_version) is True
    assert manager.get_daily_push(1, "sheep") is None


def test_delete_daily_push_rejects_same_second_identical_recreate_and_upgrades_missing_version_column(tmp_path):
    db_path = tmp_path / "same-second.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE server_settings (server_id INTEGER PRIMARY KEY, language TEXT NOT NULL DEFAULT 'zh-TW')"
        )
        conn.execute(
            """
            CREATE TABLE daily_push_settings (
                server_id INTEGER NOT NULL,
                source TEXT NOT NULL CHECK (source IN ('leetcode.com', 'sheep', '0x3f')),
                channel_id INTEGER NOT NULL,
                role_id INTEGER,
                post_time TEXT NOT NULL DEFAULT '00:00',
                timezone TEXT NOT NULL DEFAULT 'UTC',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (server_id, source),
                FOREIGN KEY (server_id) REFERENCES server_settings(server_id) ON DELETE CASCADE
            )
            """
        )
        conn.execute("INSERT INTO server_settings (server_id) VALUES (1)")
        conn.execute("INSERT INTO daily_push_settings (server_id, source, channel_id) VALUES (1, 'sheep', 123)")

    manager = SettingsDatabaseManager(db_path)
    old_version = manager.get_daily_push_version(1, "sheep")
    assert old_version is not None

    # Delete and recreate with identical fields in the same second; SQLite may reuse rowid
    assert manager.delete_daily_push(1, "sheep") is True
    assert manager.set_daily_push(1, "sheep", 123) is True
    recreated_version = manager.get_daily_push_version(1, "sheep")
    assert recreated_version is not None and recreated_version != old_version
    assert manager.delete_daily_push(1, "sheep", expected_version=old_version) is False
    assert manager.get_daily_push(1, "sheep")["channel_id"] == 123


def test_mixed_schema_migration_backfills_empty_existing_version(tmp_path):
    db_path = tmp_path / "mixed_empty_version.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE server_settings (
            server_id INTEGER PRIMARY KEY,
            language TEXT DEFAULT 'zh-TW',
            channel_id INTEGER,
            role_id INTEGER,
            post_time TEXT DEFAULT '08:00',
            timezone TEXT DEFAULT 'Asia/Taipei',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE daily_push_settings (
            server_id INTEGER NOT NULL,
            source TEXT NOT NULL,
            channel_id INTEGER NOT NULL,
            role_id INTEGER,
            post_time TEXT NOT NULL DEFAULT '08:00',
            timezone TEXT NOT NULL DEFAULT 'Asia/Taipei',
            version TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (server_id, source)
        )
        """
    )
    conn.execute(
        "INSERT INTO server_settings (server_id, language, channel_id, post_time, timezone) "
        "VALUES (1, 'en-US', 111, '09:00', 'UTC')"
    )
    conn.execute(
        "INSERT INTO daily_push_settings (server_id, source, channel_id, post_time, timezone, version) "
        "VALUES (1, 'sheep', 555, '10:00', 'UTC', '')"
    )
    conn.commit()
    conn.close()

    manager = SettingsDatabaseManager(db_path)
    push, version = manager.get_daily_push_with_version(1, "sheep")
    assert push is not None
    assert push["channel_id"] == 555
    assert isinstance(version, str) and len(version) > 0
    assert manager.delete_daily_push_checked(1, "sheep", version) == "deleted"


def test_delete_daily_push_checked_distinguishes_error_from_stale(tmp_path):
    db_path = tmp_path / "delete_error.db"
    manager = SettingsDatabaseManager(db_path)
    assert manager.set_daily_push(1, "sheep", 123) is True
    push, version = manager.get_daily_push_with_version(1, "sheep")
    assert push is not None and version is not None

    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TRIGGER block_daily_push_delete
        BEFORE DELETE ON daily_push_settings
        BEGIN
            SELECT RAISE(ABORT, 'delete blocked for test');
        END;
        """
    )
    conn.commit()
    conn.close()

    assert manager.delete_daily_push_checked(1, "sheep", version) == "error"
    assert manager.get_daily_push(1, "sheep") is not None

    conn = sqlite3.connect(db_path)
    conn.execute("DROP TRIGGER block_daily_push_delete")
    conn.commit()
    conn.close()

    assert manager.delete_daily_push_checked(1, "sheep", "wrong-version") == "stale"
    assert manager.delete_daily_push_checked(1, "sheep", version) == "deleted"


def test_concurrent_normalized_startup_upgrades_version_column_safely(tmp_path):
    import threading

    db_path = tmp_path / "concurrent_upgrade.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE server_settings (
            server_id INTEGER PRIMARY KEY,
            language TEXT NOT NULL DEFAULT 'zh-TW',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE daily_push_settings (
            server_id INTEGER NOT NULL,
            source TEXT NOT NULL,
            channel_id INTEGER NOT NULL,
            role_id INTEGER,
            post_time TEXT NOT NULL DEFAULT '08:00',
            timezone TEXT NOT NULL DEFAULT 'Asia/Taipei',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (server_id, source)
        )
        """
    )
    conn.execute("INSERT INTO server_settings (server_id, language) VALUES (1, 'zh-TW')")
    conn.execute(
        "INSERT INTO daily_push_settings (server_id, source, channel_id, role_id, post_time, timezone) "
        "VALUES (1, 'sheep', 456, NULL, '08:00', 'UTC')"
    )
    conn.commit()
    conn.close()

    barrier = threading.Barrier(2)
    errors = []

    def init_worker():
        barrier.wait()
        try:
            SettingsDatabaseManager(db_path)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=init_worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    manager = SettingsDatabaseManager(db_path)
    push, version = manager.get_daily_push_with_version(1, "sheep")
    assert push is not None and push["channel_id"] == 456
    assert isinstance(version, str) and len(version) > 0
